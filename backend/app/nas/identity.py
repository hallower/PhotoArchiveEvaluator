"""NAS 주소나 계정이 바뀌었을 때 기존 사진 경로를 이어받는다.

photo_paths.nas_id에는 계정과 주소가 들어 있어(dsm:user@host:port) NAS의 IP나 계정만 바뀌어도
모든 파일이 새 파일로 보인다. 그러면 스캔이 원본 전체를 다시 내려받고, 옛 경로의 사진은
판정 대상에서 빠진다. 그래서 DSM 스캔을 시작할 때, 다른 nas_id로 등록된 경로 몇 개를 지금
NAS에서 찾아 크기와 수정 시각이 같으면 같은 NAS로 보고 nas_id를 바꾼다.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, aliased

from ..storage.models import ExcludedFile, Photo, PhotoPath
from .dsm import DSMClient

log = logging.getLogger(__name__)

_SAMPLE = 20
_MIN_MATCH = 0.8  # 그 사이 지우거나 편집한 파일이 있을 수 있어 전부 같을 것을 요구하지 않는다

_lock = threading.Lock()
_checked: set[str] = set()


def adopt_moved_paths(
    session_factory: Callable[[], Session], client: DSMClient, nas_id: str
) -> int:
    """다른 nas_id의 경로가 이 NAS의 것이면 nas_id를 바꾼다. 바꾼 경로 수. nas_id마다 한 번만 확인."""
    with _lock:
        if nas_id in _checked:
            return 0
        moved = 0
        with session_factory() as s:
            others = s.execute(
                select(PhotoPath.nas_id)
                .where(PhotoPath.nas_id.like("dsm:%"), PhotoPath.nas_id != nas_id)
                .distinct()
            ).scalars().all()
        for old in others:
            if _same_nas(session_factory, client, old):
                moved += _rename(session_factory, old, nas_id)
        _checked.add(nas_id)
        return moved


def _same_nas(session_factory: Callable[[], Session], client: DSMClient, old: str) -> bool:
    with session_factory() as s:
        sample = s.execute(
            select(PhotoPath.path, PhotoPath.size_bytes, PhotoPath.mtime)
            .join(Photo, Photo.id == PhotoPath.photo_id)
            .where(PhotoPath.nas_id == old, Photo.state == "active")
            .order_by(func.random())
            .limit(_SAMPLE)
        ).all()
    if not sample:
        return False
    stats = client.stat_files([r.path for r in sample])
    same = sum(stats.get(r.path) == (r.size_bytes, _unix(r.mtime)) for r in sample)
    log.info("nas identity: %d/%d sampled files of %s exist here unchanged", same, len(sample), old)
    return same >= len(sample) * _MIN_MATCH


def _unix(dt: datetime) -> int:
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())


def _rename(session_factory: Callable[[], Session], old: str, new: str) -> int:
    with session_factory() as s:
        # 새 nas_id로 이미 등록된 경로는 건너뛴다(유니크 제약).
        moved = s.execute(
            update(PhotoPath).prefix_with("OR IGNORE").where(PhotoPath.nas_id == old).values(nas_id=new),
            execution_options={"synchronize_session": False},
        ).rowcount or 0
        s.execute(
            update(ExcludedFile)
            .prefix_with("OR IGNORE")
            .where(ExcludedFile.nas_id == old)
            .values(nas_id=new),
            execution_options={"synchronize_session": False},
        )
        # 남은 옛 경로 중 같은 사진이 새 nas_id로도 등록된 것은 중복이다.
        twin = aliased(PhotoPath)
        s.execute(
            delete(PhotoPath).where(
                PhotoPath.nas_id == old,
                select(twin.id)
                .where(
                    twin.nas_id == new,
                    twin.path == PhotoPath.path,
                    twin.photo_id == PhotoPath.photo_id,
                )
                .exists(),
            ),
            execution_options={"synchronize_session": False},
        )
        s.commit()
    log.warning("nas identity: %s is now %s — took over %d paths", old, new, moved)
    return moved
