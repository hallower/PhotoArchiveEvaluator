"""평가 워커.

eval_jobs(state='pending')을 우선순위 순으로 dequeue → AI 어댑터 호출 →
evaluations 행 추가. 실패 시 attempts 증가, MAX_ATTEMPTS 초과 시 'failed' 격리.

재개 정책 (SPEC §5.2)
- 시작 시 in_progress → pending으로 일괄 복구 (recover_pending)
- 잡당 attempts MAX_ATTEMPTS=3
- pending이 비면 종료 (max_jobs를 None으로 하면 큐 소진까지 처리)
"""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

import json

from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import Session

from ..ai.gpu import GPU_LOCK
from ..ai.image import open_rgb
from ..ai.base import CaptionModel, ScoreModel, TagModel
from ..ai.embed import EmbeddingModel, cosine_similarity
from ..ai.embedding_models import ACTIVE as ACTIVE_EMBED
from ..ai.embedding_models import load_model as load_embed_model
from ..nas.dsm import redact_sid
from ..nas.session import get_shared_client
from ..settings_store import get_documentary_prompt, get_eval_prompt
from ..storage.models import Embedding, EvalJob, Evaluation, Photo, PhotoPath, PhotoTag, Tag
from .pause import as_pause

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3

# GPU 직렬화: 다중 워커가 model.forward()를 동시에 호출하면 PyTorch 내부 상태가
# 깨질 수 있어 단일 GPU에서는 lock으로 직렬화한다. 모델 forward 자체는 짧고
# (~0.7s), I/O(다운로드, DB)는 lock 밖에서 병렬 진행되므로 다중 워커 효과가 있다.
# 검색·재채점(API 스레드)도 같은 lock을 쓴다 (ai/gpu.py).
_gpu_lock = GPU_LOCK


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@functools.cache
def default_score_model() -> ScoreModel:
    """프로세스 1회 로드. AestheticV25는 SigLIP 가중치 다운로드 + GPU 메모리를 차지."""
    from ..ai.local.aesthetic import AestheticV25

    return AestheticV25()


def default_embed_model() -> EmbeddingModel:
    """현재 임베딩 모델(SigLIP 2, ~2.1GB VRAM). 프로세스 1회 로드."""
    return load_embed_model(ACTIVE_EMBED.model_id)


@functools.cache
def default_caption_model() -> CaptionModel:
    """BLIP-base. ~500MB VRAM. 첫 호출 시 1GB 다운로드 + ~10초 로드."""
    from ..ai.local.blip import BlipCaption

    return BlipCaption()


_tag_model_lock = threading.Lock()


def default_tag_model() -> TagModel:
    """현재 임베딩 모델의 zero-shot 태거 (같은 이미지 임베딩 재사용).

    워커 스레드들이 시작하자마자 동시에 부르므로 lock으로 1회만 만든다.
    """
    with _tag_model_lock:
        return _build_tag_model()


@functools.cache
def _build_tag_model() -> TagModel:
    from ..ai.local.clip_tagger import CLIPTagger

    # 생성자가 태그 문구들을 GPU로 임베딩한다 — 워커 forward와 겹치지 않게.
    with GPU_LOCK:
        return CLIPTagger(
            embed_model=default_embed_model(),
            threshold=ACTIVE_EMBED.tag_threshold,
            template=ACTIVE_EMBED.tag_template,
        )


# model_id는 점수 슬롯 이름(화면·API가 이 이름으로 조회)이라 모델이 바뀌어도 유지하고,
# 어떤 임베딩 모델로 계산했는지는 model_version에 남긴다.
PROMPT_MODEL_ID = "clip-prompt"
PROMPT_MODEL_VERSION = ACTIVE_EMBED.model_version
DOCUMENTARY_MODEL_ID = "clip-documentary"
DOCUMENTARY_MODEL_VERSION = ACTIVE_EMBED.model_version


def _prompt_score(cosine_sim: float) -> float:
    """현재 임베딩 모델 기준 cosine → 0–100 (미학 prompt 슬롯). 공식은 embedding_models 참조."""
    return ACTIVE_EMBED.prompt_score(cosine_sim)


