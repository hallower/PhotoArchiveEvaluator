"""DSM 클라이언트 — 프로세스 전역 공유 단일 세션.

Synology DSM은 동일 계정의 동시 로그인이 들어오면 이전 SID를 무효화한다.
또한 짧은 시간에 여러 번 로그인하면 IP/계정이 자동 차단될 수 있다.
따라서 NAS 부하를 최소화하기 위해 **프로세스당 1개의 DSMClient를 공유**하고,
SID 만료 시에만 자동 재로그인한다.

사용:
- `with open_dsm_client(session) as c:` 형태의 기존 호출자는 변경 없이 동작.
  단, 종료 시 logout/close 하지 않는다 — 공유 객체이기 때문.
- 명시적으로 클라이언트를 얻고 싶으면 `get_shared_client()`.
- 자격증명/연결을 강제로 갱신하려면 `reset_shared_client()`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from sqlalchemy.orm import Session

from .credentials import DEVICE_NAME, load_config, load_device_id, load_password
from .dsm import DSMClient, DSMError, redact_sid

log = logging.getLogger(__name__)


class NASNotConfigured(RuntimeError):
    """NAS 주소 또는 비밀번호가 저장돼 있지 않다."""


def is_unavailable(exc: BaseException) -> bool:
    """NAS 자체를 쓸 수 없는 오류인지 — 어떤 파일을 요청해도 실패한다.

    연결이 안 되는 경우만 본다. ReadTimeout은 큰 파일 하나의 문제일 수 있어 포함하지 않는다
    (NAS가 정말 꺼졌다면 다음 요청은 연결 오류가 된다).
    """
    if isinstance(exc, NASNotConfigured):
        return True
    if isinstance(exc, DSMError):
        return exc.category == "auth"
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 503
    return isinstance(exc, (httpx.NetworkError, httpx.ConnectTimeout, httpx.PoolTimeout))


_lock = threading.Lock()
_client: DSMClient | None = None

# 로그인 실패 회로 차단기. 인증 실패 후 같은 자격증명으로 계속 로그인하면
# DSM 자동 차단(407 Blocked IP)에 걸리거나 차단 시간이 연장된다.
# 실패 시 오류를 캐시하고 쿨다운 동안은 네트워크 로그인 없이 같은 오류를 즉시 다시 던진다.
# reset_shared_client()(자격증명/설정 변경)로 즉시 해제.
_BLOCKED_IP_COOLDOWN_SEC = 30 * 60  # 407: IP 차단 — DSM 차단 해제를 기다림
_AUTH_FAIL_COOLDOWN_SEC = 6 * 60 * 60  # 400/401/403… — 사람이 고칠 때까지 사실상 정지
# NAS가 꺼졌거나 네트워크가 끊긴 경우. 짧게 쉬어 요청마다 30초 타임아웃을 줄줄이 기다리지 않게.
_UNREACHABLE_COOLDOWN_SEC = 60
_login_error: Exception | None = None
_login_retry_at: float = 0.0


def _build_logged_in_client() -> DSMClient:
    from ..storage.db import SessionLocal

    with SessionLocal() as s:
        config = load_config(s)
    if config is None:
        raise NASNotConfigured("NAS not configured — POST /api/nas/setup or scripts.nas_login")
    password = load_password(config.username)
    if not password:
        raise NASNotConfigured("DSM password missing in OS keyring")
    device_id = load_device_id(config.username)

    c = DSMClient(config.base_url)
    c.mark_shared()
    c.login(
        config.username,
        password,
        device_id=device_id,
        device_name=DEVICE_NAME if device_id else None,
    )
    return c


def get_shared_client() -> DSMClient:
    """프로세스 전역 공유 DSMClient. 첫 호출 시 lazy login. 만료 시 자동 재로그인은 DSMClient 내부에서 처리."""
    global _client
    if _client is not None and _client.authenticated:
        return _client
    global _login_error, _login_retry_at
    with _lock:
        if _client is not None and _client.authenticated:
            return _client
        if _login_error is not None and time.monotonic() < _login_retry_at:
            raise _login_error
        if _client is not None:
            try:
                _client.close()
            except Exception:  # noqa: BLE001
                pass
            _client = None
        try:
            _client = _build_logged_in_client()
        except DSMError as exc:
            if exc.category == "auth":
                cooldown = (
                    _BLOCKED_IP_COOLDOWN_SEC if exc.code == 407 else _AUTH_FAIL_COOLDOWN_SEC
                )
                _login_error = exc
                _login_retry_at = time.monotonic() + cooldown
                log.error(
                    "DSM login failed (%s) — suppressing login attempts for %d min "
                    "(reset_shared_client() / NAS 재설정으로 해제)",
                    exc,
                    cooldown // 60,
                )
            raise
        except (httpx.HTTPError, OSError) as exc:
            _login_error = exc
            _login_retry_at = time.monotonic() + _UNREACHABLE_COOLDOWN_SEC
            log.warning(
                "DSM unreachable (%s) — retrying login after %d s",
                redact_sid(str(exc)),
                _UNREACHABLE_COOLDOWN_SEC,
            )
            raise
        _login_error = None
        log.info("DSM shared client initialized")
        return _client


def reset_shared_client() -> None:
    """공유 클라이언트를 교체 대상으로 만든다. 자격증명·DSM 설정 변경 시 호출. 로그인 차단기도 해제.

    이전 클라이언트는 닫지 않고 참조만 놓는다 — 진행 중인 스캔·썸네일 요청이 그 객체를
    쓰고 있으면, 닫는 순간 남은 파일이 전부 'client has been closed'로 실패했다.
    다음 호출부터 새 클라이언트를 쓰고, 이전 객체는 사용이 끝나면 GC가 정리한다.
    """
    global _client, _login_error
    with _lock:
        _login_error = None
        if _client is None:
            return
        _client = None
        log.info("DSM shared client reset")


def close_shared_client() -> None:
    """서버 종료 시 공유 클라이언트를 닫는다 (작업 스레드가 모두 멈춘 뒤)."""
    global _client
    with _lock:
        c, _client = _client, None
    if c is not None:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


@contextmanager
def open_dsm_client(session: Session | None = None) -> Iterator[DSMClient]:
    """기존 caller 호환 API. `with open_dsm_client(...) as c:` 형태로 사용.

    내부적으로는 공유 클라이언트를 반환하며 종료 시 close/logout 하지 않는다.
    `session` 파라미터는 시그니처 호환용으로만 유지(내부에서 SessionLocal 사용).
    """
    yield get_shared_client()
