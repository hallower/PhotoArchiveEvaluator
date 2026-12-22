"""소스 무관 스캔 루프.

LocalWalker / DSMWalker가 walk() + read()만 제공하면 동일 식별·평가 큐 enqueue 로직이 적용된다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ..nas.dsm import DSMError, redact_sid
from ..nas.session import NASNotConfigured, is_unavailable
from ..storage.models import EvalJob, Evaluation, ExcludedFile, Photo, PhotoPath, ScanJob
from .exif import parse_bytes, parse_phash_bytes
from .walker import FileEntry, Walker

log = logging.getLogger(__name__)


# NAS 연결 오류가 연달아 이만큼 나면 스캔을 중단한다. 한두 번은 순간적인 끊김으로 본다.
_MAX_CONSECUTIVE_UNAVAILABLE = 5


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _folders_payload(nas_id: str, root: str) -> str:
    # nas_id 종류를 포함해 retry 시 어느 스캐너로 다시 돌릴지 알 수 있게 한다.
    kind = "dsm" if nas_id.startswith("dsm:") else "local"
    return json.dumps([{"kind": kind, "path": str(root)}], ensure_ascii=False)


def _clear_failed(session: Session, folders_payload: str) -> None:
    """같은 폴더의 과거 실패 잡을 정리. 한 폴더에 수백 개씩 쌓이는 것을 방지."""
    deleted = session.execute(
        ScanJob.__table__.delete().where(
            ScanJob.state == "failed",
            ScanJob.folders == folders_payload,
        )
    ).rowcount or 0
    if deleted:
        log.info("cleared %d prior failed scan_jobs for folders=%s", deleted, folders_payload)


def purge_finished_scans(session_factory: Callable[[], Session], days: int = 30) -> int:
    """오래전에 끝난 스캔 기록을 지운다. 전체 재스캔이 매일 폴더 수만큼 남겨 계속 쌓인다."""
    with session_factory() as s:
        n = s.execute(
            ScanJob.__table__.delete().where(
                ScanJob.state.in_(("done", "interrupted")),
                ScanJob.finished_at < _utc_now() - timedelta(days=days),
            )
        ).rowcount or 0
        s.commit()
    return n


def record_failed_scan(
    session_factory: Callable[[], Session], nas_id: str, root: str, exc: Exception
) -> int:
    """시작도 못 한 스캔(NAS 로그인·연결 실패)을 실패로 남긴다 — 화면에 보이고 자동 재시도되게."""
    payload = _folders_payload(nas_id, root)
    with session_factory() as s:
        _clear_failed(s, payload)
        job = ScanJob(
            state="failed", folders=payload, error=redact_sid(str(exc)) or type(exc).__name__,
            finished_at=_utc_now(),
        )
        s.add(job)
        s.commit()
        return job.id


def run_scan(
    session_factory: Callable[[], Session],
    walker: Walker,
    root: str,
    report: dict | None = None,
) -> int:
    """root 폴더를 walker로 스캔. ScanJob.id 반환. 파일 단위 commit으로 재개 가능.

    report를 주면 이 스캔의 failed_dirs / unread를 담아 준다 (전체 재스캔의 일괄 판정용).
    """
    log.info("scan start: nas_id=%s root=%s", walker.nas_id, root)

    folders_payload = _folders_payload(walker.nas_id, root)

    with session_factory() as s:
        _clear_failed(s, folders_payload)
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
            unavailable = 0
            for entry in walker.walk(root):
                try:
                    outcome = _process_file(s, walker, entry)
                except Exception as exc:  # noqa: BLE001
                    # 파일 하나(손상된 EXIF, 거대한 파노라마, 동시 스캔의 중복 삽입 등) 때문에
                    # 스캔 전체를 버리지 않는다. NAS 로그인·연결 실패는 이후 파일도 다 실패하므로 중단.
                    if isinstance(exc, (DSMError, NASNotConfigured)) and is_unavailable(exc):
                        raise
                    unavailable = unavailable + 1 if is_unavailable(exc) else 0
                    if unavailable >= _MAX_CONSECUTIVE_UNAVAILABLE:
                        raise
                    s.rollback()
                    log.warning("scan: skipping %s: %s", entry.path, redact_sid(str(exc)))
                    outcome = "failed"
                else:
                    unavailable = 0
                job.discovered += 1
                if outcome == "new":
                    job.new_photos += 1
                elif outcome == "changed":
                    job.changed += 1
                elif outcome in ("skipped", "excluded"):
                    job.skipped += 1
                elif outcome == "failed":
                    unread.add(entry.path)
                s.commit()
            if report is not None:
                report["failed_dirs"] = list(getattr(walker, "failed_dirs", None) or [])
                report["unread"] = unread
            gone = _mark_missing_after_walk(s, walker, root, walk_started, unread)
            if gone:
                log.info("scan %d: marked %d photos missing (not found under %s)", job_id, gone, root)
            job.state = "done"
            job.finished_at = _utc_now()
            bad_dirs = len(getattr(walker, "failed_dirs", None) or [])
            if unread or bad_dirs:
                job.error = f"읽지 못한 파일 {len(unread)}개, 폴더 {bad_dirs}개 — 다음 스캔에서 다시 시도합니다"
            s.commit()
    except Exception as exc:
        log.exception("scan failed")
        with session_factory() as s:
            j = s.get(ScanJob, job_id)
            if j:
                j.state = "failed"
                j.error = redact_sid(str(exc)) or type(exc).__name__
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

    walker가 failed_dirs를 제공하지 않으면(목록 실패를 알 수 없음) 아무것도 하지 않는다.
    """
    failed_dirs = getattr(walker, "failed_dirs", None)
    if failed_dirs is None:
        return 0
    return mark_missing(
        session, walker.nas_id, [root], walk_started, failed_dirs, unread
    )


