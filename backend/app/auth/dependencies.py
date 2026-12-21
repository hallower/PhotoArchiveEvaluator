"""FastAPI 의존성: 보호된 엔드포인트에 부착."""

from __future__ import annotations

from fastapi import HTTPException, Request, status

from .store import current_session_gen


def is_authenticated(request: Request) -> bool:
    """로그인 쿠키가 있고, 그 뒤로 세션이 무효화(로그아웃)되지 않았는지."""
    return bool(request.session.get("auth")) and request.session.get("gen") == current_session_gen()


def require_auth(request: Request) -> None:
    """로그인되지 않았으면 401."""
    if not is_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="auth required",
        )
