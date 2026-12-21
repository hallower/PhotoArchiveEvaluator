"""서버 시작 전 NAS 로그인 점검 (start.bat / start.sh에서 uvicorn 직전에 호출).

- NAS 미설정이면 아무것도 안 함.
- 저장된 device_id(신뢰 기기 토큰)로 로그인되면 통과.
- 2단계 인증이 필요하면 콘솔에서 OTP를 입력받아 새 device_id를 발급·저장.
- 비밀번호가 틀리면 새 비밀번호를 입력받아 키체인에 저장.
- IP 차단(407)·네트워크 오류 등은 안내만 하고 서버는 그대로 시작 (로컬 사진은 계속 사용 가능).

항상 exit 0 — 이 점검 때문에 서버 시작이 막히지 않도록.
DSM 자동 차단을 피하려고 로그인 시도 횟수를 제한한다.
"""

from __future__ import annotations

import getpass
import sys

import httpx
import keyring

from app.nas.credentials import (
    DEVICE_NAME,
    KEYRING_SERVICE,
    DSMConfig,
    load_config,
    save_config,
    load_device_id,
    load_password,
    save_device_id,
)
from app.nas.dsm import DSMClient, DSMError
from app.storage.db import SessionLocal

# 2단계 인증 필요 / OTP·기기 토큰 무효
_OTP_NEEDED = {403, 404, 406}
_MAX_OTP_TRIES = 3


def _say(msg: str) -> None:
    print(f"[nas] {msg}", flush=True)


def _try_login(url: str, user: str, pw: str, **kw) -> DSMClient:
    c = DSMClient(url)
    try:
        c.login(user, pw, **kw)
    except BaseException:
        c._client.close()
        raise
    return c


def _save_account(config: DSMConfig, user: str, pw: str) -> None:
    """아이디가 바뀌었으면 DB 설정까지, 아니면 키체인 비밀번호만 갱신."""
    if user == config.username:
        keyring.set_password(KEYRING_SERVICE, user, pw)
        return
    with SessionLocal() as s:
        save_config(
            s, DSMConfig(base_url=config.base_url, username=user, use_otp=config.use_otp), pw
        )


def load_config_fresh() -> DSMConfig | None:
    with SessionLocal() as s:
        return load_config(s)


def main() -> None:
    with SessionLocal() as s:
        config = load_config(s)
    if config is None:
        _say("NAS 미설정 — 점검 생략")
        return
    url, user = config.base_url, config.username
    interactive = sys.stdin.isatty()

    pw = load_password(user)
    if not pw:
        if not interactive:
            _say("키체인에 비밀번호 없음 — 대화형 콘솔에서 다시 실행하세요")
            return
        pw = getpass.getpass(f"[nas] {user} DSM 비밀번호: ")
        keyring.set_password(KEYRING_SERVICE, user, pw)

    did = load_device_id(user)
    try:
        c = _try_login(
            url, user, pw,
            device_id=did, device_name=DEVICE_NAME if did else None,
        )
        c.close()
        _say("로그인 OK" + (" (신뢰 기기 토큰)" if did else ""))
        return
    except DSMError as exc:
        err = exc
    except httpx.HTTPError as exc:
        _say(f"NAS 연결 실패 ({exc}) — NAS 없이 시작합니다")
        return

    if err.code == 400 and interactive:
        # 400은 계정 없음과 비밀번호 틀림을 구분하지 않는다 — 아이디도 다시 받는다.
        _say(f"아이디 또는 비밀번호가 틀립니다 (DSM 400). 현재 아이디: {user}")
        new_user = input(f"[nas] DSM 아이디 (Enter={user}): ").strip() or user
        pw = getpass.getpass(f"[nas] {new_user} DSM 비밀번호: ")
        if new_user != user:
            did = load_device_id(new_user)
        try:
            c = _try_login(
                url, new_user, pw,
                device_id=did, device_name=DEVICE_NAME if did else None,
            )
            c.close()
            _save_account(config, new_user, pw)
            _say("로그인 OK — 계정 저장")
            return
        except DSMError as exc:
            if exc.code not in _OTP_NEEDED:
                _say(f"로그인 실패: {exc} — NAS 없이 시작합니다")
                _say("반복 실패는 DSM IP 자동 차단을 부릅니다. 계정을 확인한 뒤 다시 실행하세요.")
                return
            # 아이디·비밀번호는 맞음 (OTP만 필요) — 저장하고 OTP 단계로
            _save_account(config, new_user, pw)
            config = load_config_fresh()
            user = new_user
            err = exc

    if err.code == 406:
        # 2단계 인증이 강제되지만 이 계정에 아직 OTP 앱이 등록되지 않음 — 입력할 OTP가 없다.
        _say("이 계정은 2단계 인증이 필수인데 아직 설정되지 않았습니다(406).")
        _say(f"브라우저로 {url} 에 {user} 계정으로 한 번 로그인해 OTP 앱을 등록한 뒤 다시 실행하세요.")
        return
    if err.code == 407:
        _say("이 PC의 IP가 DSM에서 차단되어 있습니다(407).")
        _say("DSM 제어판 > 보안 > 보호 > 허용/차단 목록에서 해제한 뒤 서버를 다시 시작하세요.")
        return
    if err.code not in _OTP_NEEDED:
        _say(f"로그인 실패: {err} — NAS 없이 시작합니다")
        return
    if not interactive:
        _say("2단계 인증 필요 — 대화형 콘솔에서 start.bat을 실행하세요")
        return

    _say("2단계 인증이 필요합니다." + (" (저장된 기기 토큰 만료)" if did else ""))
    for attempt in range(1, _MAX_OTP_TRIES + 1):
        otp = input(f"[nas] OTP 6자리 (Enter=건너뛰기) [{attempt}/{_MAX_OTP_TRIES}]: ").strip()
        if not otp:
            _say("건너뜀 — NAS 없이 시작합니다")
            return
        try:
            c = _try_login(
                url, user, pw,
                otp_code=otp, enable_device_token=True, device_name=DEVICE_NAME,
            )
        except DSMError as exc:
            if exc.code == 404:
                _say("OTP가 틀렸습니다.")
                continue
            _say(f"로그인 실패: {exc} — NAS 없이 시작합니다")
            return
        if c.device_id:
            save_device_id(user, c.device_id)
            _say("로그인 OK — 기기 토큰 저장 (다음부터 OTP 불필요)")
        else:
            _say("로그인 OK — 하지만 DSM이 기기 토큰을 주지 않았습니다. "
                 "DSM에서 '이 기기 신뢰' 허용 여부를 확인하세요.")
            _say(f"  (진단) 응답 필드={getattr(c, 'last_login_fields', '?')} "
                 f"쿠키={getattr(c, 'last_login_cookies', '?')}")
        c.close()
        return
    _say("OTP 시도 횟수 초과 — NAS 없이 시작합니다 (IP 자동 차단 방지)")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
    except Exception as exc:  # noqa: BLE001
        _say(f"점검 중 오류: {exc} — 그대로 시작합니다")