def mark_missing(
    session: Session,
    nas_id: str,
    roots: list[str],
    since: datetime,
    failed_dirs: list[str] | set[str],
    unread: set[str],
) -> int:
    """roots를 모두 훑은 뒤, 경로가 하나도 살아 있지 않은 active 사진을 'missing'으로 표시.

    사진은 경로가 하나라도 살아 있으면 active로 둔다. 살아 있다고 보는 경로:
      - since 이후에 보았다 (last_seen_at >= since)
      - 확인 범위 밖이다 (다른 nas_id, 어느 root 아래도 아님) — 판단하지 않음
      - 목록을 읽지 못한 폴더(failed_dirs) 아래이거나 읽기만 실패한 파일(unread)
    전체 재스캔은 roots를 함께 넘긴다 — 폴더를 옮긴 사진은 옛 경로와 새 경로가 서로 다른
    root에 있어서, root 하나씩 보면 '다른 경로가 범위 밖'이라 영원히 missing이 되지 않았다.
    경로 행은 지우지 않는다 — 옮겨진 폴더 찾기(relocate)가 옛 경로를 단서로 쓴다.
    같은 파일이 다시 스캔되면 _process_file이 active로 되돌린다.
    """
    dsm = nas_id.startswith("dsm:")
    norm = ["/" + r.strip("/") if dsm else r.rstrip("/\\") for r in roots]
    norm_set = set(norm)
    sep = "/" if dsm else os.sep
    prefixes = tuple(r + sep for r in norm)
    failed_set = {d.rstrip("/\\") for d in failed_dirs}
    failed_prefixes = tuple(d + sep for d in failed_set)

    def in_scope(n: str, path: str) -> bool:
        return n == nas_id and (path in norm_set or path.startswith(prefixes))

    def alive(n: str, path: str, seen: datetime | None) -> bool:
        if not in_scope(n, path):
            return True
        if seen is not None and seen.replace(tzinfo=None) >= since:
            return True
        return path in unread or path in failed_set or path.startswith(failed_prefixes)

    # 범위 판정은 파이썬에서 (root가 수천 개일 수 있다). 후보: 오래된 경로가 있는 active 사진.
    candidates = session.execute(
        select(PhotoPath.photo_id)
        .join(Photo, Photo.id == PhotoPath.photo_id)
        .where(
            Photo.state == "active",
            PhotoPath.nas_id == nas_id,
            PhotoPath.last_seen_at < since,
        )
        .distinct()
    ).scalars().all()
    if not candidates:
        return 0

    paths_by_photo: dict[int, list[tuple[str, str, datetime | None]]] = {}
    for i in range(0, len(candidates), 500):
        chunk = candidates[i : i + 500]
        for pid, n, path, seen in session.execute(
            select(PhotoPath.photo_id, PhotoPath.nas_id, PhotoPath.path, PhotoPath.last_seen_at)
            .where(PhotoPath.photo_id.in_(chunk))
        ):
            paths_by_photo.setdefault(pid, []).append((n, path, seen))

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
            reactivate(session, pp.photo)
        return "skipped"

    excluded = None
    if pp is None:
        # 사용자가 라이브러리에서 지운 파일 — 내려받지 않고 건너뛴다. 그 뒤 편집됐으면 새 파일로 본다.
        excluded = session.execute(
            select(ExcludedFile).where(
                ExcludedFile.nas_id == walker.nas_id, ExcludedFile.path == entry.path
            )
        ).scalar_one_or_none()
        if (
            excluded is not None
            and excluded.size_bytes == entry.size_bytes
            and excluded.mtime.replace(tzinfo=timezone.utc) == entry.mtime
        ):
            return "excluded"

    content = walker.read(entry.path)  # 읽기 실패는 run_scan이 처리한다
    sha = _sha256(content)
    photo = session.execute(
        select(Photo).where(Photo.sha256 == sha)
    ).scalar_one_or_none()

    is_new_photo = photo is None
    if is_new_photo and pp is None and _is_excluded_content(session, sha):
        # 지운 사진이 옮겨졌거나 수정 시각만 바뀌었다. 새 위치도 적어 두어 다시 내려받지 않게.
        if excluded is None:
            excluded = ExcludedFile(nas_id=walker.nas_id, path=entry.path)
            session.add(excluded)
        excluded.size_bytes = entry.size_bytes
        excluded.mtime = entry.mtime
        excluded.sha256 = sha
        return "excluded"
    if excluded is not None:
        session.delete(excluded)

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
        reactivate(session, photo)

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


def reactivate(session: Session, photo: Photo) -> None:
    """사라졌던 사진을 되살린다. 그 사이 평가가 실패로 끝났으면 다시 대기열에 넣는다."""
    if photo.state != "missing":
        return
    photo.state = "active"
    if not _has_eval_or_pending(session, photo.id):
        _enqueue_basic(session, photo.id, priority=5)


def _is_excluded_content(session: Session, sha: str) -> bool:
    return (
        session.execute(
            select(ExcludedFile.id).where(ExcludedFile.sha256 == sha).limit(1)
        ).scalar_one_or_none()
        is not None
    )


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
