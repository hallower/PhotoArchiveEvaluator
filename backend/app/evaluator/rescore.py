"""기존 임베딩을 재사용해 prompt 점수만 빠르게 재계산.

prompt가 바뀌어도 사진 임베딩은 유지되므로 CLIP forward 없이 cosine 만 계산하면 된다.
대량 사진(수만)도 수 초 안에 재평가 가능.

또한 미학(aesthetic) 점수의 정규화 공식이 바뀌었을 때 raw_score로부터
ai_score를 재계산하는 헬퍼도 제공한다 (모델 forward 없이 곱셈만 — 매우 빠름).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from ..ai.gpu import GPU_LOCK
from ..ai.embed import EmbeddingModel, cosine_similarity
from ..ai.embedding_models import ACTIVE as ACTIVE_EMBED
from ..ai.embedding_models import LEGACY as LEGACY_EMBED
from ..ai.embedding_models import load_model as load_embed_model
from ..ai.local.aesthetic import MODEL_ID as AESTHETIC_MODEL_ID
from ..ai.local.aesthetic import normalize_raw as aesthetic_normalize
from ..settings_store import get_documentary_prompt, get_eval_prompt
from ..storage.models import Embedding, EvalJob, Evaluation, Photo
from .worker import DOCUMENTARY_MODEL_ID, PROMPT_MODEL_ID

log = logging.getLogger(__name__)


# 슬롯별로 재채점을 한 번에 하나만. 두 재채점이 겹치면 이전 프롬프트로 계산한 쪽이
# 나중에 커밋돼 최종 점수가 될 수 있었다(최신 행이 이긴다).
_slot_locks: dict[str, threading.Lock] = {
    PROMPT_MODEL_ID: threading.Lock(),
    DOCUMENTARY_MODEL_ID: threading.Lock(),
}


def _rescore_slot(
    session_factory: Callable[[], Session],
    get_prompt: Callable[[Session], str],
    slot_model_id: str,
    score_fn_name: str,
) -> int:
    """저장된 임베딩으로 한 점수 슬롯(prompt/documentary)을 재계산.

    현재 모델(SigLIP 2) 임베딩이 있는 사진은 그것으로, 아직 이전 모델(CLIP) 임베딩만 있는
    사진은 CLIP으로 계산한다 — 모델마다 변환식이 다르다(ai/embedding_models.py).
    프롬프트는 lock을 잡은 뒤에 읽는다 — 기다리는 동안 바뀐 최신 프롬프트로 계산하도록.
    끝나면 이 슬롯의 이전 행을 지워 사진마다 최신 1행만 남긴다(재채점마다 쌓이지 않게).
    """
    with _slot_locks[slot_model_id]:
        with session_factory() as s:
            prompt = get_prompt(s)
        added = _rescore_slot_locked(session_factory, prompt, slot_model_id, score_fn_name)
        pruned = _prune_old_rows(session_factory, slot_model_id)
    log.info("%s rescore: added=%d pruned_old=%d", slot_model_id, added, pruned)
    return added


def _prune_old_rows(session_factory: Callable[[], Session], slot_model_id: str) -> int:
    """슬롯에서 사진마다 가장 최근(id 최대) 행만 남긴다. 화면·API는 최신 행만 쓴다."""
    with session_factory() as s:
        n = s.execute(
            text(
                "DELETE FROM evaluations WHERE model_id = :m AND id NOT IN "
                "(SELECT MAX(id) FROM evaluations WHERE model_id = :m GROUP BY photo_id)"
            ),
            {"m": slot_model_id},
        ).rowcount or 0
        s.commit()
    return int(n)


def _rescore_slot_locked(
    session_factory: Callable[[], Session],
    prompt: str,
    slot_model_id: str,
    score_fn_name: str,
) -> int:
    added = 0
    done: set[int] = set()
    for spec in (ACTIVE_EMBED, LEGACY_EMBED):
        with session_factory() as s:
            rows = s.execute(
                select(Embedding.photo_id, Embedding.vector).where(
                    Embedding.model_id == spec.model_id,
                    Embedding.model_version == spec.model_version,
                )
            ).all()
            rows = [r for r in rows if r[0] not in done]
            if not rows:
                continue
            model = load_embed_model(spec.model_id)
            with GPU_LOCK:  # 평가 워커와 같은 모델을 공유 — forward 직렬화
                text_vec = model.embed_text(prompt).vector
            score_fn = getattr(spec, score_fn_name)
            for photo_id, vector in rows:
                sim = cosine_similarity(vector, text_vec)
                s.add(
                    Evaluation(
                        photo_id=photo_id,
                        model_id=slot_model_id,
                        model_version=spec.model_version,
                        ai_score=score_fn(sim),
                        raw_score=sim,
                        raw_response=json.dumps({"prompt": prompt}, ensure_ascii=False),
                    )
                )
                done.add(photo_id)
                added += 1
            s.commit()
    return added


def rescore_prompt(
    session_factory: Callable[[], Session],
    embed_model: EmbeddingModel | None = None,  # noqa: ARG001 — 호환용 (모델은 임베딩별로 고름)
) -> int:
    """모든 photo에 대해 prompt 점수를 재계산. 추가된 evaluations 행 수 반환."""
    return _rescore_slot(session_factory, get_eval_prompt, PROMPT_MODEL_ID, "prompt_score")


def rescore_documentary(
    session_factory: Callable[[], Session],
    embed_model: EmbeddingModel | None = None,  # noqa: ARG001 — 호환용
) -> int:
    """저장된 image embedding으로 documentary 점수만 재계산 (텍스트 임베딩만 새로 계산).

    임베딩이 없는 사진은 처리할 수 없다. 그런 사진까지 커버하려면
    `ensure_documentary_coverage()`를 사용.
    """
    return _rescore_slot(
        session_factory, get_documentary_prompt, DOCUMENTARY_MODEL_ID, "doc_score"
    )


_bg_guard = threading.Lock()
_bg_state: dict[str, dict[str, bool]] = {}


def request_rescore(kind: str) -> bool:
    """백그라운드 재채점 요청. kind: 'prompt' | 'documentary'.

    이미 같은 종류가 돌고 있으면 새 스레드를 띄우지 않고, 끝난 뒤 한 번 더 돌게 표시한다
    (그 사이 저장된 최신 프롬프트로). 새로 시작했으면 True.
    """
    if kind not in ("prompt", "documentary"):
        raise ValueError(kind)
    with _bg_guard:
        st = _bg_state.setdefault(kind, {"running": False, "again": False})
        if st["running"]:
            st["again"] = True
            return False
        st["running"] = True
    threading.Thread(target=_bg_loop, args=(kind,), daemon=True, name=f"{kind}-rescore").start()
    return True


def _bg_loop(kind: str) -> None:
    from ..storage.db import SessionLocal

    fn = rescore_prompt if kind == "prompt" else rescore_documentary
    while True:
        try:
            fn(SessionLocal)
        except Exception:  # noqa: BLE001
            log.exception("%s rescore failed", kind)
        with _bg_guard:
            st = _bg_state[kind]
            if st["again"]:
                st["again"] = False
                continue
            st["running"] = False
            return


def ensure_documentary_coverage(
    session_factory: Callable[[], Session],
    embed_model: EmbeddingModel | None = None,
) -> dict:
    """모든 active 사진에 documentary 점수가 보장되도록 한다 (공격적 모드).

    단계별:
    1) 임베딩이 있는 사진 → cosine으로 즉시 doc 점수 추가 (rescore_documentary 위임).
       이전에 doc 점수가 없던 사진도, 있던 사진도 모두 갱신된 점수가 추가됨.
    2) 임베딩이 없는 active 사진들에 대해:
       a) 이미 pending/in_progress basic 잡 있음 → 그대로 둠 (워커가 처리)
       b) 실패(failed) basic 잡 있음 → pending으로 reset (재시도) + attempts 0
       c) 잡 없음 → 새 basic 잡 큐잉
    3) 마지막에 실제로 doc 점수가 여전히 누락된 active 사진 수를 다시 집계해 보고.

    반환: {"rescored", "reset_failed", "queued_new", "already_queued", "still_missing", "active_total"}
    """
    rescored = rescore_documentary(session_factory, embed_model=embed_model)

    reset_failed = 0
    queued_new = 0
    already_queued = 0

    with session_factory() as s:
        # 임베딩이 없는 active photos
        embed_subq = select(Embedding.photo_id).where(
            Embedding.model_id.in_((ACTIVE_EMBED.model_id, LEGACY_EMBED.model_id))
        )
        no_embed_ids: list[int] = list(
            s.execute(
                select(Photo.id).where(
                    Photo.state == "active",
                    Photo.id.notin_(embed_subq),
                )
            ).scalars().all()
        )

        if no_embed_ids:
            # 각 photo의 가장 최신 basic eval_job 1건의 상태를 가져와 분기.
            jobs = s.execute(
                select(EvalJob).where(
                    EvalJob.kind == "basic",
                    EvalJob.photo_id.in_(no_embed_ids),
                )
            ).scalars().all()
            latest_job_by_photo: dict[int, EvalJob] = {}
            for j in jobs:
                cur = latest_job_by_photo.get(j.photo_id)
                if cur is None or j.id > cur.id:
                    latest_job_by_photo[j.photo_id] = j

            for pid in no_embed_ids:
                latest = latest_job_by_photo.get(pid)
                if latest is None:
                    s.add(EvalJob(photo_id=pid, kind="basic", state="pending", priority=5))
                    queued_new += 1
                elif latest.state in ("pending", "in_progress"):
                    already_queued += 1
                elif latest.state == "failed":
                    latest.state = "pending"
                    latest.attempts = 0
                    latest.last_error = None
                    latest.started_at = None
                    latest.finished_at = None
                    reset_failed += 1
                else:  # done — 그러나 임베딩이 없다? race / 잘못된 상태 → 새 잡 추가
                    s.add(EvalJob(photo_id=pid, kind="basic", state="pending", priority=5))
                    queued_new += 1
        s.commit()

        # 최종 진단: 여전히 doc 점수가 없는 active 사진 수
        doc_subq = select(Evaluation.photo_id).where(
            Evaluation.model_id == DOCUMENTARY_MODEL_ID
        )
        still_missing = s.execute(
            select(Photo.id).where(
                Photo.state == "active",
                Photo.id.notin_(doc_subq),
            )
        ).scalars().all()

        active_total = s.execute(
            select(Photo.id).where(Photo.state == "active")
        ).scalars().all()

    log.info(
        "documentary coverage: rescored=%d reset_failed=%d queued_new=%d already_queued=%d still_missing=%d active=%d",
        rescored, reset_failed, queued_new, already_queued, len(still_missing), len(active_total),
    )
    return {
        "rescored": rescored,
        "reset_failed": reset_failed,
        "queued_new": queued_new,
        "already_queued": already_queued,
        "still_missing": len(still_missing),
        "still_missing_sample_ids": [int(p) for p in still_missing[:10]],
        "active_total": len(active_total),
    }


def recalibrate_aesthetic(session_factory: Callable[[], Session]) -> int:
    """기존 aesthetic Evaluation 행의 ai_score를 raw_score 기준으로 다시 계산.

    정규화 공식이 바뀌었을 때 모델을 다시 돌리지 않고 DB만 업데이트하는 용도.
    raw_score가 None인 행은 건드리지 않는다. 변경된 행 수 반환.
    """
    with session_factory() as s:
        # 시작할 때마다 10만 행 넘게 훑으므로 필요한 컬럼만 읽는다.
        rows = s.execute(
            select(Evaluation.id, Evaluation.raw_score, Evaluation.ai_score).where(
                Evaluation.model_id == AESTHETIC_MODEL_ID,
                Evaluation.raw_score.is_not(None),
            )
        ).all()
        changed = [
            {"id": r.id, "ai_score": new}
            for r in rows
            if (new := aesthetic_normalize(float(r.raw_score))) != r.ai_score
        ]
        if changed:
            s.execute(update(Evaluation), changed)
            s.commit()
        updated = len(changed)
    log.info("aesthetic recalibrate: updated=%d evaluations", updated)
    return updated
