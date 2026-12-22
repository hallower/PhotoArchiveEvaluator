"""라이브러리에서 사진을 제거한다. DB 기록과 썸네일만 지우고 원본 파일은 절대 건드리지 않는다.

지운 파일은 excluded_files에 적어 둔다 — 원본이 그대로 있으므로, 적어 두지 않으면 매일 도는
자동 재스캔이 새 사진으로 다시 등록한다. 설정 화면에서 폴더별로 되돌릴 수 있다.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from ..config import settings
from .models import ExcludedFile, Photo, PhotoPath

THUMB_SIZES = (200, 400, 800)
_CHUNK = 500  # SQLite의 쿼리당 변수 개수 한도에 걸리지 않게 나눈다


def chunked(ids: Iterable[int]) -> Iterator[Sequence[int]]:
    seq = list(ids)
    for i in range(0, len(seq), _CHUNK):
        yield seq[i : i + _CHUNK]


def _exclude(session: Session, where, *, with_content: bool) -> None:
    """조건에 맞는 경로를 제외 목록에 넣는다. with_content면 파일이 옮겨져도 알아보도록 sha256도."""
    rows = session.execute(
        select(
            PhotoPath.nas_id, PhotoPath.path, PhotoPath.size_bytes, PhotoPath.mtime, Photo.sha256
        )
        .join(Photo, Photo.id == PhotoPath.photo_id)
        .where(where)
    ).all()
    if not rows:
        return
    now = datetime.now(timezone.utc)
    stmt = insert(ExcludedFile)
    stmt = stmt.on_conflict_do_update(
        index_elements=["nas_id", "path"],
        set_={c: stmt.excluded[c] for c in ("size_bytes", "mtime", "sha256", "created_at")},
    )
    session.execute(
        stmt,
        [
            {
                "nas_id": r.nas_id,
                "path": r.path,
                "size_bytes": r.size_bytes,
                "mtime": r.mtime,
                "sha256": r.sha256 if with_content else None,
                "created_at": now,
            }
            for r in rows
        ],
    )


def delete_photos(session: Session, photo_ids: Iterable[int]) -> int:
    """사진과 딸린 기록(경로·평가·임베딩·태그·점수·포트폴리오 항목)을 지운다. commit은 호출자가.

    사진 자체를 지운 것이므로 같은 내용의 파일은 다른 위치로 옮겨져도 다시 등록하지 않는다.
    """
    deleted = 0
    for chunk in chunked(photo_ids):
        _exclude(session, PhotoPath.photo_id.in_(chunk), with_content=True)
        deleted += session.execute(delete(Photo).where(Photo.id.in_(chunk))).rowcount or 0
    return deleted


def delete_paths(session: Session, path_ids: Iterable[int]) -> tuple[int, list[int]]:
    """경로 행을 지우고, 남은 경로가 없어진 사진 id를 함께 돌려준다. commit은 호출자가.

    그 위치의 파일만 제외한다 — 같은 사진이 다른 폴더에서 발견되면 등록한다.
    """
    deleted = 0
    affected: set[int] = set()
    for chunk in chunked(path_ids):
        affected.update(
            session.execute(select(PhotoPath.photo_id).where(PhotoPath.id.in_(chunk))).scalars()
        )
        _exclude(session, PhotoPath.id.in_(chunk), with_content=False)
        deleted += session.execute(delete(PhotoPath).where(PhotoPath.id.in_(chunk))).rowcount or 0
    remaining: set[int] = set()
    for chunk in chunked(affected):
        remaining.update(
            session.execute(
                select(PhotoPath.photo_id).where(PhotoPath.photo_id.in_(chunk)).distinct()
            ).scalars()
        )
    return deleted, sorted(affected - remaining)


def remove_thumbs(photo_ids: Iterable[int]) -> None:
    """썸네일 캐시 정리 (best-effort)."""
    for pid in photo_ids:
        for size in THUMB_SIZES:
            try:
                (settings.thumb_dir / f"{pid}_{size}.jpg").unlink(missing_ok=True)
            except OSError:
                pass
