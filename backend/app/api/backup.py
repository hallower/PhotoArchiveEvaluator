"""DB 백업 API.

POST /api/backup            — DB를 NAS에 즉시 백업 (백그라운드)
GET  /api/backup            — 백업 이력

한 번에 하나만 실행한다. 성공하면 같은 위치(NAS 또는 로컬)의 최근 KEEP_COPIES개만 남긴다.
설정의 backup.auto_days가 0보다 크면 scheduler가 그 간격으로 자동 실행한다.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..auth.dependencies import require_auth
from ..config import settings
from ..nas.dsm import redact_sid
from ..nas.session import NASNotConfigured, get_shared_client
from ..settings_store import get_backup_auto_days
from ..storage.db import SessionLocal, get_session
from ..storage.models import Backup, Photo

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/backup",
    tags=["backup"],
    dependencies=[Depends(require_auth)],
)

# 백업에는 앱 비밀번호 해시와 NAS 접속 정보가 들어 있다 — 공유 사진 폴더(/photo)가 아니라
# 이 계정만 보는 홈 폴더에 둔다.
BACKUP_DIR_ON_NAS = "/home/.photoarchive/backups"
KEEP_COPIES = 5  # 사본 하나가 1GB를 넘으므로 위치별로 이만큼만 남긴다
_FAILED_RETRY = timedelta(hours=6)  # 자동 백업이 실패했을 때 다시 시도하는 간격
_TMP_PREFIX = "db_dump_"

_running = threading.Lock()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _db_path() -> Path:
    """SQLite URL에서 파일 경로 추출."""
    url = settings.db_url
    if not url.startswith("sqlite"):
        raise RuntimeError("backup only supports sqlite")
    # sqlite:///./data/photo_archive.sqlite → ./data/photo_archive.sqlite
    parsed = urlparse(url)
    path_part = parsed.path
    if path_part.startswith("/"):
        # sqlite:///abs/path or sqlite:///./relative
        return Path(path_part[1:])
    return Path(path_part)


def _run_backup(backup_id: int) -> None:
    """SQLite VACUUM INTO로 일관된 스냅샷 생성 후 NAS로 업로드."""
    src_db = _db_path()
    ts = _utc_now().strftime("%Y%m%d_%H%M%S")
    tmp_dump = settings.data_dir / f"{_TMP_PREFIX}{ts}.sqlite"

    with SessionLocal() as session:
        bkp = session.get(Backup, backup_id)
        if bkp is None:
            return

    try:
        # 1) VACUUM INTO 스냅샷
        conn = sqlite3.connect(str(src_db))
        try:
            conn.execute("VACUUM INTO ?", (tmp_dump.as_posix(),))
        finally:
            conn.close()
        size = tmp_dump.stat().st_size

        with SessionLocal() as session:
            photo_count = session.execute(select(func.count(Photo.id))).scalar() or 0

        # 2) NAS 업로드 (기본) — DSM 미구성이면 로컬 backups/ 폴더로 fallback
        nas_target: str | None = None
        note: str | None = None
        try:
            # 공유 클라이언트 — 스캔·썸네일·평가가 함께 쓰므로 여기서 logout/close 하지 않는다.
            client = get_shared_client()
            # 디렉터리 보장 (_call이 세션 만료 시 재로그인까지 처리 → 아래 업로드의 sid가 유효)
            _ensure_dsm_dir(client, BACKUP_DIR_ON_NAS)
            nas_target = f"{BACKUP_DIR_ON_NAS}/photoarchive_{ts}.sqlite"
            _upload_to_dsm(client, tmp_dump, nas_target)
        except Exception as exc:  # noqa: BLE001
            if not isinstance(exc, NASNotConfigured):
                reason = redact_sid(str(exc)) or type(exc).__name__
                log.warning("NAS upload failed, falling back to local: %s", reason)
                note = f"NAS에 올리지 못해 이 PC에만 저장했습니다: {reason}"[:1000]
            local_dir = settings.data_dir / "backups"
            local_dir.mkdir(parents=True, exist_ok=True)
            target = local_dir / f"photoarchive_{ts}.sqlite"
            shutil.move(tmp_dump, target)  # 같은 볼륨이라 1GB 넘는 파일을 복사하지 않는다
            nas_target = f"local:{target}"

        with SessionLocal() as session:
            bkp = session.get(Backup, backup_id)
            if bkp:
                bkp.state = "done"
                bkp.finished_at = _utc_now()
                bkp.nas_path = nas_target
                bkp.size_bytes = size
                bkp.photo_count = int(photo_count)
                bkp.error = note
                session.commit()
        try:
            _prune_old_copies()
        except Exception as exc:  # noqa: BLE001 — 정리 실패가 백업 성공을 뒤집지 않게
            log.warning("old backup cleanup failed: %s", redact_sid(str(exc)))
    except Exception as exc:  # noqa: BLE001
        log.exception("backup failed")
        with SessionLocal() as session:
            bkp = session.get(Backup, backup_id)
            if bkp:
                bkp.state = "failed"
                bkp.error = redact_sid(str(exc))[:1000]
                bkp.finished_at = _utc_now()
                session.commit()
    finally:
        try:
            tmp_dump.unlink(missing_ok=True)
        except OSError:
            pass


def _prune_old_copies() -> None:
    """위치별로 최근 KEEP_COPIES개를 넘는 사본을 지운다. 이 앱이 만들어 기록한 파일만 대상."""
    with SessionLocal() as session:
        rows = session.execute(
            select(Backup)
            .where(Backup.state == "done", Backup.nas_path.is_not(None))
            .order_by(Backup.id.desc())
        ).scalars().all()
        local = [b for b in rows if b.nas_path.startswith("local:")]
        nas = [b for b in rows if b.nas_path.startswith(BACKUP_DIR_ON_NAS + "/")]
        for b in local[KEEP_COPIES:]:
            Path(b.nas_path.removeprefix("local:")).unlink(missing_ok=True)
            session.delete(b)
            session.commit()
        for b in nas[KEEP_COPIES:]:
            get_shared_client().delete_file(b.nas_path)
            session.delete(b)
            session.commit()


def recover_interrupted() -> int:
    """서버 시작 시: 끊긴 백업을 failed로 바꾸고 남은 임시 스냅샷을 지운다."""
    for tmp in settings.data_dir.glob(f"{_TMP_PREFIX}*.sqlite*"):
        try:
            tmp.unlink()
        except OSError as exc:
            log.warning("could not remove leftover snapshot %s: %s", tmp.name, exc)
    with SessionLocal() as session:
        n = session.execute(
            update(Backup)
            .where(Backup.state == "running")
            .values(state="failed", error="서버가 종료되어 중단됨", finished_at=_utc_now())
        ).rowcount
        session.commit()
    return n


def start_backup() -> int | None:
    """백업을 백그라운드로 시작하고 id를 돌려준다. 이미 진행 중이면 None."""
    if not _running.acquire(blocking=False):
        return None

    def run(backup_id: int) -> None:
        try:
            _run_backup(backup_id)
        finally:
            _running.release()

    try:
        with SessionLocal() as session:
            bkp = Backup(state="running")
            session.add(bkp)
            session.commit()
            bid = bkp.id
        threading.Thread(target=run, args=(bid,), daemon=True, name="backup").start()
    except BaseException:
        _running.release()
        raise
    return bid


def maybe_auto_backup() -> bool:
    """자동 백업 주기가 지났으면 시작. 실패한 뒤에는 _FAILED_RETRY 후 다시 시도한다."""
    with SessionLocal() as session:
        days = get_backup_auto_days(session)
        if days <= 0:
            return False
        last = session.execute(select(Backup).order_by(Backup.id.desc()).limit(1)).scalar()
        if last is not None:
            started = last.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            wait = _FAILED_RETRY if last.state == "failed" else timedelta(days=days)
            if _utc_now() - started < wait:
                return False
    log.info("auto-backup: starting (every %d days)", days)
    return start_backup() is not None


def _ensure_dsm_dir(client, path: str) -> None:
    """DSM에 폴더가 없으면 생성. 부모 폴더는 존재한다고 가정."""
    parent, _, name = path.rstrip("/").rpartition("/")
    if not parent:
        parent = "/"
    # CreateFolder API
    client._call(
        "SYNO.FileStation.CreateFolder",
        2,
        "create",
        folder_path=parent,
        name=name,
        force_parent="true",
    )


def _upload_to_dsm(client, local_file: Path, dest_full_path: str) -> None:
    """SYNO.FileStation.Upload로 파일 업로드."""
    import httpx

    parent, _, name = dest_full_path.rstrip("/").rpartition("/")
    params = {
        "api": "SYNO.FileStation.Upload",
        "version": "2",
        "method": "upload",
        "_sid": client._sid,
    }
    data = {
        "path": parent,
        "create_parents": "true",
        "overwrite": "true",
    }
    with local_file.open("rb") as f:
        files = {"file": (name, f, "application/octet-stream")}
        resp = httpx.post(
            f"{client.base_url}/webapi/entry.cgi",
            params=params,
            data=data,
            files=files,
            timeout=300,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"DSM upload failed: HTTP {resp.status_code}")
    j = resp.json()
    if not j.get("success"):
        raise RuntimeError(f"DSM upload failed: {j.get('error')}")


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def trigger_backup() -> dict:
    bid = start_backup()
    if bid is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "백업이 이미 진행 중입니다")
    return {"queued": True, "id": bid}


@router.get("")
def list_backups(session: Session = Depends(get_session), limit: int = 20) -> list[dict]:
    rows = session.execute(
        select(Backup).order_by(Backup.id.desc()).limit(limit)
    ).scalars().all()
    return [
        {
            "id": b.id,
            "state": b.state,
            "started_at": b.started_at.isoformat() if b.started_at else None,
            "finished_at": b.finished_at.isoformat() if b.finished_at else None,
            "nas_path": b.nas_path,
            "size_bytes": b.size_bytes,
            "photo_count": b.photo_count,
            "error": b.error,
        }
        for b in rows
    ]
