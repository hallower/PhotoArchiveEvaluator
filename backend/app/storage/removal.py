"""라이브러리에서 사진을 제거한다. DB 기록과 썸네일만 지우고 원본 파일은 절대 건드리지 않는다."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import settings
from .models import Photo, PhotoPath

THUMB_SIZES = (200, 400, 800)
_CHUNK = 500  # SQLite의 쿼리당 변수 개수 한도에 걸리지 않게 나눈다


def chunked(ids: Iterable[int]) -> Iterator[Sequence[int]]:
    seq = list(ids)
    for i in range(0, len(seq), _CHUNK):
        yield seq[i : i + _CHUNK]


def delete_photos(session: Session, photo_ids: Iterable[int]) -> int:
    """사진과 딸린 기록(경로·평가·임베딩·태그·점수·포트폴리오 항목)을 지운다. commit은 호출자가."""
    deleted = 0
    for chunk in chunked(photo_ids):
        deleted += session.execute(delete(Photo).where(Photo.id.in_(chunk))).rowcount or 0
    return deleted


def delete_paths(session: Session, path_ids: Iterable[int]) -> tuple[int, list[int]]:
    """경로 행을 지우고, 남은 경로가 없어진 사진 id를 함께 돌려준다. commit은 호출자가."""
    deleted = 0
    affected: set[int] = set()
    for chunk in chunked(path_ids):
        affected.update(
            session.execute(select(PhotoPath.photo_id).where(PhotoPath.id.in_(chunk))).scalars()
        )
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
