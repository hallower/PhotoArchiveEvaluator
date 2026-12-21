"""임베딩 모델 레지스트리.

새 사진은 ACTIVE(SigLIP 2)로 임베딩한다. 기존 사진에는 LEGACY(CLIP ViT-L/14) 임베딩만
있을 수 있으며, 백그라운드 재임베딩(evaluator/reembed.py)이 끝날 때까지 검색·점수 재계산은
사진마다 가진 임베딩 쪽 모델을 쓴다.

모델마다 cosine 분포가 달라 prompt 점수(0–100) 변환식과 태그 임계값이 다르다.
SigLIP 2 값은 라이브러리 2,000장으로 측정해 기존 CLIP 점수의 평균·표준편차에 맞췄다.
"""

from __future__ import annotations

import functools
import threading
from dataclasses import dataclass

from .embed import EmbeddingModel


@dataclass(frozen=True)
class EmbedSpec:
    model_id: str
    model_version: str
    # prompt 점수: clamp((sim - offset) * scale, 0, 100) — 슬롯별
    prompt_offset: float
    prompt_scale: float
    doc_offset: float
    doc_scale: float
    # zero-shot 태그
    tag_template: str
    tag_threshold: float

    @property
    def key(self) -> tuple[str, str]:
        return (self.model_id, self.model_version)

    def prompt_score(self, sim: float) -> float:
        return _clamp((sim - self.prompt_offset) * self.prompt_scale)

    def doc_score(self, sim: float) -> float:
        return _clamp((sim - self.doc_offset) * self.doc_scale)


def _clamp(v: float) -> float:
    return max(0.0, min(100.0, v))


SIGLIP2 = EmbedSpec(
    model_id="siglip2",
    model_version="so400m-p14-384",
    prompt_offset=0.0142,
    prompt_scale=799.0,
    doc_offset=0.0153,
    doc_scale=623.0,
    tag_template="a photo of {}.",
    tag_threshold=0.09,
)

CLIP_L14 = EmbedSpec(
    model_id="clip",
    model_version="vit-l-14",
    prompt_offset=0.16,
    prompt_scale=1000.0,
    doc_offset=0.16,
    doc_scale=1000.0,
    tag_template="{}",
    tag_threshold=0.20,
)

ACTIVE = SIGLIP2
LEGACY = CLIP_L14
ALL_SPECS = (ACTIVE, LEGACY)


def spec_for(model_id: str, model_version: str) -> EmbedSpec | None:
    for s in ALL_SPECS:
        if s.model_id == model_id and s.model_version == model_version:
            return s
    return None


_load_lock = threading.Lock()


def load_model(model_id: str) -> EmbeddingModel:
    """프로세스당 1회 로드 (워커·API 스레드가 동시에 불러도 한 번만).

    ACTIVE는 GPU. LEGACY CLIP은 재임베딩이 끝나기 전 검색어 임베딩에만 쓰므로 CPU에 올려
    VRAM(6GB)을 SigLIP 2·미학·캡션 모델에 남긴다.
    """
    with _load_lock:
        return _load(model_id)


@functools.cache
def _load(model_id: str) -> EmbeddingModel:
    if model_id == SIGLIP2.model_id:
        from .local.siglip2 import SigLIP2Local

        return SigLIP2Local()
    if model_id == CLIP_L14.model_id:
        from .local.clip import CLIPLocal

        return CLIPLocal(device="cpu")
    raise ValueError(f"unknown embedding model: {model_id}")
