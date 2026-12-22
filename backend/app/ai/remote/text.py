"""텍스트-only 외부 LLM 호출 — 공모전 분석, 번역 등 vision 없는 작업에 사용.

provider별 SDK를 지연 import해서 미설치 환경에서도 모듈 로딩이 깨지지 않게 한다.
"""

from __future__ import annotations

from dataclasses import dataclass

from .registry import MAX_OUTPUT_TOKENS


@dataclass(frozen=True)
class TextResult:
    text: str
    tokens_in: int | None
    tokens_out: int | None
    truncated: bool = False
    """출력 한도에 걸려 응답이 중간에 끝났는지."""


def gemini_output_tokens(usage) -> int:
    """Gemini 출력 토큰. 사고(thinking) 토큰은 따로 세지만 출력 가격으로 청구된다."""
    return int(getattr(usage, "candidates_token_count", 0) or 0) + int(
        getattr(usage, "thoughts_token_count", 0) or 0
    )


def gemini_truncated(response) -> bool:
    reason = response.candidates[0].finish_reason if response.candidates else None
    return getattr(reason, "name", str(reason)) == "MAX_TOKENS"


def call_text_llm(
    provider: str,
    model: str,
    api_key: str,
    prompt: str,
    *,
    max_tokens: int = MAX_OUTPUT_TOKENS,
) -> TextResult:
    """텍스트 only 호출."""
    if provider == "anthropic":
        from anthropic import Anthropic

        client = Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in msg.content if getattr(b, "type", None) == "text")
        return TextResult(
            text,
            getattr(msg.usage, "input_tokens", None),
            getattr(msg.usage, "output_tokens", None),
            truncated=msg.stop_reason == "max_tokens",
        )

    if provider == "openai":
        from openai import OpenAI

        client = OpenAI(api_key=api_key)
        resp = client.chat.completions.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        text = resp.choices[0].message.content or ""
        usage = resp.usage
        return TextResult(
            text,
            getattr(usage, "prompt_tokens", None),
            getattr(usage, "completion_tokens", None),
            truncated=resp.choices[0].finish_reason == "length",
        )

    if provider == "google":
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model,
            contents=[prompt],
            config=types.GenerateContentConfig(max_output_tokens=max_tokens),
        )
        usage = response.usage_metadata
        return TextResult(
            response.text or "",
            getattr(usage, "prompt_token_count", None),
            gemini_output_tokens(usage),
            truncated=gemini_truncated(response),
        )

    raise ValueError(f"unsupported provider: {provider}")
