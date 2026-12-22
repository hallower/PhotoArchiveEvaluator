"""NAS에서 옮겨진 폴더를 찾아 사진 경로를 다시 연결한다 (원본을 내려받지 않음).

배경: NAS에서 폴더를 옮기면 DB의 경로가 끊겨 썸네일·평가가 실패한다. 일반 재스캔은
새 경로의 파일을 전부 내려받아 sha256을 계산해야 같은 사진인지 알 수 있어 비싸다.

방법
1. DB 경로에서 "프로젝트 폴더"(공유 루트 아래 2단계, 예: /photo/<분류>/<프로젝트>)를 뽑는다.
2. NAS의 같은 깊이 폴더 목록만 조회해(요청 수십 번) DB에는 있는데 NAS에 없는 폴더를 찾는다.
3. 사라진 폴더와 **이름이 같은** 폴더를 NAS의 다른 위치에서 찾는다(옮겨도 이름은 유지된다).
4. 그 폴더를 walk하며 상대 경로 + 크기 + 수정 시각이 DB와 같은 파일은 경로만 바꾼다.
   File Station에서 옮기면 수정 시각이 유지되므로 내려받을 필요가 없다.
5. 맞지 않은 파일이 있는 폴더만 일반 스캔(다운로드 + sha256)으로 처리한다.
6. 이름으로 찾지 못한 폴더가 남으면 공유 루트 전체를 일반 스캔한다. 이때는 이미 다시
   연결된 파일을 건너뛰므로, 실제로 내려받는 것은 정말 새로운 파일뿐이다.

진행 상황은 ScanJob(folders=[{"kind": "relocate", "path": root}])으로 기록한다 — 후속
일반 스캔이 모두 끝난 뒤에 done이 되므로, 프론트엔드는 이 잡으로 완료를 판단할 수 있다.
"""

from __future__ import annotations

import json
import logging
import posixpath
import threading
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..nas.dsm import DSMClient, DSMError, redact_sid
from ..nas.identity import adopt_moved_paths
from ..nas.session import get_shared_client
from ..storage.models import Photo, PhotoPath, ScanJob
from ._runner import reactivate, run_scan
from .dsm import DSMScanner, DSMWalker, _ACTIVE_GUARD, _ACTIVE_SCANS, _get_host_lock, _host_label

log = logging.getLogger(__name__)

# 공유 루트 아래 몇 단계를 "프로젝트 폴더"로 볼지. /photo/<분류>/<프로젝트>
_PROJECT_DEPTH = 2
# 수정 시각 비교 허용 오차(초) — 파일 시스템에 따라 초 단위 반올림 차이가 날 수 있다.
_MTIME_TOLERANCE_SEC = 2


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class RelocateResult:
    missing_folders: int = 0
    found_folders: int = 0
    relinked: int = 0
    unmatched: int = 0
    unresolved: list[str] = field(default_factory=list)
    rescanned: list[str] = field(default_factory=list)
    full_scan: bool = False


def _project_of(path: str, root: str) -> str | None:
    """'/photo/A/B/c/d.jpg' → '/photo/A/B' (root='/photo'). 너무 얕으면 None."""
    root_parts = root.rstrip("/").split("/")
    parts = path.split("/")
    depth = len(root_parts) + _PROJECT_DEPTH
    if len(parts) <= depth:  # 프로젝트 폴더 바로 아래 파일이 아니면(더 얕으면) 제외
        return None
    return "/".join(parts[:depth])


def _list_dirs(client: DSMClient, folder: str) -> list[dict]:
    out: list[dict] = []
    offset = 0
    while True:
        page = client.list_folder(folder, offset=offset, limit=1000, with_size=False)
        out.extend(f for f in page if f.get("isdir"))
        if len(page) < 1000:
            return out
        offset += 1000


def _nas_project_dirs(client: DSMClient, root: str) -> tuple[set[str], dict[str, list[str]]]:
    """NAS의 프로젝트 깊이 폴더 전체(set)와 이름 → 경로 목록. 시스템 폴더(#, .)는 제외."""
    existing: set[str] = set()
    by_name: dict[str, list[str]] = defaultdict(list)
    level = [root.rstrip("/")]
    for depth in range(1, _PROJECT_DEPTH + 1):
        nxt: list[str] = []
        for folder in level:
            try:
                dirs = _list_dirs(client, folder)
            except DSMError as exc:
                log.info("relocate: cannot list %s (%s) — skipped", folder, exc)
                continue
            for d in dirs:
                name = d.get("name", "")
                if name.startswith(("#", ".", "@")):
                    continue
                nxt.append(d["path"])
                if depth == _PROJECT_DEPTH:
                    existing.add(d["path"])
                    by_name[name].append(d["path"])
        level = nxt
    return existing, by_name


