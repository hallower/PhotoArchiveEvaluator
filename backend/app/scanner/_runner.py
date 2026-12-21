"""소스 무관 스캔 루프.

LocalWalker / DSMWalker가 walk() + read()만 제공하면 동일 식별·평가 큐 enqueue 로직이 적용된다.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ..nas.dsm import DSMError, redact_sid
from ..storage.models import EvalJob, Evaluation, Photo, PhotoPath, ScanJob
from .exif import parse_bytes, parse_phash_bytes
from .walker import FileEntry, Walker

log = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_scan(
    session_factory: Callable[[], Session],
    walker: Walker,
    root: str,
) -> int:
    """root 폴더를 walker로 스캔. ScanJob.id 반환. 파일 단위 commit으로 재개 가능."""
    log.info("scan start: nas_id=%s root=%s", walker.nas_id, root)

    # folders는 nas_id 정보를 포함해 retry 시 어느 스캐너로 다시 돌릴지 알 수 있게 한다.
    kind = "dsm" if walker.nas_id.startswith("dsm:") else "local"
    folders_payload = json.dumps([{"kind": kind, "path": str(root)}], ensure_ascii=False)

    with session_factory() as s:
        # 동일 folders로 누적된 과거 실패 잡들을 정리. 한 폴더에 수백 개씩 쌓이는 것을 방지.
        deleted = s.execute(
            ScanJob.__table__.delete().where(
                ScanJob.state == "failed",
                ScanJob.folders == folders_payload,
            )
        ).rowcount or 0
        if deleted:
            log.info("cleared %d prior failed scan_jobs for folders=%s", deleted, folders_payload)
        job = ScanJob(state="running", folders=folders_payload)
        s.add(job)
        s.commit()
        s.refresh(job)
        job_id = job.id

    # 이 시각 이후 last_seen_at이 갱신되지 않은 경로 = 이번 walk에서 보지 못한 경로.
    walk_started = _utc_now().replace(tzinfo=None)
    try:
        with session_factory() as s:
            job = s.get(ScanJob, job_id)
            unread: set[str] = set()  # 목록에는 있었지만 읽기 실패 — 파일은 있다
            for entry in walker.walk(root):
                try:
                    outcome = _process_file(s, walker, entry)
                except Exception as exc:  # noqa: BLE001
                    # 파일 하나(손상된 EXIF, 거대한 파노라마, 동시 스캔의 중복 삽입 등) 때문에
                    # 스캔 전체를 버리지 않는다. NAS 인증 실패는 이후 파일도 다 실패하므로 중단.
                    if isinstance(exc, DSMError) and exc.category == "auth":
                        raise
                    s.rollback()
                    log.warning("scan: skipping %s: %s", entry.path, redact_sid(str(exc)))
                    outcome = "failed"
                job.discovered += 1
                if outcome == "new":
                    job.new_photos += 1
                elif outcome == "changed":
                    job.changed += 1
                elif outcome == "skipped":
                    job.skipped += 1
                elif outcome == "failed":
                    unread.add(entry.path)
                s.commit()
            gone = _mark_missing_after_walk(s, walker, root, walk_started, unread)
            if gone:
                log.info("scan %d: marked %d photos missing (not found under %s)", job_id, gone, root)
            job.state = "done"
            job.finished_at = _utc_now()
            s.commit()
    except Exception as exc:
        log.exception("scan failed")
        with session_factory() as s:
            j = s.get(ScanJob, job_id)
            if j:
                j.state = "failed"
                j.error = redact_sid(str(exc))
                j.finished_at = _utc_now()
                s.commit()
        raise

    log.info("scan done: job_id=%d", job_id)
    return job_id


def _mark_missing_after_walk(
    session: Session,
    walker: Walker,
    root: str,
    walk_started: datetime,
    unread: set[str],
) -> int:
    """walk가 끝까지 끝난 뒤, root 아래에서 더 이상 보이지 않는 사진을 'missing'으로 표시.

    사진은 경로가 하나라도 살아 있으면 active로 둔다. 살아 있다고 보는 경로:
      - 이번 walk에서 보았다 (last_seen_at >= walk_started)
      - 이번 walk 범위 밖이다 (다른 nas_id, root 밖) — 확인하지 않았으므로 판단하지 않음
      - 목록을 읽지 못한 폴더(walker.failed_dirs) 아래이거나 읽기만 실패한 파일
    경로 행은 지우지 않는다 — 옮겨진 폴더 찾기(relocate)가 옛 경로를 단서로 쓴다.
    같은 파일이 다시 스캔되면 _process_file이 active로 되돌린다.

    walker가 failed_dirs를 제공하지 않으면(로컬 등: 목록 실패를 알 수 없음) 아무것도 하지 않는다.
    """
    failed_dirs = getattr(walker, "failed_dirs", None)
    if failed_dirs is None:
        return 0
    root_norm = "/" + root.strip("/") if walker.nas_id.startswith("dsm:") else root.rstrip("/\\")
    prefix = root_norm.rstrip("/") + "/"
    failed_prefixes = tuple(d.rstrip("/") + "/" for d in failed_dirs)

    def in_scope(nas_id: str, path: str) -> bool:
        return nas_id == walker.nas_id and (path == root_norm or path.startswith(prefix))

    def alive(nas_id: str, path: str, seen: datetime | None) -> bool:
        if not in_scope(nas_id, path):
            return True
        if seen is not None and seen.replace(tzinfo=None) >= walk_started:
            return True
        return path in unread or path.startswith(failed_prefixes) or path.rstrip("/") in failed_dirs

    # LIKE는 경로의 _ %를 와일드카드로 해석하므로 substr로 접두어를 비교한다.
    under_root = or_(
        PhotoPath.path == root_norm,
        func.substr(PhotoPath.path, 1, len(prefix)) == prefix,
    )
    candidates = session.execute(
        select(PhotoPath.photo_id)
        .join(Photo, Photo.id == PhotoPath.photo_id)
        .where(
            Photo.state == "active",
            PhotoPath.nas_id == walker.nas_id,
            under_root,
            PhotoPath.last_seen_at < walk_started,
        )
        .distinct()
    ).scalars().all()
    if not candidates:
        return 0

    paths_by_photo: dict[int, list[tuple[str, str, datetime | None]]] = {}
    for i in range(0, len(candidates), 500):
        chunk = candidates[i : i + 500]
        for pid, nas_id, path, seen in session.execute(
            select(PhotoPath.photo_id, PhotoPath.nas_id, PhotoPath.path, PhotoPath.last_seen_at)
            .where(PhotoPath.photo_id.in_(chunk))
        ):
            paths_by_photo.setdefault(pid, []).append((nas_id, path, seen))

    gone = [
        pid for pid, rows in paths_by_photo.items()
        if not any(alive(n, p, seen) for n, p, seen in rows)
    ]
    for i in range(0, len(gone), 500):
        session.execute(
            update(Photo)
            .where(Photo.id.in_(gone[i : i + 500]), Photo.state == "active")
            .values(state="missing")
        )
    session.commit()
    return len(gone)


def _process_file(session: Session, walker: Walker, entry: FileEntry) -> str:
    pp = session.execute(
        select(PhotoPath).where(
            PhotoPath.nas_id == walker.nas_id,
            PhotoPath.path == entry.path,
        )
    ).scalar_one_or_none()

    if pp and pp.size_bytes == entry.size_bytes and (
        pp.mtime.replace(tzinfo=timezone.utc) == entry.mtime
    ):
        pp.last_seen_at = _utc_now()
        if pp.photo:
            pp.photo.last_seen_at = _utc_now()
            if pp.photo.state == "missing":
                pp.photo.state = "active"
        return "skipped"

    try:
        content = walker.read(entry.path)
    except Exception as exc:  # noqa: BLE001
        log.warning("read failed %s: %s", entry.path, exc)
        return "failed"

    sha = _sha256(content)
    photo = session.execute(
        select(Photo).where(Photo.sha256 == sha)
    ).scalar_one_or_none()

    is_new_photo = photo is None
    if is_new_photo:
        meta = parse_bytes(content)
        phash = parse_phash_bytes(content)
        photo = Photo(
            sha256=sha,
            phash=phash,
            size_bytes=entry.size_bytes,
            mime_type="image/jpeg",
            width=meta.width,
            height=meta.height,
            taken_at=meta.taken_at,
            camera_make=meta.camera_make,
            camera_model=meta.camera_model,
            lens_model=meta.lens_model,
            iso=meta.iso,
            aperture=meta.aperture,
            shutter=meta.shutter,
            focal_mm=meta.focal_mm,
            gps_lat=meta.gps_lat,
            gps_lon=meta.gps_lon,
            state="active",
        )
        session.add(photo)
        session.flush()
    else:
        photo.last_seen_at = _utc_now()
        if photo.state == "missing":
            photo.state = "active"

    if pp is None:
        session.add(
            PhotoPath(
                photo_id=photo.id,
                nas_id=walker.nas_id,
                path=entry.path,
                size_bytes=entry.size_bytes,
                mtime=entry.mtime,
            )
        )
    else:
        old_photo_id = pp.photo_id
        pp.photo_id = photo.id
        pp.size_bytes = entry.size_bytes
        pp.mtime = entry.mtime
        pp.last_seen_at = _utc_now()
        if old_photo_id != photo.id:
            # 같은 경로의 파일이 편집돼 내용(sha)이 바뀌었다. 이전 사진에 남은 경로가 없으면
            # 원본이 사라진 것이므로 missing으로 (경로 없는 active 사진이 남지 않게).
            session.flush()
            remaining = session.execute(
                select(func.count(PhotoPath.id)).where(PhotoPath.photo_id == old_photo_id)
            ).scalar_one()
            if remaining == 0:
                old = session.get(Photo, old_photo_id)
                if old is not None and old.state == "active":
                    old.state = "missing"

    if is_new_photo:
        _enqueue_basic(session, photo.id, priority=10)
        return "new"

    if not _has_eval_or_pending(session, photo.id):
        _enqueue_basic(session, photo.id, priority=5)
    return "changed"


def _enqueue_basic(session: Session, photo_id: int, priority: int) -> None:
    session.add(
        EvalJob(
            photo_id=photo_id,
            kind="basic",
            priority=priority,
            state="pending",
        )
    )


def _has_eval_or_pending(session: Session, photo_id: int) -> bool:
    eval_exists = session.execute(
        select(Evaluation.id).where(Evaluation.photo_id == photo_id).limit(1)
    ).scalar_one_or_none()
    if eval_exists is not None:
        return True
    job_exists = session.execute(
        select(EvalJob.id)
        .where(
            EvalJob.photo_id == photo_id,
            EvalJob.kind == "basic",
            EvalJob.state.in_(("pending", "in_progress")),
        )
        .limit(1)
    ).scalar_one_or_none()
    return job_exists is not None
