"""마이그레이션과 모델이 어긋나지 않는지, 구버전 DB를 알아차리는지."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine

from app.config import settings
from app.storage.schema import SchemaOutdated, ensure_current

BACKEND = Path(__file__).resolve().parents[1]


def test_migrations_match_models(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'm.sqlite').as_posix()}"
    monkeypatch.setattr(settings, "db_url", url)
    cfg = Config(str(BACKEND / "alembic.ini"))
    engine = create_engine(url)
    command.upgrade(cfg, "d4f1c2a8b3e7")
    with pytest.raises(SchemaOutdated):
        ensure_current(engine)
    command.upgrade(cfg, "head")
    ensure_current(engine)
    command.check(cfg)  # 모델에만 있고 마이그레이션에 없는 변경이 있으면 실패
    command.downgrade(cfg, "d4f1c2a8b3e7")
    engine.dispose()
