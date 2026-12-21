"""기존 사진을 현재 임베딩 모델(SigLIP 2)로 다시 임베딩하는 백그라운드 작업.

- 평가 큐(basic)가 비어 있을 때만 평가 워커 스레드가 한 장씩 처리한다(loop.py).
- 대상: 이전 모델(CLIP) 임베딩만 있고 현재 모델 임베딩이 없는 active 사진.
  아직 평가 전인 사진은 평가 워커가 처음부터 새 모델로 처리하므로 제외.
- 이미지: 모델 입력이 384px라 원본이 필요 없다. 로컬 썸네일 캐시 → NAS 썸네일
  (FileStation Thumb) → 원본 다운로드 순으로 시도해 NAS 부하를 줄인다.
- 결과: 임베딩 추가(이전 모델 임베딩은 남김) + prompt/documentary 점수 + 태그 갱신.
  미학 점수·캡션은 모델이 그대로라 건드리지 않는다.
- 진행 상황은 DB(임베딩 유무)가 곧 상태라 서버를 재시작해도 이어서 진행한다.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from ..ai.embedding_models import ACTIVE, LEGACY
from ..config import settings
from ..nas.dsm import DSMError, ThumbnailUnavailable
from ..nas.session import get_shared_client
from ..settings_store import get, get_documentary_prompt, get_eval_prompt, set_value
from ..storage.models import Embedding, Evaluation, Photo, PhotoPath
from .worker import (
    DOCUMENTARY_MODEL_ID,
    DOCUMENTARY_MODEL_VERSION,
    PROMPT_MODEL_ID,
    PROMPT_MODEL_VERSION,
    EvaluatorWorker,
    _gpu_lock,
    _upsert_embedding,
    _upsert_tags,
)

log = logging.getLogger(__name__)

REEMBED_ENABLED = "eval.reembed_enabled"
_BATCH = 200
_EMPTY_RECHECK_SEC = 300
_CACHE_THUMB_SIZES = (800, 400)
# NAS 썸네일이 연달아 이 횟수만큼 실패하면(썸네일 서비스 없음 등) 원본 다운로드만 쓴다.
_NAS_THUMB_GIVE_UP = 20


def is_enabled(session: Session) -> bool:
    return (get(session, REEMBED_ENABLED, default="1") or "1") == "1"


def set_enabled(session: Session, enabled: bool) -> None:
    set_value(session, REEMBED_ENABLED, "1" if enabled else "0")


def _has(model) -> object:
    return exists().where(
        Embedding.photo_id == Photo.id,
        Embedding.model_id == model.model_id,
        Embedding.model_version == model.model_version,
    )


class _Queue:
    """처리할 photo id를 배치로 가져와 스레드들에 한 장씩 나눠 준다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids: deque[int] = deque()
        self._inflight: set[int] = set()
        self._skip: set[int] = set()  # 이번 실행에서 실패한 사진 — 재시작 전까지 재시도 안 함
        self._empty_until = 0.0

    def claim(self, session: Session) -> int | None:
        with self._lock:
            if not self._ids:
                if time.monotonic() < self._empty_until:
                    return None
                rows = session.execute(
                    select(Photo.id)
                    .where(Photo.state == "active", _has(LEGACY), ~_has(ACTIVE))
                    .order_by(Photo.id.desc())
                    .limit(_BATCH + len(self._inflight) + len(self._skip))
                ).scalars().all()
                fresh = [p for p in rows if p not in self._inflight and p not in self._skip]
                if not fresh:
                    self._empty_until = time.monotonic() + _EMPTY_RECHECK_SEC
                    return None
                self._ids.extend(fresh[:_BATCH])
            pid = self._ids.popleft()
            self._inflight.add(pid)
            return pid

    def done(self, pid: int, *, failed: bool = False) -> None:
        with self._lock:
            self._inflight.discard(pid)
            if failed:
                self._skip.add(pid)

    def requeue(self, pid: int) -> None:
        with self._lock:
            self._inflight.discard(pid)
            self._ids.appendleft(pid)

    def failed_count(self) -> int:
        with self._lock:
            return len(self._skip)


_queue = _Queue()
_nas_thumb_failures = 0
_nas_thumb_lock = threading.Lock()


