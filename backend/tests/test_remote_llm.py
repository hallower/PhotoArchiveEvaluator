"""외부 LLM: 점수 추출, 잘림·빈 응답, 비용 기록, 원본 읽기 오류. 네트워크 호출은 하지 않는다."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace as NS

import pytest
from PIL import Image
from sqlalchemy import select

from app.ai.base import ReviewResult
from app.ai.remote import text as text_mod
from app.ai.remote.claude import ClaudeVisionReview
from app.ai.remote.gemini_vision import GeminiVisionReview
from app.ai.remote.openai_vision import OpenAIVisionReview
from app.api import advanced, contests
from app.settings_store import set_external_allow_send
from app.storage.models import AdvancedReview, ApiCost


@pytest.mark.parametrize("text,score", [
    ("SCORE: 72/100", 72),
    ("**SCORE:** 72", 72),
    ("**SCORE: 72/100**", 72),
    ("Score: **81.5** / 100", 81.5),
    ("a score 5 of merit\nSCORE: 64/100", 64),
    ("SCORE: 40/100 at first\nSCORE: 55/100", 55),
    ("SCORE: 720", None),
    ("no verdict", None),
])
def test_extract_score(text, score):
    assert advanced._extract_score(text) == score


def jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (40, 30), "gray").save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture
def remote(factory, client, monkeypatch):
    """전송 허용 + 키 등록 + 원본 읽기가 준비된 상태. result를 바꿔 모델 응답을 정한다."""
    with factory() as s:
        set_external_allow_send(s, True)
    state = NS(client=client, result=None, read=lambda session, pp: jpeg())
    monkeypatch.setattr(advanced.api_keys, "get", lambda provider: "k")
    monkeypatch.setattr(advanced, "_read_image", lambda session, pp: state.read(session, pp))
    monkeypatch.setattr(
        advanced, "make_adapter", lambda model, key: NS(review=lambda image, prompt: state.result)
    )
    return state


def costs(factory):
    with factory() as s:
        return [(c.model_id, c.cost_usd) for c in s.execute(select(ApiCost)).scalars()]


def test_truncated_review_is_saved_and_marked(factory, remote, add_photo):
    remote.result = ReviewResult("m", "text", 0.5, 1, 2, truncated=True)
    r = remote.client.post(f"/api/photos/{add_photo('/photo/a.jpg')}/advanced-review", json={})
    assert r.status_code == 200
    assert "잘렸습니다" in r.json()["response"]
    assert costs(factory) == [("m", 0.5)]


def test_empty_review_records_cost_only(factory, remote, add_photo):
    remote.result = ReviewResult("m", " ", 0.5, 1, 2)
    pid = add_photo("/photo/a.jpg")
    assert remote.client.post(f"/api/photos/{pid}/advanced-review", json={}).status_code == 502
    r = remote.client.post(f"/api/photos/{pid}/documentary-panel", json={"photographers": ["salgado"]})
    assert r.status_code == 200 and r.json()["results"][0]["error"]
    assert costs(factory) == [("m", 0.5), ("m#panel:salgado", 0.5)]
    with factory() as s:
        assert s.query(AdvancedReview).count() == 0


@pytest.mark.parametrize("read,status", [
    (lambda s, pp: (_ for _ in ()).throw(OSError("nas down")), 502),
    (lambda s, pp: (_ for _ in ()).throw(FileNotFoundError()), 410),
    (lambda s, pp: b"not an image", 422),
])
def test_unreadable_source_is_not_a_500(remote, add_photo, read, status):
    remote.read = read
    r = remote.client.post(f"/api/photos/{add_photo('/photo/a.jpg')}/advanced-review", json={})
    assert r.status_code == status


def test_text_calls_record_cost(factory, remote, monkeypatch):
    reply = text_mod.TextResult("city lights at night\nold man reading", 1_000_000, 0)
    monkeypatch.setattr(contests, "call_text_llm", lambda *a, **k: reply)
    monkeypatch.setattr(advanced, "call_text_llm", lambda *a, **k: reply)
    r = remote.client.post("/api/contests/analyze", json={"info_text": "street photo contest"})
    assert len(r.json()["themes"]) == 2
    assert remote.client.post("/api/advanced/translate", json={"text": "hi"}).status_code == 200
    assert costs(factory) == [
        ("anthropic:claude-sonnet-4-6", 3.0), ("anthropic:claude-haiku-4-5", 1.0),
    ]


def adapter(cls, reply):
    """SDK 클라이언트 자리에 정해진 응답을 돌려주는 객체를 넣는다."""
    a = object.__new__(cls)
    call = lambda **kw: reply  # noqa: E731
    a._client = NS(
        messages=NS(create=call), chat=NS(completions=NS(create=call)), models=NS(generate_content=call)
    )
    a._model, a.model_id = "claude-sonnet-4-6", "x"
    return a


def test_adapters_report_truncation_and_thinking_tokens():
    pytest.importorskip("google.genai")
    c = adapter(ClaudeVisionReview, NS(
        content=[NS(type="text", text="t")], usage=NS(input_tokens=1, output_tokens=1),
        stop_reason="max_tokens"))
    o = adapter(OpenAIVisionReview, NS(
        choices=[NS(message=NS(content="t"), finish_reason="length")],
        usage=NS(prompt_tokens=1, completion_tokens=1)))
    from google.genai.types import FinishReason

    g = adapter(GeminiVisionReview, NS(
        text=None, candidates=[NS(finish_reason=FinishReason.MAX_TOKENS)],
        usage_metadata=NS(prompt_token_count=1, candidates_token_count=2, thoughts_token_count=5)))
    assert c.review(b"", "p").truncated and o.review(b"", "p").truncated
    r = g.review(b"", "p")
    assert r.truncated and r.tokens_out == 7 and r.response == ""
