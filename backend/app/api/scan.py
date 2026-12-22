"""스캔 API (로컬 폴더 / NAS).

스캔은 별도 데몬 스레드에서 진행. 진행 상태는 GET /api/scan/jobs/{id}로 조회.
"""

from __future__ import annotations

import threading
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from sqlalchemy import select

from ..auth.dependencies import require_auth
from ..nas.credentials import load_config, load_device_id, load_password
from ..scanner.dispatch import remember_root, start_scans_for_job
from ..scanner.relocate import start_relocate
from ..scanner.dsm import DSMScanner
from ..scanner.local import LocalScanner
from ..settings_store import SCAN_DSM_PATHS, SCAN_LOCAL_PATHS
from ..storage.db import SessionLocal, get_session
from ..storage.models import PhotoPath, ScanJob

router = APIRouter(
    prefix="/api/scan",
    tags=["scan"],
    dependencies=[Depends(require_auth)],
)


class _LocalScanRequest(BaseModel):
    folder: str


class _DSMScanRequest(BaseModel):
    folder: str  # DSM 절대 경로 (예: /photo/My Pictures-2023)


@router.post("/local", status_code=status.HTTP_202_ACCEPTED)
def scan_local(req: _LocalScanRequest, session: Session = Depends(get_session)) -> dict:
    p = Path(req.folder).resolve()
    if not p.exists() or not p.is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "folder not found or not a directory")

    remember_root(session, SCAN_LOCAL_PATHS, str(p))
    scanner = LocalScanner(SessionLocal)
    thread = threading.Thread(target=scanner.scan, args=(p,), daemon=True, name="scan-local")
    thread.start()
    return {"folder": str(p), "queued": True}


@router.post("/dsm", status_code=status.HTTP_202_ACCEPTED)
def scan_dsm(req: _DSMScanRequest, session: Session = Depends(get_session)) -> dict:
    config = load_config(session)
    if config is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "NAS not configured")
    password = load_password(config.username)
    if not password:
        raise HTTPException(status.HTTP_409_CONFLICT, "NAS password missing")
    device_id = load_device_id(config.username)
    folder = "/" + req.folder.strip().strip("/")
    if folder == "/":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "empty folder path")
    remember_root(session, SCAN_DSM_PATHS, folder)

    scanner = DSMScanner(SessionLocal, config, password, device_id=device_id)
    thread = threading.Thread(
        target=scanner.scan,
        args=(folder,),
        daemon=True,
        name="scan-dsm",
    )
    thread.start()
    return {"folder": folder, "queued": True, "nas_id": scanner.nas_id}


@router.get("/jobs/{job_id}")
def get_scan_job(job_id: int, session: Session = Depends(get_session)) -> dict:
    job = session.get(ScanJob, job_id)
    if not job:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "scan job not found")
    return _serialize_job(job)


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scan_job(job_id: int, session: Session = Depends(get_session)) -> None:
    n = session.execute(
        ScanJob.__table__.delete().where(ScanJob.id == job_id)
    ).rowcount
    session.commit()
    if not n:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "scan job not found")


@router.post("/jobs/{job_id}/retry", status_code=status.HTTP_202_ACCEPTED)
def retry_scan_job(job_id: int, session: Session = Depends(get_session)) -> dict:
    job = session.get(ScanJob, job_id)
    if not job:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "scan job not found")
    started = start_scans_for_job(SessionLocal, job.folders)
    if not started:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "스캔을 시작하지 못했습니다 — NAS 설정과 폴더를 확인하거나, 진행 중인 스캔이 끝난 뒤 다시 시도하세요",
        )
    return {"queued": True, "started": started}


@router.post("/retry-failed", status_code=status.HTTP_202_ACCEPTED)
def retry_failed(session: Session = Depends(get_session)) -> dict:
    """state=failed인 모든 잡을 재시작. 즉시 실행 (사용자 강제 트리거).

    동일 folders payload는 1번만 재시도(같은 폴더에 누적된 실패 잡이 N개여도 N번 안 돌게).
    """
    rows = session.execute(
        select(ScanJob).where(ScanJob.state == "failed")
    ).scalars().all()
    seen_folders: set[str] = set()
    started = 0
    for job in rows:
        if job.folders in seen_folders:
            continue
        seen_folders.add(job.folders)
        started += start_scans_for_job(SessionLocal, job.folders)
    return {
        "queued": True,
        "retried_jobs": len(rows),
        "deduped_unique": len(seen_folders),
        "started_scans": started,
    }


