"""DB 스키마가 코드와 같은 버전인지 확인한다."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

_BACKEND_DIR = Path(__file__).resolve().parents[2]


class SchemaOutdated(RuntimeError):
    pass


def ensure_current(engine: Engine) -> None:
    """마이그레이션이 덜 적용된 DB면 SchemaOutdated.

    그대로 시작하면 화면을 쓰는 도중에 'no such column' 같은 오류로 드러난다.
    """
    cfg = Config()
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic").replace("%", "%%"))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current != head:
        raise SchemaOutdated(
            f"DB schema is at {current}, this version needs {head}. "
            "Start with start.bat / start.sh, or run in backend/: python -m alembic upgrade head"
        )
