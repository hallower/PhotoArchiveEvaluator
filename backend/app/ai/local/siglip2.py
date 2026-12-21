"""SigLIP 2 (so400m, patch14, 384px) 임베딩 어댑터.

CLIP ViT-L/14보다 분류·검색 정확도가 높고 다국어 텍스트(한국어 검색어 포함)를 이해한다.
RTX 4050 6GB에서 fp16 약 2.1GB VRAM, 장당 ~65ms.

주의: SigLIP 계열 텍스트 인코더는 학습 때처럼 소문자 + max_length=64 패딩으로 넣어야
점수가 제대로 나온다.
"""

from __future__ import annotations

import io

import numpy as np
import torch
from PIL import Image, ImageOps

from ..embed import EmbeddingResult

MODEL_NAME = "google/siglip2-so400m-patch14-384"
MODEL_ID = "siglip2"
MODEL_VERSION = "so400m-p14-384"
DIM = 1152
_TEXT_MAX_LEN = 64


def _features(out) -> torch.Tensor:
    # transformers 5.x: get_*_features가 BaseModelOutputWithPooling을 반환 (pooler_output = 투영 임베딩)
    t = getattr(out, "pooler_output", out)
    return t / t.norm(dim=-1, keepdim=True)


class SigLIP2Local:
    model_id: str = MODEL_ID
    model_version: str = MODEL_VERSION
    dim: int = DIM

    def __init__(self, device: str | None = None, dtype: torch.dtype | None = None) -> None:
        from transformers import AutoModel, AutoProcessor

        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.dtype = dtype or (torch.float16 if self.device == "cuda" else torch.float32)
        self._model = (
            AutoModel.from_pretrained(MODEL_NAME, dtype=self.dtype).to(self.device).eval()
        )
        self._processor = AutoProcessor.from_pretrained(MODEL_NAME)

    def embed_image(self, image: bytes) -> EmbeddingResult:
        with Image.open(io.BytesIO(image)) as img:
            img = ImageOps.exif_transpose(img).convert("RGB")
            inputs = self._processor(images=img, return_tensors="pt")
        pixel_values = inputs["pixel_values"].to(self.device, self.dtype)
        with torch.inference_mode():
            features = _features(self._model.get_image_features(pixel_values=pixel_values))
        return self._to_result(features[0])

    def embed_text(self, text: str) -> EmbeddingResult:
        return self._to_result(self._text_features([text])[0])

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """여러 문장을 한 번에 — (N, DIM) float32 정규화 행렬."""
        return self._text_features(texts).float().cpu().numpy().astype(np.float32)

    def _text_features(self, texts: list[str]) -> torch.Tensor:
        inputs = self._processor(
            text=[t.lower() for t in texts],
            padding="max_length",
            max_length=_TEXT_MAX_LEN,
            truncation=True,
            return_tensors="pt",
        ).to(self.device)
        with torch.inference_mode():
            return _features(self._model.get_text_features(**inputs))

    def _to_result(self, features: torch.Tensor) -> EmbeddingResult:
        vec = features.float().cpu().numpy().astype(np.float32).reshape(-1)
        return EmbeddingResult(
            vector=vec.tobytes(),
            dim=int(vec.shape[0]),
            model_id=self.model_id,
            model_version=self.model_version,
        )
