"""평가 큐 API.

GET  /api/eval/queue         — 상태별 카운트(pending/in_progress/done/failed)
POST /api/eval/process       — 백그라운드 워커 1회 트리거
GET  /api/eval/reembed       — SigLIP 2 재임베딩 진행 상황
PUT  /api/eval/reembed       — 재임베딩 일시정지/재개
"""

from __future__ import annotations

import threading

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth.dependencies import require_auth
from ..evaluator.rescore import recalibrate_aesthetic, request_rescore
from ..evaluator.worker import EvaluatorWorker
from ..settings_store import (
    DEFAULT_DOCUMENTARY_PROMPT,
    DEFAULT_EVAL_PROMPT,
    EVAL_DOCUMENTARY_PROMPT,
    EVAL_PROMPT,
    get_documentary_prompt,
    get_eval_prompt,
    set_value,
)
from ..storage.db import SessionLocal, get_session
from ..storage.models import EvalJob

router = APIRouter(
    prefix="/api/eval",
    tags=["eval"],
    dependencies=[Depends(require_auth)],
)


class _ProcessRequest(BaseModel):
    max_jobs: int | None = None


class _PromptUpdate(BaseModel):
    prompt: str


@router.get("/queue")
def queue_stats(session: Session = Depends(get_session)) -> dict:
    rows = session.execute(
        select(EvalJob.state, func.count()).group_by(EvalJob.state)
    ).all()
    counts = {state: count for state, count in rows}
    counts.setdefault("pending", 0)
    counts.setdefault("in_progress", 0)
    counts.setdefault("done", 0)
    counts.setdefault("failed", 0)
    return counts


@router.post("/process", status_code=status.HTTP_202_ACCEPTED)
def trigger_process(req: _ProcessRequest) -> dict:
    worker = EvaluatorWorker(SessionLocal)
    thread = threading.Thread(
        target=worker.run,
        kwargs={"max_jobs": req.max_jobs},
        daemon=True,
        name="evaluator",
    )
    thread.start()
    return {"queued": True, "max_jobs": req.max_jobs}


@router.get("/prompt")
def get_prompt(session: Session = Depends(get_session)) -> dict:
    return {
        "prompt": get_eval_prompt(session),
        "default": DEFAULT_EVAL_PROMPT,
    }


@router.put("/prompt")
def put_prompt(body: _PromptUpdate, session: Session = Depends(get_session)) -> dict:
    text = body.prompt.strip()
    if not text:
        text = DEFAULT_EVAL_PROMPT
    changed = text != get_eval_prompt(session)
    set_value(session, EVAL_PROMPT, text)
    if changed:  # PUT /api/settings와 같게 — 점수가 저장된 프롬프트와 어긋나지 않게
        request_rescore("prompt")
    return {"prompt": text, "prompt_rescored": changed}


@router.post("/rescore-prompt", status_code=status.HTTP_202_ACCEPTED)
def trigger_rescore_prompt() -> dict:
    """저장된 임베딩만으로 prompt 점수를 재계산 (CLIP forward 불필요)."""
    return {"queued": True, "started": request_rescore("prompt")}


@router.post("/recalibrate-aesthetic")
def trigger_recalibrate_aesthetic() -> dict:
    """미학 점수 정규화 공식 변경 시 raw_score로부터 ai_score를 재계산.

    모델 forward 없이 곱셈만 — 동기 처리(수만 행도 1초 미만).
    """
    updated = recalibrate_aesthetic(SessionLocal)
    return {"updated": updated}


@router.get("/documentary-prompt")
def get_documentary_prompt_endpoint(session: Session = Depends(get_session)) -> dict:
    return {
        "prompt": get_documentary_prompt(session),
        "default": DEFAULT_DOCUMENTARY_PROMPT,
    }


@router.put("/documentary-prompt")
def put_documentary_prompt(
    body: _PromptUpdate, session: Session = Depends(get_session)
) -> dict:
    text = body.prompt.strip()
    if not text:
        text = DEFAULT_DOCUMENTARY_PROMPT
    changed = text != get_documentary_prompt(session)
    set_value(session, EVAL_DOCUMENTARY_PROMPT, text)
    if changed:
        request_rescore("documentary")
    return {"prompt": text, "prompt_rescored": changed}


@router.post("/rescore-documentary", status_code=status.HTTP_202_ACCEPTED)
def trigger_rescore_documentary() -> dict:
    """저장된 임베딩으로 documentary 점수를 재계산 (CLIP text forward 1회만)."""
    return {"queued": True, "started": request_rescore("documentary")}


class _ReembedToggle(BaseModel):
    enabled: bool


@router.get("/reembed")
def get_reembed_status(session: Session = Depends(get_session)) -> dict:
    """새 임베딩 모델(SigLIP 2) 재임베딩 진행 상황."""
    from ..evaluator import reembed

    return reembed.status(session)


@router.put("/reembed")
def put_reembed(body: _ReembedToggle, session: Session = Depends(get_session)) -> dict:
    """재임베딩 일시정지/재개. 평가 큐가 빌 때만 돌기 때문에 새 사진 평가는 막지 않는다."""
    from ..evaluator import reembed

    reembed.set_enabled(session, body.enabled)
    return reembed.status(session)
