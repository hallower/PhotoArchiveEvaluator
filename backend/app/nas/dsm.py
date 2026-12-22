"""Synology DSM Web API (FileStation) 클라이언트.

사용 API
- SYNO.API.Auth (login/logout) — 세션 sid 발급
- SYNO.FileStation.List — list_share / list / getinfo
- SYNO.FileStation.Download — 파일 스트리밍

레퍼런스
- Synology File Station Official API Guide

세션 관리
- login()으로 sid 획득. close() 또는 with 블록으로 logout.
- 세션 만료(에러 코드 105/106/119) 시 호출자가 재로그인을 트리거.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx

log = logging.getLogger(__name__)

# SID 만료/유효 안 됨을 나타내는 DSM 에러 코드들. 자동 재로그인 후 재시도 대상.
_SID_INVALID_CODES = frozenset({105, 106, 107, 119})
# 재로그인 실패 후 다시 시도하지 않는 시간 (session.py 로그인 차단기와 같은 기준).
_RELOGIN_BLOCKED_COOLDOWN = 30 * 60  # 407 IP 차단
_RELOGIN_AUTH_COOLDOWN = 6 * 60 * 60  # 비밀번호·권한 문제 — 사람이 고칠 때까지


# DSM Auth / FileStation 에러 코드 (전체는 공식 문서 참조)
DSM_ERROR_CODES: dict[int, str] = {
    100: "Unknown error",
    101: "Invalid parameter",
    102: "API does not exist",
    103: "Method does not exist",
    104: "Version not supported",
    105: "Insufficient privilege / not logged in",
    106: "Session timeout",
    107: "Session interrupted by duplicate login",
    119: "SID not found",
    # FileStation 공통 (File Station Official API Guide)
    400: "Invalid parameter of file operation",
    401: "Unknown error of file operation",
    402: "System is too busy",
    403: "Invalid user does this file operation",
    404: "Invalid group does this file operation",
    405: "Invalid user and group does this file operation",
    406: "Can't get user/group information from the account server",
    407: "Operation not permitted",
    408: "No such file or directory",
    409: "Non-supported file system",
    410: "Failed to connect internet-based file system",
    411: "Read-only file system",
    412: "Filename too long in the non-encrypted file system",
    413: "Filename too long in the encrypted file system",
    414: "File already exists",
    415: "Disk quota exceeded",
    416: "No space left on device",
    417: "Input/output error",
    418: "Illegal name or path",
    419: "Illegal file name",
    420: "Illegal file name on FAT file system",
    421: "Device or resource busy",
    599: "No such task of the file operation",
}

# FileStation: 경로 없음
_FS_NO_SUCH_FILE = 408

# URL 쿼리의 세션 ID(_sid=...) — 로그·DB에 남기지 않도록 가린다.
_SID_RE = re.compile(r"(_sid=)[^&\s'\"]+")


def redact_sid(text: str) -> str:
    """문자열 안의 `_sid=<값>`을 `_sid=***`로 바꾼다."""
    return _SID_RE.sub(r"\1***", text)


class RedactSidFilter(logging.Filter):
    """로그 핸들러용 필터: 메시지와 traceback의 세션 ID를 가린다."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "_sid=" in msg:
            record.msg = redact_sid(msg)
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text and "_sid=" in record.exc_text:
            record.exc_text = redact_sid(record.exc_text)
        return True

# Auth 에러는 별도 매핑 (DSM은 auth 카테고리에 다른 코드 셋 사용)
AUTH_ERROR_CODES: dict[int, str] = {
    400: "No such account or incorrect password",
    401: "Account disabled",
    402: "Permission denied",
    403: "2-step verification code required",
    404: "Failed to authenticate 2-step verification code",
    406: "Enforce to authenticate with 2-factor authentication code",
    407: "Blocked IP source (DSM auto-block — too many failed logins)",
    408: "Expired password, cannot change",
    409: "Expired password",
    410: "Password must be changed",
}


class DSMError(Exception):
    """DSM API가 success=false로 응답한 경우."""

    def __init__(self, code: int, *, category: str = "general"):
        self.code = code
        self.category = category
        msg_table = AUTH_ERROR_CODES if category == "auth" else DSM_ERROR_CODES
        message = msg_table.get(code, f"unknown error ({code})")
        super().__init__(f"DSM[{category}] {code}: {message}")