def process_one(worker: EvaluatorWorker, session: Session) -> bool:
    """한 장 재임베딩. 처리할 게 없거나 꺼져 있으면 False."""
    if not is_enabled(session):
        return False
    pid = _queue.claim(session)
    if pid is None:
        return False
    try:
        content = _read_small(worker, session, pid)
        with _gpu_lock:
            emb = worker.embed.embed_image(content)
        prompt_text = get_eval_prompt(session)
        doc_text = get_documentary_prompt(session)
        sim = _cos(emb.vector, worker._prompt_text_vector(prompt_text))
        doc_sim = _cos(emb.vector, worker._prompt_text_vector(doc_text))
        tags = worker.tagger.tag_from_embedding(emb.vector)
    except DSMError as exc:
        if exc.category == "auth":
            _queue.requeue(pid)
            raise
        log.warning("reembed skipped for photo %d: %s", pid, exc)
        _queue.done(pid, failed=True)
        return True
    except FileNotFoundError as exc:
        log.warning("reembed skipped for photo %d: %s", pid, exc)
        _queue.done(pid, failed=True)
        return True
    except Exception:  # noqa: BLE001
        log.exception("reembed failed for photo %d", pid)
        _queue.done(pid, failed=True)
        return True

    try:
        _upsert_embedding(session, pid, emb)
        session.add(
            Evaluation(
                photo_id=pid,
                model_id=PROMPT_MODEL_ID,
                model_version=PROMPT_MODEL_VERSION,
                ai_score=ACTIVE.prompt_score(sim),
                raw_score=sim,
                raw_response=json.dumps({"prompt": prompt_text}, ensure_ascii=False),
            )
        )
        session.add(
            Evaluation(
                photo_id=pid,
                model_id=DOCUMENTARY_MODEL_ID,
                model_version=DOCUMENTARY_MODEL_VERSION,
                ai_score=ACTIVE.doc_score(doc_sim),
                raw_score=doc_sim,
                raw_response=json.dumps({"prompt": doc_text}, ensure_ascii=False),
            )
        )
        _upsert_tags(session, pid, tags.tags)
        session.commit()
    except Exception:  # noqa: BLE001
        session.rollback()
        log.exception("reembed save failed for photo %d", pid)
        _queue.done(pid, failed=True)
        return True
    _queue.done(pid)
    return True


def _cos(a: bytes, b: bytes) -> float:
    from ..ai.embed import cosine_similarity

    return cosine_similarity(a, b)


def _read_small(worker: EvaluatorWorker, session: Session, photo_id: int) -> bytes:
    """모델 입력(384px)에 충분한 가장 가벼운 이미지."""
    global _nas_thumb_failures
    for size in _CACHE_THUMB_SIZES:
        cached = settings.thumb_dir / f"{photo_id}_{size}.jpg"
        if cached.exists():
            return cached.read_bytes()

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
            if pp.nas_id.startswith("dsm:") and _nas_thumb_failures < _NAS_THUMB_GIVE_UP:
                try:
                    data = get_shared_client().thumbnail(pp.path, "large")
                    with _nas_thumb_lock:
                        _nas_thumb_failures = 0
                    return data
                except ThumbnailUnavailable:
                    pass  # 이 사진만 썸네일이 없다 — 원본으로. NAS 썸네일 자체는 정상이니 실패로 세지 않는다.
                except DSMError as exc:
                    if exc.category == "auth":
                        raise
                    with _nas_thumb_lock:
                        _nas_thumb_failures += 1
                        if _nas_thumb_failures == _NAS_THUMB_GIVE_UP:
                            log.warning(
                                "NAS thumbnails keep failing (%s) — reembed falls back to originals",
                                exc,
                            )
            return worker._read_bytes(session, pp)
        except FileNotFoundError as exc:
            missing = exc
    assert missing is not None
    raise missing


def status(session: Session) -> dict:
    def count(model) -> int:
        return session.execute(
            select(func.count()).select_from(Photo).where(Photo.state == "active", _has(model))
        ).scalar_one()

    done = count(ACTIVE)
    remaining = session.execute(
        select(func.count())
        .select_from(Photo)
        .where(Photo.state == "active", _has(LEGACY), ~_has(ACTIVE))
    ).scalar_one()
    return {
        "enabled": is_enabled(session),
        "model": f"{ACTIVE.model_id}/{ACTIVE.model_version}",
        "done": done,
        "remaining": remaining,
        "failed_this_run": _queue.failed_count(),
    }