class EvaluatorWorker:
    def __init__(
        self,
        session_factory: Callable[[], Session],
        score_model: ScoreModel | None = None,
        embed_model: EmbeddingModel | None = None,
        caption_model: CaptionModel | None = None,
        tag_model: TagModel | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._score_model = score_model
        self._embed_model = embed_model
        self._caption_model = caption_model
        self._tag_model = tag_model
        # 동일 프롬프트의 CLIP text embedding을 캐시 (prompt → vec).
        # eval(미학)/documentary 두 슬롯이 독립적으로 캐시된다.
        self._text_vec_cache: dict[str, bytes] = {}

    @property
    def model(self) -> ScoreModel:
        if self._score_model is None:
            self._score_model = default_score_model()
        return self._score_model

    @property
    def embed(self) -> EmbeddingModel:
        if self._embed_model is None:
            self._embed_model = default_embed_model()
        return self._embed_model

    @property
    def captioner(self) -> CaptionModel:
        if self._caption_model is None:
            self._caption_model = default_caption_model()
        return self._caption_model

    @property
    def tagger(self) -> TagModel:
        if self._tag_model is None:
            self._tag_model = default_tag_model()
        return self._tag_model

    def _prompt_text_vector(self, prompt: str) -> bytes:
        """프롬프트의 CLIP text embedding을 캐시. 동일 prompt면 재사용."""
        cached = self._text_vec_cache.get(prompt)
        if cached is not None:
            return cached
        with _gpu_lock:
            cached = self._text_vec_cache.get(prompt)
            if cached is not None:
                return cached
            result = self.embed.embed_text(prompt)
            self._text_vec_cache[prompt] = result.vector
        return result.vector

    def run(self, max_jobs: int | None = None) -> int:
        """큐를 처리한다. 처리한 작업 수 반환. pending이 비면 즉시 종료.

        DSM 클라이언트는 프로세스 전역 공유 — 워커 종료 시 logout/close 하지 않음.
        """
        processed = 0
        while max_jobs is None or processed < max_jobs:
            with self._session_factory() as s:
                got_one = self._process_one(s)
            if not got_one:
                break
            processed += 1
        return processed

    def _process_one(self, session: Session) -> bool:
        job = session.execute(
            select(EvalJob)
            .where(EvalJob.state == "pending", EvalJob.kind == "basic")
            .order_by(EvalJob.priority.desc(), EvalJob.enqueued_at)
            .limit(1)
        ).scalar_one_or_none()

        if job is None:
            return False

        # Race-safe 청구: 다른 워커가 동시에 같은 잡을 가져갔을 수 있으므로
        # UPDATE ... WHERE state='pending'으로 비교-스왑.
        result = session.execute(
            update(EvalJob)
            .where(EvalJob.id == job.id, EvalJob.state == "pending")
            .values(
                state="in_progress",
                started_at=_utc_now(),
                attempts=EvalJob.attempts + 1,
            )
        )
        session.commit()
        if (result.rowcount or 0) == 0:
            # 다른 워커가 이미 가져감
            return True  # 다음 반복에서 다른 잡 시도

        # 다시 조회해 최신 상태(updated attempts) 반영
        job = session.get(EvalJob, job.id)
        if job is None:
            return True
        photo_id = job.photo_id

        try:
            # I/O — lock 밖에서 병렬 (다운로드는 워커 간 동시 진행)
            # 디코딩도 여기서 한 번만 — 모델마다 따로 풀면 그동안 GPU lock을 붙잡고 있게 된다.
            image = open_rgb(self._read_for_photo(session, photo_id))
            # GPU 직렬화 — 단일 GPU에서 model forward가 racing하지 않게 lock
            with _gpu_lock:
                score_result = self.model.score(image)
                image_emb = self.embed.embed_image(image)
                caption_result = self.captioner.caption(image)
            # CPU/DB — lock 밖
            prompt_text = get_eval_prompt(session)
            text_vec = self._prompt_text_vector(prompt_text)
            sim = cosine_similarity(image_emb.vector, text_vec)
            prompt_score = _prompt_score(sim)
            # documentary 점수: 같은 image embedding으로 documentary prompt와 cosine
            doc_prompt_text = get_documentary_prompt(session)
            doc_text_vec = self._prompt_text_vector(doc_prompt_text)
            doc_sim = cosine_similarity(image_emb.vector, doc_text_vec)
            doc_score = ACTIVE_EMBED.doc_score(doc_sim)
            # 태그는 이미 만들어둔 image embedding으로 cosine — 추가 GPU 호출 없음
            tag_result = self.tagger.tag_from_embedding(image_emb.vector)
        except FileNotFoundError as exc:
            # 파일이 옮겨졌거나 지워짐 — 재시도해도 같은 결과이므로 바로 failed.
            log.warning("eval skipped for photo %d: %s", photo_id, exc)
            job.attempts = max(job.attempts, MAX_ATTEMPTS)
            return self._mark_failed(session, job, photo_id, exc, with_traceback=False)
        except Exception as exc:  # noqa: BLE001
            pause = as_pause(exc)
            if pause is None:
                return self._mark_failed(session, job, photo_id, exc)
            # NAS 연결·로그인·GPU 문제는 사진 탓이 아님 — 시도 횟수를 돌려주고 잡을 대기열로
            # 되돌린 뒤 호출자(루프)가 쉬도록 던진다. 다음 잡으로 넘어가면 큐 전체가 실패한다.
            job.attempts = max(0, job.attempts - 1)
            job.state = "pending"
            job.started_at = None
            job.last_error = pause.reason[:1000]
            session.commit()
            raise pause from exc

        # 저장 단계도 실패할 수 있다(DB 잠김 타임아웃, 재임베딩과 같은 사진을 동시에 처리해
        # 임베딩 유니크 충돌 등). 예외를 그대로 올리면 잡이 서버 재시작 때까지 in_progress로 남는다.
        try:
            # 1) 미학 점수 + 캡션 (AestheticV25 + Florence-2)
            session.add(
                Evaluation(
                    photo_id=photo_id,
                    model_id=score_result.model_id,
                    model_version=score_result.model_version,
                    ai_score=score_result.score,
                    raw_score=score_result.raw_score,
                    confidence=score_result.confidence,
                    caption=caption_result.caption,
                    caption_lang=caption_result.lang,
                )
            )
            # 2) CLIP image embedding (upsert)
            _upsert_embedding(session, photo_id, image_emb)
            # 3) prompt 점수 (CLIP cosine)
            session.add(
                Evaluation(
                    photo_id=photo_id,
                    model_id=PROMPT_MODEL_ID,
                    model_version=PROMPT_MODEL_VERSION,
                    ai_score=prompt_score,
                    raw_score=sim,
                    raw_response=json.dumps({"prompt": prompt_text}, ensure_ascii=False),
                )
            )
            # 4) documentary 점수 (CLIP cosine, 같은 image embedding 재사용)
            session.add(
                Evaluation(
                    photo_id=photo_id,
                    model_id=DOCUMENTARY_MODEL_ID,
                    model_version=DOCUMENTARY_MODEL_VERSION,
                    ai_score=doc_score,
                    raw_score=doc_sim,
                    raw_response=json.dumps({"prompt": doc_prompt_text}, ensure_ascii=False),
                )
            )

            # 5) 태그 upsert
            _upsert_tags(session, photo_id, tag_result.tags)

            job.state = "done"
            job.finished_at = _utc_now()
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            return self._mark_failed(session, job, photo_id, exc)
        return True

    def _mark_failed(
        self,
        session: Session,
        job: EvalJob,
        photo_id: int,
        exc: Exception,
        *,
        with_traceback: bool = True,
    ) -> bool:
        if with_traceback:
            log.exception("eval failed for photo %d", photo_id)
        job.last_error = redact_sid(str(exc))[:1000]
        job.finished_at = _utc_now()
        job.state = "failed" if job.attempts >= MAX_ATTEMPTS else "pending"
        if job.state == "pending":
            job.started_at = None
        session.commit()
        return True

    def _read_for_photo(self, session: Session, photo_id: int) -> bytes:
        # 같은 사진(sha256)이 여러 경로에 있을 수 있다 — 파일을 옮기면 재스캔이 새 경로를
        # 추가하고 옛 경로는 남는다. 최근에 본 경로부터 시도하고 없는 경로는 건너뛴다.
        paths = session.execute(
            select(PhotoPath)
            .where(PhotoPath.photo_id == photo_id)
            .order_by(PhotoPath.last_seen_at.desc(), PhotoPath.id.desc())
        ).scalars().all()
        if not paths:
            raise RuntimeError(f"photo {photo_id} has no path")
        missing: FileNotFoundError | None = None
        for pp in paths:
            try:
                return self._read_bytes(session, pp)
            except FileNotFoundError as exc:
                missing = exc
        assert missing is not None
        raise missing

    def _read_bytes(self, session: Session, pp: PhotoPath) -> bytes:
        if pp.nas_id == "local":
            path = Path(pp.path)
            if not path.exists():
                raise FileNotFoundError(f"file missing: {path}")
            return path.read_bytes()
        if pp.nas_id.startswith("dsm:"):
            # 공유 DSMClient — 프로세스에 1번 로그인. SID 만료 시 자동 재로그인.
            return get_shared_client().download(pp.path)
        raise ValueError(f"unsupported nas_id: {pp.nas_id}")


def _upsert_tags(session: Session, photo_id: int, tag_items) -> None:
    """tags 사전에 없으면 추가, photo_tags upsert."""
    if not tag_items:
        return
    # 이 사진의 AI 태그만 지우고 새로. 사용자가 붙인 태그(source='user')는 남긴다.
    session.execute(
        PhotoTag.__table__.delete().where(
            PhotoTag.photo_id == photo_id,
            PhotoTag.tag_id.in_(select(Tag.id).where(Tag.source == "ai")),
        )
    )
    kept = set(
        session.execute(select(PhotoTag.tag_id).where(PhotoTag.photo_id == photo_id)).scalars()
    )
    for item in tag_items:
        tag_obj = session.execute(select(Tag).where(Tag.name == item.name)).scalar_one_or_none()
        if tag_obj is None:
            tag_obj = Tag(name=item.name, source="ai")
            session.add(tag_obj)
            session.flush()
        if tag_obj.id in kept:
            continue  # 사용자가 같은 이름으로 이미 붙인 태그
        kept.add(tag_obj.id)
        session.add(
            PhotoTag(
                photo_id=photo_id,
                tag_id=tag_obj.id,
                confidence=item.confidence,
            )
        )


def _upsert_embedding(session: Session, photo_id: int, emb) -> None:
    existing = session.execute(
        select(Embedding).where(
            Embedding.photo_id == photo_id,
            Embedding.model_id == emb.model_id,
            Embedding.model_version == emb.model_version,
        )
    ).scalar_one_or_none()
    if existing:
        existing.vector = emb.vector
        existing.dim = emb.dim
        existing.created_at = _utc_now()
    else:
        session.add(
            Embedding(
                photo_id=photo_id,
                model_id=emb.model_id,
                model_version=emb.model_version,
                dim=emb.dim,
                vector=emb.vector,
            )
        )


# prompt/documentary 슬롯이 아닌 평가(미학 점수)가 있어야 "평가됨"으로 본다.
_SLOT_MODEL_IDS = (PROMPT_MODEL_ID, DOCUMENTARY_MODEL_ID)
_OPEN_STATES = ("pending", "in_progress")


def _unevaluated_filter():
    """active인데 평가 결과도, 대기 중인 잡도 없는 사진 — 그대로 두면 영영 평가되지 않는다."""
    return (
        Photo.state == "active",
        ~exists().where(
            Evaluation.photo_id == Photo.id, Evaluation.model_id.notin_(_SLOT_MODEL_IDS)
        ),
        Photo.id.notin_(
            select(EvalJob.photo_id).where(
                EvalJob.kind == "basic", EvalJob.state.in_(_OPEN_STATES)
            )
        ),
    )


def count_unevaluated(session: Session) -> int:
    return session.execute(
        select(func.count()).select_from(Photo).where(*_unevaluated_filter())
    ).scalar_one()


def requeue_unevaluated(session: Session) -> int:
    """평가되지 않은 채 남은 사진을 다시 대기열에 넣는다. 실패한 잡이 있으면 그 잡을 되살린다."""
    ids = list(session.execute(select(Photo.id).where(*_unevaluated_filter())).scalars())
    if not ids:
        return 0
    failed: dict[int, EvalJob] = {}
    for job in session.execute(
        select(EvalJob)
        .where(EvalJob.kind == "basic", EvalJob.state == "failed")
        .order_by(EvalJob.id)
    ).scalars():
        failed[job.photo_id] = job  # 가장 최근 것이 남는다
    for pid in ids:
        job = failed.get(pid)
        if job is None:
            session.add(EvalJob(photo_id=pid, kind="basic", state="pending", priority=5))
            continue
        job.state = "pending"
        job.attempts = 0
        job.last_error = None
        job.started_at = None
        job.finished_at = None
    session.commit()
    return len(ids)


def recover_pending(session: Session) -> int:
    """시작 시 in_progress → pending 복구 (SPEC §5.2).

    이미 MAX_ATTEMPTS번 시도한 잡은 failed로 — 프로세스를 죽이는 사진(CUDA OOM, 디코더
    크래시 등)이 재시작할 때마다 다시 시도되지 않게.
    """
    exhausted = session.execute(
        update(EvalJob)
        .where(EvalJob.state == "in_progress", EvalJob.attempts >= MAX_ATTEMPTS)
        .values(
            state="failed",
            finished_at=_utc_now(),
            last_error="interrupted repeatedly (server stopped during evaluation)",
        )
    ).rowcount or 0
    rowcount = session.execute(
        update(EvalJob)
        .where(EvalJob.state == "in_progress")
        .values(state="pending", started_at=None)
    ).rowcount or 0
    session.commit()
    return rowcount + exhausted
