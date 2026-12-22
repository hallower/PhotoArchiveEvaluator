"""인증 라우터.

흐름
  1) 최초 부팅: GET /api/auth/status → setup_required = true
  2) POST /api/auth/setup { password } → 204 + 세션 쿠키 발급
  3) 이후: POST /api/auth/login { password } / POST /api/auth/logout
  4) POST /api/auth/change-password { current, new } → 다른 기기의 로그인은 모두 끊긴다
  5) 보호 라우트: dependencies.py의 require_auth 사용
"""

from __future__ import annotations

import logging
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..storage.db import get_session
from .dependencies import is_authenticated, require_auth
from .password import hash_password, verify_password
from .store import (
    current_session_gen,
    get_password_hash,
    is_setup,
    rotate_session_gen,
    set_password_hash,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

# 로그인 실패 제한 — 같은 네트워크(LAN)의 누구나 비밀번호를 무한히 대입할 수 없게.
# IP별로 _FAIL_WINDOW 안에 _FAIL_LIMIT번 틀리면 그 IP는 창이 지날 때까지 429.
# 여러 IP로 나눠 시도하는 경우를 막는 전체 한도도 둔다. 단 이 PC와 전에 로그인에 성공한 IP에는
# 적용하지 않는다 — 다른 기기가 계속 틀리는 것만으로 주인까지 로그인하지 못하게 되기 때문.
_FAIL_WINDOW = 15 * 60
_FAIL_LIMIT = 5
_FAIL_LIMIT_ALL = 30
_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_known_ips: set[str] = set()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _check_login_rate(ip: str) -> None:
    now = time.monotonic()
    with _fails_lock:
        for key in (ip, "*"):
            _fails[key] = [t for t in _fails.get(key, []) if now - t < _FAIL_WINDOW]
        limits = [(ip, _FAIL_LIMIT)]
        if ip not in _LOOPBACK and ip not in _known_ips:
            limits.append(("*", _FAIL_LIMIT_ALL))
        for key, limit in limits:
            hits = _fails[key]
            if len(hits) >= limit:
                retry = int(_FAIL_WINDOW - (now - hits[0])) + 1
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"too many failed logins — try again in {retry // 60 + 1} min",
                    headers={"Retry-After": str(retry)},
                )


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _fails_lock:
        _fails.setdefault(ip, []).append(now)
        _fails.setdefault("*", []).append(now)
    log.warning("failed login from %s", ip)


def _start_session(request: Request) -> None:
    request.session.clear()
    request.session["auth"] = True
    request.session["gen"] = current_session_gen()


class _PasswordIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class _ChangePasswordIn(BaseModel):
    current: str
    new: str = Field(min_length=8, max_length=128)


class _LoginIn(BaseModel):
    password: str


@router.get("/status")
def status_(request: Request, session: Session = Depends(get_session)) -> dict:
    return {
        "authenticated": is_authenticated(request),
        "setup_required": not is_setup(session),
    }


@router.post("/setup", status_code=status.HTTP_204_NO_CONTENT)
def setup(
    body: _PasswordIn,
    request: Request,
    session: Session = Depends(get_session),
) -> None:
    if is_setup(session):
        # 이미 세팅된 시스템에서 재설정은 인증된 change-password 경로로 분리.
        raise HTTPException(status.HTTP_409_CONFLICT, "already set up")
    # 아직 비밀번호가 없는 새 설치를 같은 네트워크의 다른 기기가 먼저 차지하지 못하게.
    if _client_ip(request) not in _LOOPBACK:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "initial setup is only allowed from this computer (http://localhost)",
        )
    set_password_hash(session, hash_password(body.password))
    _start_session(request)


@router.post("/login")
def login(
    body: _LoginIn,
    request: Request,
    session: Session = Depends(get_session),
) -> dict:
    ip = _client_ip(request)
    _check_login_rate(ip)
    h = get_password_hash(session)
    if h is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "setup required")
    if not verify_password(body.password, h):
        _record_login_failure(ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid password")
    with _fails_lock:
        _fails.pop(ip, None)
        _known_ips.add(ip)
    _start_session(request)
    return {"ok": True}


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_auth)],
)
def change_password(
    body: _ChangePasswordIn,
    request: Request,
    session: Session = Depends(get_session),
) -> None:
    ip = _client_ip(request)
    _check_login_rate(ip)
    h = get_password_hash(session)
    if h is None or not verify_password(body.current, h):
        _record_login_failure(ip)
        # 401은 화면이 세션 만료로 보고 로그인 화면으로 돌아간다.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "현재 비밀번호가 맞지 않습니다")
    set_password_hash(session, hash_password(body.new))
    rotate_session_gen()
    _start_session(request)


@router.post("/logout")
def logout(request: Request) -> dict:
    """로그아웃. 단일 사용자 앱이라 모든 기기의 로그인 세션을 함께 끊는다
    (쿠키가 새어 나갔을 때 끊을 수 있는 유일한 방법)."""
    if is_authenticated(request):
        rotate_session_gen()
    request.session.clear()
    return {"ok": True}
