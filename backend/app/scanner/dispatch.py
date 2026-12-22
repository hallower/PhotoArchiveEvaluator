"""스캔 시작 디스패처.

scan_jobs.folders JSON 또는 raw 경로 목록을 받아 적절한 스캐너(local/dsm)를 백그라운드로 시작.
재시도 로직과 자동 스케줄러에서 공통으로 사용한다.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..nas.credentials import load_config, load_device_id, load_password
from ..nas.session import is_unavailable
from ..settings_store import (
    LAST_FULL_RESCAN,
    SCAN_DSM_PATHS,
    SCAN_LOCAL_PATHS,
    get_paths_list,
    set_paths_list,
    set_value,
)
from ..storage.models import PhotoPath
from ._runner import mark_missing
from .dsm import DSMScanner
from .local import LocalScanner

log = logging.getLogger(__name__)

_WIN_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


def parse_folders(folders_json: str) -> list[dict]:
    """scan_jobs.folders 파싱. 구버전(list[str])과 신버전(list[dict]) 모두 호환."""
    try:
        data = json.loads(folders_json)
    except json.JSONDecodeError:
        return []

    out: list[dict] = []
    if isinstance(data, list):
        for it in data:
            if isinstance(it, str):
                out.append({"kind": _guess_kind(it), "path": it})
            elif isinstance(it, dict) and "path" in it:
                out.append({"kind": it.get("kind") or _guess_kind(it["path"]), "path": it["path"]})
    return out


def _guess_kind(path: str) -> str:
    """경로 문자열만으로 local/dsm 추정.

    규칙:
    1) Windows 드라이브 문자(C:\\, D:\\) → local
    2) 로컬에 실제 존재하는 절대경로 → local
    3) 그 외 (DSM 일반 경로 또는 leading / 빠진 잔재) → dsm
    """
    if _WIN_DRIVE.match(path):
        return "local"
    try:
        p = Path(path)
        if p.is_absolute() and p.is_dir():
            return "local"
    except OSError:
        pass
    return "dsm"


def make_dsm_scanner(session_factory: Callable[[], Session]) -> DSMScanner | None:
    """저장된 설정으로 스캐너를 만든다. NAS 설정이나 비밀번호가 없으면 None."""
    with session_factory() as s:
        config = load_config(s)
    password = load_password(config.username) if config else None
    if config is None or not password:
        log.warning("DSM scan not possible — NAS not configured or password missing")
        return None
    return DSMScanner(
        session_factory, config, password, device_id=load_device_id(config.username)
    )


def start_scan(
    session_factory: Callable[[], Session],
    item: dict,
) -> bool:
    """단일 폴더에 대한 스캔을 백그라운드 스레드로 시작. 시작 가능하면 True."""
    kind = item.get("kind") or _guess_kind(item["path"])
    path = item["path"]

    if kind == "local":
        p = Path(path).resolve()
        if not p.is_dir():
            log.warning("skip local scan — not a directory: %s", path)
            return False
        scanner = LocalScanner(session_factory)
        threading.Thread(
            target=scanner.scan, args=(p,), daemon=True, name=f"scan-local-{p.name}"
        ).start()
        return True

    if kind in ("dsm", "relocate"):
        dsm = make_dsm_scanner(session_factory)
        if dsm is None:
            return False
        if kind == "relocate":
            from .relocate import start_relocate

            return start_relocate(session_factory, dsm, path) is not None
        threading.Thread(
            target=dsm.scan, args=(path,), daemon=True, name=f"scan-dsm-{path}"
        ).start()
        return True

    return False


def start_scans_for_job(session_factory: Callable[[], Session], folders_json: str) -> int:
    """이전 ScanJob의 folders를 재현. 시작된 스캔 수 반환."""
    started = 0
    for item in parse_folders(folders_json):
        if start_scan(session_factory, item):
            started += 1
    return started


def _parent_dir(nas_id: str, path: str) -> str:
    """경로의 부모 디렉터리. local은 OS-aware, DSM은 POSIX."""
    if nas_id == "local":
        return os.path.dirname(path) or path
    return posixpath.dirname(path) or path


def _topmost(paths: set[str], sep_chars: tuple[str, ...]) -> list[str]:
    """다른 path의 조상이 되는 path만 남김 (descendant 제거)."""
    sorted_paths = sorted(paths)
    out: list[str] = []
    for p in sorted_paths:
        is_descendant = any(p.startswith(r + s) for r in out for s in sep_chars)
        if not is_descendant:
            out.append(p)
    return out


def remember_root(session: Session, key: str, path: str) -> None:
    """사용자가 직접 스캔한 폴더를 기억한다. 자동 재스캔은 등록된 사진의 폴더만 훑으므로,
    기억해 두지 않으면 그 폴더에 새로 생긴 하위 폴더를 영영 발견하지 못한다."""
    roots = get_paths_list(session, key)
    if path not in roots:
        set_paths_list(session, key, [*roots, path])


# 전체 재스캔은 한 번에 하나만.
_saved_guard = threading.Lock()
_saved_running = False


def scan_saved_paths(session_factory: Callable[[], Session]) -> dict:
    """등록된 모든 사진의 부모 폴더와 저장된 스캔 폴더(top-most)를 재스캔. 비동기 — 즉시 반환.

    /api/settings/scan-saved, CLI 런처(start.bat --scan), 자동 재스캔이 함께 쓴다.
    끝까지 마치면 완료 시각을 LAST_FULL_RESCAN에 남긴다 (scheduler.maybe_auto_rescan).
    """
    global _saved_running
    with session_factory() as session:
        rows = session.execute(select(PhotoPath.nas_id, PhotoPath.path)).all()
        local_set = {p for p in get_paths_list(session, SCAN_LOCAL_PATHS)}
        dsm_set = {"/" + p.strip("/") for p in get_paths_list(session, SCAN_DSM_PATHS)}

    for nas_id, path in rows:
        parent = _parent_dir(nas_id, path)
        if not parent:
            continue
        if nas_id == "local":
            local_set.add(parent)
        elif nas_id.startswith("dsm:"):
            dsm_set.add(parent)

    local_paths = _topmost(local_set, ("\\", "/"))
    dsm_paths = _topmost(dsm_set, ("/",))
    result = {
        "local_paths": local_paths,
        "dsm_paths": dsm_paths,
        "started": {"local": 0, "dsm": 0},
        "already_running": False,
    }

    local_dirs = [p for p in (Path(raw).resolve() for raw in local_paths) if p.is_dir()]
    dsm_scanner = make_dsm_scanner(session_factory) if dsm_paths else None
    if not local_dirs and dsm_scanner is None:
        return result

    with _saved_guard:
        if _saved_running:
            result["already_running"] = True
            return result
        _saved_running = True

    def _run() -> None:
        global _saved_running
        try:
            for p in local_dirs:
                try:
                    LocalScanner(session_factory).scan(p)
                except Exception:  # noqa: BLE001
                    log.exception("local scan-saved failed for %s", p)
            # NAS를 쓸 수 없어 건너뛴 재스캔은 완료로 치지 않는다 — 다음 주기에 다시 시도.
            if dsm_paths and (
                dsm_scanner is None or not _scan_dsm_paths(session_factory, dsm_scanner, dsm_paths)
            ):
                return
            with session_factory() as s:
                set_value(s, LAST_FULL_RESCAN, datetime.now(timezone.utc).isoformat())
        except Exception:  # noqa: BLE001
            log.exception("scan-saved failed")
        finally:
            with _saved_guard:
                _saved_running = False

    threading.Thread(target=_run, daemon=True, name="scan-saved").start()
    result["started"] = {
        "local": len(local_dirs),
        "dsm": len(dsm_paths) if dsm_scanner else 0,
    }
    log.info(
        "scan_saved_paths: local_paths=%d dsm_paths=%d started=%s",
        len(local_paths), len(dsm_paths), result["started"],
    )
    return result


def _scan_dsm_paths(
    session_factory: Callable[[], Session], scanner: DSMScanner, paths: list[str]
) -> bool:
    """폴더들을 순서대로 훑고(NAS 부하 보호) 사라진 사진을 한 번에 판정한다. 중단되면 False."""
    batch_started = datetime.now(timezone.utc).replace(tzinfo=None)
    failed_dirs: set[str] = set()
    unread: set[str] = set()
    for path in paths:
        report: dict = {}
        try:
            job_id = scanner.scan(path, report=report)
        except Exception as exc:  # noqa: BLE001
            if is_unavailable(exc):
                # 폴더가 수천 개일 수 있다 — 하나하나 실패시키지 않고 여기서 멈춘다.
                log.warning("scan-saved stopped at %s: NAS unavailable", path)
                return False
            log.exception("dsm scan-saved failed for %s", path)
            job_id = -1
        if job_id < 0:
            # 실패했거나 다른 스캔이 돌고 있어 건너뜀 — 이 폴더의 사진은 판단하지 않는다.
            failed_dirs.add("/" + path.strip("/"))
        failed_dirs.update(report.get("failed_dirs") or [])
        unread.update(report.get("unread") or ())
    with session_factory() as s:
        gone = mark_missing(s, scanner.nas_id, paths, batch_started, failed_dirs, unread)
    log.info(
        "scan-saved finished: %d folders, %d unreadable — marked %d photos missing",
        len(paths), len(failed_dirs), gone,
    )
    return True