@router.post("/rescan-nas", status_code=status.HTTP_202_ACCEPTED)
def rescan_nas(session: Session = Depends(get_session)) -> dict:
    """옮겨진 NAS 폴더를 찾아 사진 경로를 다시 연결하고, 안 되면 전체 스캔한다.

    1) 사라진 폴더와 이름이 같은 폴더를 NAS에서 찾아, 파일 이름·크기·수정 시각이 같으면
       원본을 내려받지 않고 경로만 바꾼다 (scanner/relocate.py).
    2) 이름으로 찾지 못한 폴더가 남으면 공유 루트(예: /photo) 전체를 일반 스캔한다.
    썸네일 깨짐 안내 배너에서 호출.
    """
    rows = session.execute(
        select(PhotoPath.path).where(PhotoPath.nas_id.like("dsm:%")).distinct()
    ).scalars()
    roots = sorted({"/" + p.strip("/").split("/", 1)[0] for p in rows if p.strip("/")})
    if not roots:
        raise HTTPException(status.HTTP_409_CONFLICT, "no NAS photos in library")

    config = load_config(session)
    if config is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "NAS not configured")
    password = load_password(config.username)
    if not password:
        raise HTTPException(status.HTTP_409_CONFLICT, "NAS password missing")
    scanner = DSMScanner(SessionLocal, config, password, device_id=load_device_id(config.username))

    started, already, job_ids = [], [], []
    for root in roots:
        # 이 프로세스에서 실제로 돌고 있는지로 판단한다. DB의 running 상태는 서버가 중간에
        # 꺼지면 그대로 남아 있어(끊긴 잡) 믿을 수 없다.
        job_id = start_relocate(SessionLocal, scanner, root)
        if job_id is None:
            already.append(root)
            continue
        started.append(root)
        job_ids.append(job_id)
    # job_ids: 화면은 이 잡들만 직접 조회해 완료를 판단한다.
    return {"started": started, "already_running": already, "job_ids": job_ids}


class _BulkDeleteJobs(BaseModel):
    state: str | None = None  # 'failed', 'done', etc. — None이면 ids 사용
    ids: list[int] | None = None


@router.delete("/jobs", status_code=status.HTTP_200_OK)
def bulk_delete_jobs(body: _BulkDeleteJobs, session: Session = Depends(get_session)) -> dict:
    if body.state is None and not body.ids:
        return {"deleted": 0}
    stmt = ScanJob.__table__.delete()
    if body.ids:
        stmt = stmt.where(ScanJob.id.in_(body.ids))
    if body.state:
        stmt = stmt.where(ScanJob.state == body.state)
    n = session.execute(stmt).rowcount or 0
    session.commit()
    return {"deleted": int(n)}


@router.get("/jobs")
def list_scan_jobs(
    session: Session = Depends(get_session),
    limit: int = 20,
    state: str | None = None,
) -> list[dict]:
    stmt = ScanJob.__table__.select().order_by(ScanJob.id.desc())
    if state:
        stmt = stmt.where(ScanJob.state == state)
    stmt = stmt.limit(limit)
    rows = session.execute(stmt).fetchall()
    out: list[dict] = []
    for row in rows:
        # row는 RowMapping. ORM으로 다시 가져오는 비용 회피.
        out.append({
            "id": row.id,
            "state": row.state,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            "discovered": row.discovered,
            "new_photos": row.new_photos,
            "changed": row.changed,
            "skipped": row.skipped,
            "error": row.error,
            "folders": row.folders,
        })
    return out


def _serialize_job(job: ScanJob) -> dict:
    return {
        "id": job.id,
        "state": job.state,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "discovered": job.discovered,
        "new_photos": job.new_photos,
        "changed": job.changed,
        "skipped": job.skipped,
        "error": job.error,
        "folders": job.folders,
    }
