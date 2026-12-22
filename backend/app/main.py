"""FastAPI 엔트리포인트.

Phase 1 골격: /healthz + 인증.
스캐너·평가 워커·라이브러리 API는 후속 PR에서 점진 추가.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from starlette.middleware.sessions import SessionMiddleware

from .api.advanced import router as advanced_router
from .api.backup import recover_interrupted as recover_backups
from .api.backup import router as backup_router
from .api.contests import router as contests_router
from .api.eval import router as eval_router
from .api.nas import router as nas_router
from .api.photos import router as photos_router
from .api.portfolios import router as portfolios_router
from .api.scan import router as scan_router
from .api.settings import router as settings_router
from .auth.dependencies import require_auth
from .auth.router import router as auth_router
from . import scheduler
from .config import settings
from .evaluator import loop as evaluator_loop
from .evaluator.rescore import recalibrate_aesthetic
from .evaluator.worker import recover_pending
from .storage.db import SessionLocal, engine
from .storage.schema import ensure_current


def _setup_logging() -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(
            settings.log_dir / "app.log", maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8"
        ),
    ]
    from .nas.dsm import RedactSidFilter

    for h in handlers:
        h.addFilter(RedactSidFilter())
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    # httpx는 요청마다 전체 URL(DSM 세션 ID 포함)을 INFO로 남긴다 — 경고 이상만.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _resolve_session_secret() -> str:
    """env > data_dir/session.key > 자동 생성."""
    if settings.session_secret_env:
        return settings.session_secret_env
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    key_path = settings.data_dir / "session.key"
    if key_path.exists():
        return key_path.read_text().strip()
    secret = secrets.token_urlsafe(48)
    key_path.write_text(secret)
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        # Windows는 chmod 의미 제한적. .gitignore와 ACL로 1차 보호.
        pass
    return secret


@asynccontextmanager
async def lifespan(app: FastAPI):
    _setup_logging()
    settings.thumb_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(__name__)
    logger.info("startup: data_dir=%s db_url=%s", settings.data_dir, settings.db_url)
    ensure_current(engine)
    # 비정상 종료된 in_progress 잡을 pending으로 복구 (SPEC §5.2)
    with SessionLocal() as session:
        recovered = recover_pending(session)
    if recovered:
        logger.info("recovered %d in_progress eval_jobs to pending", recovered)
    # 이전 프로세스에서 끊긴 스캔 잡 정리 — 화면이 진행 중으로 남거나 자동 재스캔이 막히지 않게.
    from .scanner._runner import purge_finished_scans
    from .scanner.relocate import recover_interrupted

    interrupted = recover_interrupted(SessionLocal)
    if interrupted:
        logger.info("marked %d interrupted scan_jobs", interrupted)
    if purged := purge_finished_scans(SessionLocal):
        logger.info("removed %d old finished scan_jobs", purged)
    if n := recover_backups():
        logger.info("marked %d interrupted backups", n)
    # 미학 정규화 공식이 변경되었을 수 있으므로 raw_score → ai_score 재계산 (idempotent).
    try:
        updated = recalibrate_aesthetic(SessionLocal)
        if updated:
            logger.info("aesthetic score recalibrated: %d evaluations updated", updated)
    except Exception as exc:  # noqa: BLE001
        logger.warning("aesthetic recalibration skipped: %s", exc)
    # PAE_AUTOSCAN=1 이면 시작 시 저장된 폴더를 자동 재스캔 (start.bat --scan에서 사용).
    if settings.autoscan:
        try:
            from .scanner.dispatch import scan_saved_paths

            r = scan_saved_paths(SessionLocal)
            logger.info(
                "PAE_AUTOSCAN: started local=%d dsm=%d (paths=%d/%d)",
                r["started"]["local"], r["started"]["dsm"],
                len(r["local_paths"]), len(r["dsm_paths"]),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("PAE_AUTOSCAN failed: %s", exc)
    scheduler.start()
    evaluator_loop.start(SessionLocal)
    try:
        yield
    finally:
        evaluator_loop.stop()
        scheduler.stop()
        try:
            from .nas.session import close_shared_client

            close_shared_client()
        except Exception:  # noqa: BLE001
            logger.warning("DSM shared client cleanup failed", exc_info=True)


app = FastAPI(
    title="Photo Archive Evaluator",
    version="0.1.0",
    lifespan=lifespan,
    # 로그인 없이 API 전체 구조가 보이므로 기본은 닫는다.
    docs_url="/docs" if settings.api_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.api_docs else None,
)

app.add_middleware(
    SessionMiddleware,
    secret_key=_resolve_session_secret(),
    same_site="lax",
    https_only=settings.cookie_secure,
    max_age=settings.cookie_max_age_days * 24 * 60 * 60,
)

app.include_router(auth_router)
app.include_router(scan_router)
app.include_router(eval_router)
app.include_router(photos_router)
app.include_router(nas_router)
app.include_router(settings_router)
app.include_router(portfolios_router)
app.include_router(backup_router)
app.include_router(advanced_router)
app.include_router(contests_router)


@app.get("/healthz")
def healthz() -> dict:
    """기본 헬스체크. DB 연결 라운드트립 포함. 인증 불필요."""
    db_ok = False
    try:
        with SessionLocal() as session:
            db_ok = session.execute(select(1)).scalar() == 1
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).exception("db health check failed: %s", exc)

    return {
        "status": "ok" if db_ok else "degraded",
        "db_ok": db_ok,
        "time": datetime.now(timezone.utc).isoformat(),
        "version": app.version,
    }


@app.get("/api/me", dependencies=[Depends(require_auth)])
def me() -> dict:
    """인증 동작 검증용. 후속 사용자 프로필 엔드포인트로 확장 가능."""
    return {"authenticated": True}


# 프론트엔드 정적 파일 서빙. /api/* 라우트는 위에서 먼저 매치되므로 안전.
# 단일 페이지 앱(SPA): 알 수 없는 경로는 index.html로 폴백한다(프론트 라우팅을 위해).
_FRONTEND_DIST = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


def _mount_frontend() -> None:
    if not _FRONTEND_DIST.exists():
        return

    # /assets/* 등 빌드된 정적 자원
    app.mount(
        "/assets",
        StaticFiles(directory=_FRONTEND_DIST / "assets"),
        name="assets",
    )

    @app.get("/", include_in_schema=False)
    def _root() -> FileResponse:
        return FileResponse(_FRONTEND_DIST / "index.html")

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa_fallback(full_path: str) -> FileResponse:
        # /api나 /assets는 위에서 먼저 매치되므로 여기 도달하면 SPA 라우트로 간주.
        # 인증 없이 열려 있는 경로라 dist 밖(../, 절대경로, 인코딩된 ..)은 절대 내주지 않는다.
        dist_root = _FRONTEND_DIST.resolve()
        try:
            candidate = (dist_root / full_path).resolve()
        except (OSError, ValueError):
            candidate = None
        if candidate is not None and candidate.is_relative_to(dist_root) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(dist_root / "index.html")


_mount_frontend()
