"""OpenAI GPT-4o vision 어댑터.

지원 모델
- gpt-4o      (높은 품질)
- gpt-4o-mini (저렴)
"""

from __future__ import annotations

import base64
import logging

from ..base import AdvancedReviewModel, ReviewResult
from .registry import MAX_OUTPUT_TOKENS, get_price

log = logging.getLogger(__name__)


class OpenAIVisionReview(AdvancedReviewModel):
    def __init__(self, api_key: str, model: str = "gpt-4o-mini") -> None:
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key)
        self._model = model
        self.model_id = f"openai:{model}"

    def review(self, image: bytes, prompt: str) -> ReviewResult:
        b64 = base64.b64encode(image).decode("ascii")
        resp = self._client.chat.completions.create(
            model=self._model,
            max_tokens=MAX_OUTPUT_TOKENS,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{b64}",
                                "detail": "high",
                            },
                        },
                    ],
                }
            ],
        )
        text = resp.choices[0].message.content or ""
        usage = resp.usage
        in_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
        in_p, out_p = get_price(self._model)
        cost = (in_tokens * in_p + out_tokens * out_p) / 1_000_000
        return ReviewResult(
            model_id=self.model_id,
            response=text.strip(),
            cost_usd=cost,
            tokens_in=in_tokens,
            tokens_out=out_tokens,
            truncated=resp.choices[0].finish_reason == "length",
        )
