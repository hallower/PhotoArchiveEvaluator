"""저장된 이미지 임베딩으로 텍스트 검색 (검색창, 공모전 테마 매칭).

- 임베딩 행렬을 프로세스 메모리에 캐시한다(float16). 매 요청마다 수십만 행을 SQLite에서
  읽지 않도록, 새로 추가된 행(id 증가분)만 이어 붙이고 주기적으로 전체를 다시 읽는다.
- 재임베딩 과도기: 현재 모델(SigLIP 2) 임베딩이 있는 사진은 그 점수로, 없는 사진은 이전
  모델(CLIP) 점수로 순위를 매긴다. 두 모델은 cosine 분포가 달라 모델별로 표준화(z-score)한
  뒤 합친다. 재임베딩이 끝나면 이전 모델 쪽은 비어 단일 모델 검색이 된다.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..storage.models import Embedding
from .embedding_models import ACTIVE, LEGACY, EmbedSpec, load_model

_FULL_RELOAD_SEC = 600


@dataclass
class _Matrix:
    ids: np.ndarray  # (N,) int64 photo_id
    mat: np.ndarray  # (N, D) float16
    max_row_id: int
    loaded_at: float


_cache: dict[tuple[str, str], _Matrix] = {}
_lock = threading.Lock()


def _load(session: Session, spec: EmbedSpec, after_row_id: int = 0):
    rows = session.execute(
        select(Embedding.id, Embedding.photo_id, Embedding.vector)
        .where(
            Embedding.model_id == spec.model_id,
            Embedding.model_version == spec.model_version,
            Embedding.id > after_row_id,
        )
        .order_by(Embedding.id)
    ).all()
    if not rows:
        return None
    ids = np.fromiter((r[1] for r in rows), dtype=np.int64, count=len(rows))
    mat = np.stack([np.frombuffer(r[2], dtype=np.float32) for r in rows]).astype(np.float16)
    return ids, mat, int(rows[-1][0])


def _matrix(session: Session, spec: EmbedSpec) -> _Matrix | None:
    with _lock:
        cur = _cache.get(spec.key)
        now = time.monotonic()
        if cur is None or now - cur.loaded_at > _FULL_RELOAD_SEC:
            got = _load(session, spec)
            if got is None:
                _cache.pop(spec.key, None)
                return None
            cur = _Matrix(ids=got[0], mat=got[1], max_row_id=got[2], loaded_at=now)
            _cache[spec.key] = cur
            return cur
        got = _load(session, spec, after_row_id=cur.max_row_id)
        if got is not None:
            cur.ids = np.concatenate([cur.ids, got[0]])
            cur.mat = np.concatenate([cur.mat, got[1]])
            cur.max_row_id = got[2]
        return cur


def _text_vec(spec: EmbedSpec, text: str) -> np.ndarray:
    return np.frombuffer(load_model(spec.model_id).embed_text(text).vector, dtype=np.float32)


def _dot(mat: np.ndarray, vec: np.ndarray, chunk: int = 16384) -> np.ndarray:
    """float16 행렬 @ 벡터 — 청크 단위로 float32 변환(전체 사본을 만들지 않음)."""
    out = np.empty(mat.shape[0], dtype=np.float32)
    for i in range(0, mat.shape[0], chunk):
        out[i : i + chunk] = mat[i : i + chunk].astype(np.float32) @ vec
    return out


def _zscore(x: np.ndarray) -> np.ndarray:
    std = float(x.std())
    return (x - float(x.mean())) / (std if std > 1e-9 else 1.0)


def search(session: Session, text: str, limit: int) -> list[tuple[int, float]]:
    """텍스트와 가장 가까운 사진 (photo_id, cosine) — cosine은 그 사진이 쓴 모델 기준."""
    active = _matrix(session, ACTIVE)
    legacy = _matrix(session, LEGACY)

    parts: list[tuple[np.ndarray, np.ndarray]] = []  # (ids, sims)
    if active is not None:
        parts.append((active.ids, _dot(active.mat, _text_vec(ACTIVE, text))))
    if legacy is not None:
        keep = (
            ~np.isin(legacy.ids, active.ids) if active is not None
            else np.ones(len(legacy.ids), dtype=bool)
        )
        if keep.any():
            ids = legacy.ids[keep]
            sims = _dot(legacy.mat, _text_vec(LEGACY, text))[keep]
            parts.append((ids, sims))
    if not parts:
        return []

    if len(parts) == 1:
        ids, sims = parts[0]
        order = np.argsort(-sims)[:limit]
        return [(int(ids[i]), float(sims[i])) for i in order]

    ids = np.concatenate([p[0] for p in parts])
    sims = np.concatenate([p[1] for p in parts])
    rank_key = np.concatenate([_zscore(p[1]) for p in parts])
    order = np.argsort(-rank_key)[:limit]
    return [(int(ids[i]), float(sims[i])) for i in order]