class ThumbnailUnavailable(Exception):
    """NAS에 해당 파일의 썸네일이 없다(HTTP 404). 원본을 대신 읽으면 된다."""

    def __init__(self, path: str):
        super().__init__(f"NAS has no thumbnail for {path}")


class DSMClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30.0,
        verify: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            verify=verify,
        )
        self._sid: str | None = None
        self._device_id: str | None = None
        # 자격증명 캐시: SID 만료 시 자동 재로그인용. 키체인이 메모리에 유지되는 동안만 유효.
        self._credentials: dict[str, Any] | None = None
        # 동시에 여러 스레드가 SID 만료를 감지해도 한 번만 재로그인하도록.
        self._relogin_lock = threading.Lock()
        # 재로그인 실패를 잠시 기억 — 기다리던 스레드들이 줄줄이 다시 로그인을 시도하면
        # 짧은 시간에 로그인 실패가 몰려 DSM이 IP를 차단(407)할 수 있다.
        self._relogin_error: Exception | None = None
        self._relogin_retry_at = 0.0
        # 공유 클라이언트(close()가 다른 곳에서 관리됨)인지 표시 — __exit__에서 logout/close 막음.
        self._shared = False

    # ─── 컨텍스트 매니저 ────────────────────────────────────────────────

    def __enter__(self) -> DSMClient:
        return self

    def __exit__(self, *exc) -> None:
        if self._shared:
            return  # 공유 클라이언트는 caller가 lifecycle 관리
        try:
            if self._sid:
                self.logout()
        finally:
            self._client.close()

    def mark_shared(self) -> None:
        """공유 클라이언트로 표시. 이후 with 블록에서 자동 logout/close 안 함."""
        self._shared = True

    def close(self) -> None:
        """명시적 종료. 공유 클라이언트의 lifecycle 끝낼 때만 caller가 호출."""
        try:
            if self._sid:
                self.logout()
        finally:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass

    # ─── 인증 ────────────────────────────────────────────────────────────

    def login(
        self,
        username: str,
        password: str,
        *,
        otp_code: str | None = None,
        device_id: str | None = None,
        device_name: str | None = None,
        enable_device_token: bool = False,
    ) -> None:
        """SYNO.API.Auth login.

        2FA 계정:
          - 최초: otp_code 전달 + enable_device_token=True → 응답의 did를 self.device_id로 받아
                  키체인 등에 보관해두면 다음부터는 OTP 없이 로그인.
          - 이후: device_id + device_name 전달 (otp_code 불필요).
        """
        params: dict[str, str] = {
            "api": "SYNO.API.Auth",
            "version": "7",
            "method": "login",
            "account": username,
            "passwd": password,
            "session": "FileStation",
            "format": "sid",
        }
        if otp_code:
            params["otp_code"] = otp_code
        if device_id:
            params["device_id"] = device_id
        if device_name:
            params["device_name"] = device_name
        if enable_device_token:
            params["enable_device_token"] = "yes"

        resp = self._client.post(f"{self.base_url}/webapi/entry.cgi", data=params)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise DSMError(data.get("error", {}).get("code", -1), category="auth")
        payload = data.get("data", {})
        self._sid = payload["sid"]
        # DSM 버전에 따라 기기 토큰이 JSON(data.did) 대신 쿠키로 오기도 한다.
        issued_did = (
            payload.get("did")
            or payload.get("device_id")
            or resp.cookies.get("did")
            or self._client.cookies.get("did")
        )
        # 진단용: 값은 남기지 않고 어떤 필드/쿠키가 왔는지만.
        self.last_login_fields = sorted(payload.keys())
        self.last_login_cookies = sorted({c.name for c in self._client.cookies.jar})
        self._device_id = issued_did or device_id
        # 재로그인용 자격증명 캐시 — SID 만료 시 인증을 다시 거치지 않고 동일 파라미터 재사용.
        self._credentials = {
            "username": username,
            "password": password,
            "otp_code": None,  # 최초 OTP는 device_id로 대체된 상태에서만 _relogin 호출됨
            "device_id": self._device_id,
            "device_name": device_name,
            "enable_device_token": False,
        }
        log.info(
            "DSM login ok: %s did=%s",  # sid는 일부도 남기지 않는다
            self.base_url,
            "yes" if self._device_id else "no",
        )

    def _relogin(self, prior_sid: str | None) -> None:
        """SID 만료 감지 시 호출. 동시에 여러 스레드가 호출해도 1번만 실제 로그인.

        prior_sid: 호출자가 만료라고 판단한 시점의 sid. 락 획득 후 sid가 다르면 다른 스레드가
        먼저 재로그인한 것이므로 현재 sid를 그대로 사용.
        """
        if self._credentials is None:
            raise RuntimeError("no cached credentials — call login() first")
        with self._relogin_lock:
            if self._sid != prior_sid and self._sid is not None:
                return  # 다른 스레드가 이미 재로그인 완료
            if self._relogin_error is not None and time.monotonic() < self._relogin_retry_at:
                raise self._relogin_error  # 방금 실패했다 — 다시 시도하지 않는다
            # 이전 sid는 새 로그인이 성공할 때까지 둔다. None으로 비우면 그 사이 다른 스레드의
            # 요청이 "not logged in"으로 실패한다.
            try:
                self.login(**self._credentials)
            except DSMError as exc:
                cooldown = _RELOGIN_BLOCKED_COOLDOWN if exc.code == 407 else _RELOGIN_AUTH_COOLDOWN
                self._remember_relogin_failure(exc, cooldown if exc.category == "auth" else 60)
                raise
            except (httpx.HTTPError, OSError) as exc:
                self._remember_relogin_failure(exc, 60)
                raise
            self._relogin_error = None
            log.info("DSM relogin ok")

    def _remember_relogin_failure(self, exc: Exception, cooldown: float) -> None:
        self._relogin_error = exc
        self._relogin_retry_at = time.monotonic() + cooldown
        log.error("DSM relogin failed (%s) — not retrying for %d s", redact_sid(str(exc)), cooldown)

    @property
    def device_id(self) -> str | None:
        """로그인 후 응답의 did. enable_device_token=True일 때만 채워진다."""
        return self._device_id

    def logout(self) -> None:
        if not self._sid:
            return
        try:
            self._client.get(
                f"{self.base_url}/webapi/entry.cgi",
                params={
                    "api": "SYNO.API.Auth",
                    "version": "7",
                    "method": "logout",
                    "session": "FileStation",
                    "_sid": self._sid,
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("logout error (ignored): %s", exc)
        self._sid = None

    @property
    def authenticated(self) -> bool:
        return self._sid is not None

    # ─── FileStation ────────────────────────────────────────────────────

    def list_shares(self) -> list[dict[str, Any]]:
        data = self._call("SYNO.FileStation.List", 2, "list_share")
        return data.get("shares", [])

    def list_folder(
        self,
        folder_path: str,
        offset: int = 0,
        limit: int = 1000,
        with_size: bool = True,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "folder_path": folder_path,
            "offset": offset,
            "limit": limit,
        }
        if with_size:
            params["additional"] = '["size","time","real_path"]'
        data = self._call("SYNO.FileStation.List", 2, "list", **params)
        return data.get("files", [])

    def walk(
        self,
        folder_path: str,
        suffixes: tuple[str, ...] = (".jpg", ".jpeg"),
        failed: list[str] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """folder_path 하위를 재귀 walk. 파일 항목만 yield (additional에 size/time 포함).

        견고성:
        - leading '/' 자동 보정 (DSM은 절대경로 요구)
        - 단일 폴더의 list 실패는 해당 서브트리만 스킵하고 계속 진행
        - failed를 주면 목록을 끝까지 읽지 못한 폴더를 기록한다. "폴더 없음"(408)은 실패가
          아니라 실제로 없는 것이므로 기록하지 않는다. 호출자는 failed 아래 경로를
          "보지 못했다"고 해서 사라졌다고 판단하면 안 된다.
        """
        if folder_path and not folder_path.startswith("/"):
            folder_path = "/" + folder_path

        offset = 0
        page = 1000
        while True:
            try:
                files = self.list_folder(folder_path, offset=offset, limit=page)
            except DSMError as exc:
                if exc.category == "auth":
                    raise  # 로그인이 안 되면 나머지 폴더도 다 실패한다 — 스캔을 중단한다
                if exc.code == _FS_NO_SUCH_FILE and not self._share_available(folder_path):
                    log.warning("DSM share not available for %s — not treating as deleted", folder_path)
                    if failed is not None:
                        failed.append(folder_path)
                elif exc.code == _FS_NO_SUCH_FILE:
                    # 폴더가 없어졌다(옮기거나 지움) — 오류가 아니라 사실. 사진은 missing 판정에 맡긴다.
                    log.info("DSM folder not found, skipping: %s", folder_path)
                else:
                    log.warning("DSM list_folder failed at %s: %s — skipping subtree", folder_path, exc)
                    if failed is not None:
                        failed.append(folder_path)
                return
            if not files:
                break
            for item in files:
                try:
                    if item.get("isdir"):
                        yield from self.walk(item.get("path", ""), suffixes=suffixes, failed=failed)
                    else:
                        name = item.get("name", "").lower()
                        if not suffixes or name.endswith(suffixes):
                            yield item
                except DSMError as exc:
                    if exc.category == "auth":
                        raise
                    log.warning(
                        "skip item %s due to DSM error: %s",
                        item.get("path") or item.get("name"),
                        exc,
                    )
                    if failed is not None and item.get("path"):
                        failed.append(item["path"])
                    continue
            if len(files) < page:
                break
            offset += page

    def _share_available(self, path: str) -> bool:
        """path가 속한 공유 폴더가 지금 보이는지. 암호화 공유가 잠겼거나 볼륨이 분리되면
        그 아래가 전부 '없음'(408)으로 나오므로, 삭제된 것과 구분한다."""
        share = path.strip("/").split("/", 1)[0].lower()
        try:
            return any((s.get("name") or "").lower() == share for s in self.list_shares())
        except DSMError as exc:
            if exc.category == "auth":
                raise
            return False

    def download(self, path: str) -> bytes:
        return self._download_attempt(path, allow_relogin=True)

    def _download_attempt(self, path: str, allow_relogin: bool) -> bytes:
        sid_at_call = self._sid
        params = {
            "api": "SYNO.FileStation.Download",
            "version": "2",
            "method": "download",
            "path": path,
            "mode": "open",
            "_sid": sid_at_call,
        }
        resp = self._client.get(f"{self.base_url}/webapi/entry.cgi", params=params)
        if resp.status_code == 502 and not self._path_exists(path):
            # DSM은 없는 경로를 다운로드하면 JSON 에러 대신 HTML 502 페이지를 준다.
            raise FileNotFoundError(f"NAS file missing (moved or deleted?): {path}")
        resp.raise_for_status()
        # SID 만료 시 DSM은 binary 대신 JSON 에러를 반환할 수 있다.
        ctype = resp.headers.get("content-type", "")
        if "json" in ctype.lower():
            try:
                data = resp.json()
            except ValueError:
                return resp.content  # 정상 binary가 우연히 json content-type일 가능성 → 그대로 반환
            if not data.get("success", True):
                code = data.get("error", {}).get("code", -1)
                if allow_relogin and code in _SID_INVALID_CODES:
                    self._relogin(sid_at_call)
                    return self._download_attempt(path, allow_relogin=False)
                raise DSMError(code)
        return resp.content

    def thumbnail(self, path: str, size: str = "large") -> bytes:
        """FileStation이 만든 썸네일(small/medium/large/original). 원본보다 훨씬 작다.

        이미지가 아니거나 썸네일을 만들 수 없으면 DSMError. 응답이 이미지가 아니어도 DSMError.
        """
        return self._thumbnail_attempt(path, size, allow_relogin=True)

    def _thumbnail_attempt(self, path: str, size: str, allow_relogin: bool) -> bytes:
        sid_at_call = self._sid
        params = {
            "api": "SYNO.FileStation.Thumb",
            "version": "2",
            "method": "get",
            "path": path,
            "size": size,
            "_sid": sid_at_call,
        }
        resp = self._client.get(f"{self.base_url}/webapi/entry.cgi", params=params)
        if resp.status_code == 502 and not self._path_exists(path):
            raise FileNotFoundError(f"NAS file missing (moved or deleted?): {path}")
        if resp.status_code == 404:
            # 파일은 있지만 NAS가 이 사진의 썸네일을 만들어 두지 않은 경우(색인 안 된 폴더 등).
            raise ThumbnailUnavailable(path)
        if resp.status_code >= 400:
            raise DSMError(-resp.status_code)
        ctype = resp.headers.get("content-type", "").lower()
        if "json" in ctype:
            try:
                data = resp.json()
            except ValueError:
                raise DSMError(-1) from None
            code = data.get("error", {}).get("code", -1)
            if allow_relogin and code in _SID_INVALID_CODES:
                self._relogin(sid_at_call)
                return self._thumbnail_attempt(path, size, allow_relogin=False)
            if code == _FS_NO_SUCH_FILE:
                raise FileNotFoundError(f"NAS file missing (moved or deleted?): {path}")
            raise DSMError(code)
        if not ctype.startswith("image/"):
            raise DSMError(-1)
        return resp.content

    def stat_files(self, paths: list[str]) -> dict[str, tuple[int, int]]:
        """있는 파일만 {경로: (크기, 수정 시각 unix)}로."""
        out: dict[str, tuple[int, int]] = {}
        for i in range(0, len(paths), 4):  # 한글 경로는 URL이 길어져 조금씩 나눠 묻는다
            try:
                data = self._call(
                    "SYNO.FileStation.List", 2, "getinfo",
                    path=json.dumps(paths[i : i + 4], ensure_ascii=False),
                    additional='["size","time"]',
                )
            except DSMError as exc:
                if exc.code != _FS_NO_SUCH_FILE or exc.category == "auth":
                    raise
                continue
            for f in data.get("files") or []:
                add = f.get("additional") or {}
                mtime = (add.get("time") or {}).get("mtime")
                if f.get("path") and add.get("size") is not None and mtime is not None:
                    out[f["path"]] = (int(add["size"]), int(mtime))
        return out

    def delete_file(self, path: str) -> None:
        """파일 하나를 지운다. 이미 없으면 성공으로 본다. 이 앱이 만든 백업 사본에만 쓴다."""
        try:
            self._call(
                "SYNO.FileStation.Delete", 2, "delete",
                path=json.dumps([path], ensure_ascii=False), recursive="false",
            )
        except DSMError as exc:
            if exc.category == "auth" or self._path_exists(path):
                raise

    def _path_exists(self, path: str) -> bool:
        """getinfo로 존재 확인. 판단할 수 없으면(다른 오류) True — 없다고 단정하지 않는다."""
        try:
            data = self._call(
                "SYNO.FileStation.List", 2, "getinfo", path=json.dumps([path], ensure_ascii=False)
            )
        except DSMError as exc:
            return exc.code != _FS_NO_SUCH_FILE
        except Exception:  # noqa: BLE001
            return True
        files = data.get("files") or []
        if not files:
            return True
        code = (files[0].get("code") if isinstance(files[0], dict) else None)
        return code != _FS_NO_SUCH_FILE

    def stream_download(self, path: str, chunk_size: int = 1 << 16) -> Iterator[bytes]:
        """대용량 파일은 chunk 스트림으로."""
        params = {
            "api": "SYNO.FileStation.Download",
            "version": "2",
            "method": "download",
            "path": path,
            "mode": "open",
            "_sid": self._sid,
        }
        with self._client.stream("GET", f"{self.base_url}/webapi/entry.cgi", params=params) as resp:
            resp.raise_for_status()
            yield from resp.iter_bytes(chunk_size=chunk_size)

    # ─── 내부 ────────────────────────────────────────────────────────────

    def _call(
        self,
        api: str,
        version: int,
        method: str,
        **params: Any,
    ) -> dict[str, Any]:
        return self._call_attempt(api, version, method, allow_relogin=True, **params)

    def _call_attempt(
        self,
        api: str,
        version: int,
        method: str,
        *,
        allow_relogin: bool,
        **params: Any,
    ) -> dict[str, Any]:
        if not self._sid:
            raise RuntimeError("not logged in — call login() first")
        sid_at_call = self._sid
        all_params: dict[str, Any] = {
            "api": api,
            "version": str(version),
            "method": method,
            "_sid": sid_at_call,
            **{k: str(v) for k, v in params.items()},
        }
        resp = self._client.get(f"{self.base_url}/webapi/entry.cgi", params=all_params)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            code = data.get("error", {}).get("code", -1)
            if allow_relogin and code in _SID_INVALID_CODES:
                self._relogin(sid_at_call)
                return self._call_attempt(
                    api, version, method, allow_relogin=False, **params
                )
            raise DSMError(code)
        return data.get("data", {})


def query_api_info(base_url: str, timeout: float = 5.0) -> dict[str, Any]:
    """인증 없이 호출 가능. 도달성 + 사용 가능 API 메타데이터 확인."""
    url = (
        f"{base_url.rstrip('/')}/webapi/query.cgi"
        "?api=SYNO.API.Info&version=1&method=query"
        "&query=SYNO.API.Auth,SYNO.FileStation.List,SYNO.FileStation.Download"
    )
    with httpx.Client(timeout=timeout, follow_redirects=True) as c:
        resp = c.get(url)
        resp.raise_for_status()
        return resp.json()
