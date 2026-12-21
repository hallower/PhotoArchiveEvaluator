"""auth 관련 영속 상태(비밀번호 해시 등) 접근 헬퍼."""

from __future__ import annotations

import secrets
import threading

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..storage.models import Setting

PASSWORD_HASH_KEY = "auth.password_hash"


def get_password_hash(session: Session) -> str | None:
    row = session.execute(
        select(Setting).where(Setting.key == PASSWORD_HASH_KEY)
    ).scalar_one_or_none()
    return row.value if row else None


def set_password_hash(session: Session, value: str) -> None:
    row = session.execute(
        select(Setting).where(Setting.key == PASSWORD_HASH_KEY)
    ).scalar_one_or_none()
    if row:
        row.value = value
    else:
        session.add(Setting(key=PASSWORD_HASH_KEY, value=value))
    session.commit()


def is_setup(session: Session) -> bool:
    return get_password_hash(session) is not None


# 세션 세대 — 로그인 쿠키에 함께 넣고 요청마다 비교한다. 바꾸면(로그아웃) 이전에 발급된
# 모든 쿠키가 즉시 무효가 된다. 서명된 쿠키는 서버에 상태가 없어 이것 없이는 탈취된 쿠키를
# 만료(30일)까지 끊을 수 없다. 단일 사용자 앱이라 로그아웃 = 모든 기기에서 로그아웃.
SESSION_GEN_KEY = "auth.session_generation"
_gen_lock = threading.Lock()
_gen_cache: str | None = None


def current_session_gen() -> str:
    global _gen_cache
    if _gen_cache is not None:
        return _gen_cache
    from ..storage.db import SessionLocal

    with _gen_lock:
        if _gen_cache is None:
            with SessionLocal() as s:
                row = s.execute(
                    select(Setting).where(Setting.key == SESSION_GEN_KEY)
                ).scalar_one_or_none()
                if row is None:
                    row = Setting(key=SESSION_GEN_KEY, value=secrets.token_hex(16))
                    s.add(row)
                    s.commit()
                _gen_cache = row.value
        return _gen_cache


def rotate_session_gen() -> None:
    """발급된 모든 로그인 세션을 무효화."""
    global _gen_cache
    from ..storage.db import SessionLocal

    value = secrets.token_hex(16)
    with _gen_lock:
        with SessionLocal() as s:
            row = s.execute(
                select(Setting).where(Setting.key == SESSION_GEN_KEY)
            ).scalar_one_or_none()
            if row is None:
                s.add(Setting(key=SESSION_GEN_KEY, value=value))
            else:
                row.value = value
            s.commit()
        _gen_cache = value
