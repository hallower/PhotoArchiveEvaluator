"""테스트는 항상 임시 데이터 폴더의 빈 DB를 쓴다 — 실제 라이브러리(backend/data)를 건드리지 않는다.

app.config가 import될 때 경로가 정해지므로, app을 import하기 전에 환경 변수를 설정한다.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = tempfile.TemporaryDirectory(prefix="pae-tests-", ignore_cleanup_errors=True)
os.environ["PAE_DATA_DIR"] = _TMP.name
os.environ["PAE_DB_URL"] = f"sqlite:///{(Path(_TMP.name) / 'test.sqlite').as_posix()}"
os.environ["PAE_SESSION_SECRET_ENV"] = "test-secret"

import pytest  # noqa: E402

from app.storage import models  # noqa: E402
from app.storage.db import Base, SessionLocal, engine  # noqa: E402

assert "pae-tests-" in str(engine.url), "tests must not touch the real database"


@pytest.fixture
def factory():
    """빈 스키마가 준비된 세션 팩토리."""
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield SessionLocal
    engine.dispose()


@pytest.fixture
def add_photo(factory):
    """사진 한 장과 경로들을 만들고 id를 돌려준다."""
    from datetime import datetime

    counter = iter(range(1, 1_000_000))

    def _add(*paths: str, nas_id: str = "dsm:u@nas:5000", state: str = "active", size: int = 10,
             mtime: datetime = datetime(2020, 1, 1)) -> int:
        n = next(counter)
        with factory() as s:
            p = models.Photo(sha256=f"{n:064x}", size_bytes=size, mime_type="image/jpeg", state=state)
            s.add(p)
            s.flush()
            for path in paths:
                s.add(models.PhotoPath(
                    photo_id=p.id, nas_id=nas_id, path=path, size_bytes=size, mtime=mtime,
                    last_seen_at=datetime(2020, 1, 1),
                ))
            s.commit()
            return p.id

    return _add


@pytest.fixture
def client(factory):
    """인증을 통과한 API 클라이언트. lifespan(워커·스케줄러)은 실행하지 않는다."""
    from fastapi.testclient import TestClient

    from app.auth.dependencies import require_auth
    from app.main import app

    app.dependency_overrides[require_auth] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.clear()