def _same_mtime(db_mtime: datetime, nas_mtime: datetime) -> bool:
    if db_mtime.tzinfo is None:
        db_mtime = db_mtime.replace(tzinfo=timezone.utc)
    return abs((db_mtime - nas_mtime).total_seconds()) <= _MTIME_TOLERANCE_SEC


@dataclass(frozen=True)
class _DBPath:
    id: int
    photo_id: int
    nas_id: str
    path: str
    size_bytes: int
    mtime: datetime


def _relink_folder(
    session_factory: Callable[[], Session],
    walker: DSMWalker,
    old_dir: str,
    new_dir: str,
    by_path: dict[str, _DBPath],
) -> tuple[int, int]:
    """new_dir 아래 파일을 old_dir 기준 상대 경로로 DB와 맞춰 경로를 바꾼다. (relinked, unmatched).

    NAS walk(네트워크) 동안에는 DB에 쓰지 않는다 — SQLite 쓰기 잠금을 오래 잡으면 평가
    워커가 막힌다. 일치 목록을 모은 뒤 짧은 트랜잭션 하나로 반영한다.
    """
    matches: list[tuple[_DBPath, str]] = []
    unmatched = 0
    for entry in walker.walk(new_dir):
        old_path = old_dir + entry.path[len(new_dir):]
        row = by_path.get(old_path)
        if row is None or row.size_bytes != entry.size_bytes or not _same_mtime(row.mtime, entry.mtime):
            unmatched += 1
            continue
        matches.append((row, entry.path))

    relinked = 0
    now = _utc_now()
    with session_factory() as s:
        for row, new_path in matches:
            pp = s.get(PhotoPath, row.id)
            if pp is None:
                continue
            # 이전 재스캔이 이미 새 경로를 따로 추가해 둔 경우 — 옛 경로만 지운다.
            dup = s.execute(
                select(PhotoPath).where(PhotoPath.nas_id == row.nas_id, PhotoPath.path == new_path)
            ).scalar_one_or_none()
            if dup is not None:
                if dup.photo_id != row.photo_id:
                    unmatched += 1  # 같은 경로에 다른 사진 — 일반 스캔에 맡긴다
                    continue
                dup.last_seen_at = now
                s.delete(pp)
            else:
                pp.path = new_path
                pp.last_seen_at = now
            photo = s.get(Photo, row.photo_id)
            if photo is not None:
                photo.last_seen_at = now
                reactivate(s, photo)
            by_path.pop(row.path, None)
            relinked += 1
        s.commit()
    return relinked, unmatched


def relocate(session_factory: Callable[[], Session], client: DSMClient, walker: DSMWalker, root: str) -> RelocateResult:
    """옮겨진 폴더를 찾아 다시 연결하고, 필요한 곳만 일반 스캔한다."""
    res = RelocateResult()
    root = "/" + root.strip("/")

    # DB 경로는 값으로 읽어 두고 세션을 닫는다 (NAS 조회 동안 DB를 잡지 않음).
    with session_factory() as s:
        rows = s.execute(
            select(
                PhotoPath.id, PhotoPath.photo_id, PhotoPath.nas_id,
                PhotoPath.path, PhotoPath.size_bytes, PhotoPath.mtime,
            ).where(
                # 이 NAS 계정의 경로만 — 다른 계정(nas_id)의 같은 경로와 섞이지 않게.
                PhotoPath.nas_id == walker.nas_id,
                # LIKE는 경로의 _ %를 와일드카드로 해석하므로 substr로 접두어 비교.
                func.substr(PhotoPath.path, 1, len(root) + 1) == root + "/",
            )
        ).all()
    by_path: dict[str, _DBPath] = {r.path: _DBPath(*r) for r in rows}
    db_projects = {p for p in (_project_of(path, root) for path in by_path) if p}

    existing, by_name = _nas_project_dirs(client, root)
    missing = sorted(db_projects - existing)
    res.missing_folders = len(missing)
    log.info("relocate %s: %d project folders in DB, %d missing on NAS",
             root, len(db_projects), len(missing))

    to_scan: list[str] = []
    for old_dir in missing:
        name = posixpath.basename(old_dir)
        candidates = [d for d in by_name.get(name, []) if d != old_dir]
        if not candidates:
            res.unresolved.append(old_dir)
            continue
        folder_relinked = 0
        for new_dir in candidates:
            relinked, unmatched = _relink_folder(session_factory, walker, old_dir, new_dir, by_path)
            folder_relinked += relinked
            res.relinked += relinked
            res.unmatched += unmatched
            if unmatched:
                to_scan.append(new_dir)
            log.info("relocate: %s -> %s relinked=%d unmatched=%d",
                     old_dir, new_dir, relinked, unmatched)
        if folder_relinked:
            res.found_folders += 1
        else:
            res.unresolved.append(old_dir)

    # 이름으로 찾지 못한 폴더가 있으면 공유 루트 전체 스캔(이미 연결된 파일은 건너뜀).
    if res.unresolved:
        res.full_scan = True
        res.rescanned = [root]
        log.info("relocate: %d folders not found by name — full scan of %s",
                 len(res.unresolved), root)
        run_scan(session_factory, walker, root)
    else:
        for folder in dict.fromkeys(to_scan):
            res.rescanned.append(folder)
            run_scan(session_factory, walker, folder)
    return res


_RELOCATE_MARKER = '"kind": "relocate"'


def recover_interrupted(session_factory: Callable[[], Session]) -> int:
    """서버 시작 시: 이전 프로세스에서 끊긴 스캔 잡(pending/running)을 interrupted로 표시.

    스캔 스레드는 프로세스와 함께 사라지므로 시작 시점의 running 잡은 모두 끊긴 것이다.
    그대로 두면 화면이 '진행 중'으로 남고, 자동 재스캔(maybe_auto_rescan)은 running 잡이
    하나라도 있으면 시작하지 않으므로 영영 멈춘다. failed가 아니라 interrupted로 두어
    재시도 스케줄러가 곧바로 다시 돌리지 않게 한다 — 일반 스캔은 자동 재스캔이,
    경로 복구는 사용자가 버튼으로 다시 시작한다.
    """
    with session_factory() as s:
        jobs = s.execute(
            select(ScanJob).where(ScanJob.state.in_(("pending", "running")))
        ).scalars().all()
        for j in jobs:
            j.state = "interrupted"
            j.finished_at = _utc_now()
            if _RELOCATE_MARKER in (j.folders or ""):
                j.error = "서버 재시작으로 중단됨 — [옮겨진 폴더 찾기]로 다시 시작하세요"
            else:
                j.error = "서버 재시작으로 중단됨 — 자동 재스캔이 다시 실행합니다"
        s.commit()
        return len(jobs)


def start_relocate(
    session_factory: Callable[[], Session], scanner: DSMScanner, root: str
) -> int | None:
    """경로 복구를 시작하고 ScanJob id를 돌려준다. 이미 돌고 있으면 None.

    자리 확보와 잡 생성은 호출 스레드에서 바로 한다 — 버튼을 두 번 눌러도 하나만 돌고,
    호출자는 받은 id로 완료 여부를 직접 확인할 수 있다.
    """
    root = "/" + root.strip("/")
    key = (scanner.nas_id, f"relocate:{root}")
    with _ACTIVE_GUARD:
        if key in _ACTIVE_SCANS or (scanner.nas_id, root) in _ACTIVE_SCANS:
            return None
        _ACTIVE_SCANS.add(key)

    try:
        folders = json.dumps([{"kind": "relocate", "path": root}], ensure_ascii=False)
        with session_factory() as s:
            job = ScanJob(state="running", folders=folders)
            s.add(job)
            s.commit()
            job_id = job.id
        threading.Thread(
            target=_run_relocate,
            args=(session_factory, scanner, root, key, job_id),
            daemon=True,
            name=f"relocate-{root}",
        ).start()
    except BaseException:
        with _ACTIVE_GUARD:
            _ACTIVE_SCANS.discard(key)
        raise
    return job_id


def _run_relocate(
    session_factory: Callable[[], Session],
    scanner: DSMScanner,
    root: str,
    key: tuple[str, str],
    job_id: int,
) -> None:
    """백그라운드 스레드 본체. 결과를 ScanJob에 남기고 끝나면 자리를 비운다."""
    log.info("relocate start: root=%s job_id=%d", root, job_id)
    try:
        # 다른 DSM 스캔과 같은 host 락 — 동시에 NAS를 두드리지 않게.
        with _get_host_lock(_host_label(scanner._config.base_url)):
            client = get_shared_client()
            adopt_moved_paths(session_factory, client, scanner.nas_id)
            walker = DSMWalker(client, nas_id=scanner.nas_id)
            res = relocate(session_factory, client, walker, root)
        with session_factory() as s:
            j = s.get(ScanJob, job_id)
            j.state = "done"
            j.finished_at = _utc_now()
            j.discovered = res.relinked + res.unmatched
            j.changed = res.relinked  # 다시 연결한 파일 수
            j.skipped = len(res.unresolved)  # 이름으로 찾지 못한 폴더 수
            if res.unresolved:
                shown = ", ".join(res.unresolved[:5])
                more = f" 외 {len(res.unresolved) - 5}개" if len(res.unresolved) > 5 else ""
                j.error = f"이름으로 찾지 못한 폴더 {len(res.unresolved)}개 (전체 스캔 실행): {shown}{more}"
            s.commit()
        log.info("relocate done: %s", res)
    except Exception as exc:  # noqa: BLE001
        log.exception("relocate failed")
        with session_factory() as s:
            j = s.get(ScanJob, job_id)
            if j:
                j.state = "failed"
                j.error = redact_sid(str(exc))[:1000]
                j.finished_at = _utc_now()
                s.commit()
    finally:
        with _ACTIVE_GUARD:
            _ACTIVE_SCANS.discard(key)
