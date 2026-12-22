"""고급 평가 (외부 비전 API) API.

POST /api/photos/{id}/advanced-review            — Claude vision 호출 + 결과 저장
GET  /api/photos/{id}/advanced-reviews           — 이력 조회 (최신순)
DELETE /api/advanced-reviews/{review_id}         — 단건 삭제
GET  /api/advanced/cost-preview?model=...        — 비용 추정 (이미지 픽셀 기준)

흐름
- consent (external.allow_send) 확인 → 미승인이면 409
- 사진 콘텐츠 로드 (로컬/DSM)
- strip_exif=true면 메타데이터 제거 → 외부 전송
- 모델 호출 → advanced_reviews 저장 + api_costs 기록
"""

from __future__ import annotations

import logging
import re
from io import BytesIO
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai.exif_strip import strip_exif_jpeg
from ..ai.remote import keys as api_keys
from ..ai.base import ReviewResult
from ..ai.remote.registry import MODELS, TEXT_DEFAULTS, get_price, get_provider, make_adapter
from ..ai.remote.text import TextResult, call_text_llm
from ..auth.dependencies import require_auth
from ..nas.dsm import redact_sid
from ..nas.session import open_dsm_client
from ..settings_store import (
    DEFAULT_ADVANCED_PROMPT,
    get_external_allow_send,
    get_external_default_model,
    get_external_strip_exif,
)
from ..storage.db import get_session
from ..storage.models import AdvancedReview, ApiCost, Photo, PhotoPath

log = logging.getLogger(__name__)

router = APIRouter(
    tags=["advanced"],
    dependencies=[Depends(require_auth)],
)


class _ReviewIn(BaseModel):
    prompt: str | None = None  # None이면 default
    model: str | None = None  # None이면 settings의 default


class _CostPreviewIn(BaseModel):
    photo_id: int
    model: str | None = None


# 외부 API로 보낼 때 긴 변 최대 픽셀. Claude는 이보다 크면 서버에서 줄이고(토큰·비용만 늘어남)
# 이미지당 용량 제한도 있다. 원본(대부분 5MB 초과)을 그대로 보내면 실패하거나 낭비다.
API_MAX_EDGE = 1568


def _read_image(session: Session, pp: PhotoPath) -> bytes:
    if pp.nas_id == "local":
        path = Path(pp.path)
        if not path.exists():
            raise FileNotFoundError(str(path))
        return path.read_bytes()
    if pp.nas_id.startswith("dsm:"):
        with open_dsm_client(session) as client:
            return client.download(pp.path)
    raise FileNotFoundError(f"unsupported nas_id: {pp.nas_id}")


def _load_source(session: Session, photo_id: int) -> bytes:
    """사진 원본. 경로가 여러 개면 최근에 본 경로부터, 없는 경로는 건너뛴다.

    404(사진·경로 없음) / 410(모든 경로의 원본이 사라짐) / 502(NAS 오류)를 HTTPException으로 낸다.
    """
    if session.get(Photo, photo_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo not found")
    paths = session.execute(
        select(PhotoPath)
        .where(PhotoPath.photo_id == photo_id)
        .order_by(PhotoPath.last_seen_at.desc(), PhotoPath.id.desc())
    ).scalars().all()
    if not paths:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo path not found")
    failure: Exception | None = None
    for pp in paths:
        try:
            return _read_image(session, pp)
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001 — NAS 로그인·연결 오류 등. 다른 경로를 마저 본다
            log.warning("source read failed (photo %d): %s", photo_id, redact_sid(str(exc)))
            failure = exc
    if failure is not None:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"원본을 읽지 못했습니다: {redact_sid(str(failure))}"
        )
    raise HTTPException(status.HTTP_410_GONE, "source missing")


def _api_size(width: int, height: int) -> tuple[int, int]:
    """API로 보낼 때의 크기 (긴 변 API_MAX_EDGE 이하로 축소, 비율 유지)."""
    long_edge = max(width, height)
    if long_edge <= API_MAX_EDGE:
        return width, height
    ratio = API_MAX_EDGE / long_edge
    return max(1, round(width * ratio)), max(1, round(height * ratio))


def _prepare_for_api(content: bytes, strip_exif: bool) -> bytes:
    """외부 API 전송용 JPEG: 방향 보정, 긴 변 API_MAX_EDGE로 축소, 필요하면 메타데이터 제거.

    열 수 없는 이미지는 422.
    """
    try:
        return _encode_for_api(content, strip_exif)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"이미지를 열 수 없습니다: {exc}"
        ) from exc


def _encode_for_api(content: bytes, strip_exif: bool) -> bytes:
    if strip_exif:
        content = strip_exif_jpeg(content)
    with Image.open(BytesIO(content)) as img:
        img = ImageOps.exif_transpose(img)
        exif = None if strip_exif else img.getexif()
        img = img.convert("RGB")
        if max(img.size) > API_MAX_EDGE:
            img.thumbnail((API_MAX_EDGE, API_MAX_EDGE), Image.LANCZOS)
        out = BytesIO()
        kwargs = {"quality": 90}
        if exif:
            kwargs["exif"] = exif.tobytes()
        img.save(out, format="JPEG", **kwargs)
        return out.getvalue()


_TRUNCATED_NOTE = "\n\n[응답이 길이 제한에 걸려 여기서 잘렸습니다]"


def _save_review(
    session: Session,
    photo_id: int,
    r: ReviewResult,
    prompt: str,
    *,
    model_id: str | None = None,
    user_note: str | None = None,
) -> AdvancedReview:
    """비용과 리뷰를 저장한다. 본문이 비었으면 비용만 남기고 ValueError."""
    model_id = model_id or r.model_id
    if r.cost_usd is not None:
        session.add(
            ApiCost(
                model_id=model_id,
                photo_id=photo_id,
                cost_usd=r.cost_usd,
                tokens_in=r.tokens_in,
                tokens_out=r.tokens_out,
            )
        )
        session.commit()
    if not r.response.strip():
        raise ValueError("모델이 빈 응답을 보냈습니다 (비용은 기록됨)")
    review = AdvancedReview(
        photo_id=photo_id,
        model_id=model_id,
        prompt=prompt,
        response=r.response + (_TRUNCATED_NOTE if r.truncated else ""),
        cost_usd=r.cost_usd,
        tokens_in=r.tokens_in,
        tokens_out=r.tokens_out,
        user_note=user_note,
    )
    session.add(review)
    session.commit()
    session.refresh(review)
    return review


def record_text_cost(session: Session, model_id: str, model: str, r: TextResult) -> float:
    """텍스트 호출(번역, 공모전 주제 추출)의 비용을 기록하고 금액(USD)을 돌려준다."""
    in_p, out_p = get_price(model)
    cost = ((r.tokens_in or 0) * in_p + (r.tokens_out or 0) * out_p) / 1_000_000
    if cost > 0:
        session.add(
            ApiCost(
                model_id=model_id,
                photo_id=None,
                cost_usd=cost,
                tokens_in=r.tokens_in,
                tokens_out=r.tokens_out,
            )
        )
        session.commit()
    return cost


@router.post("/api/photos/{photo_id}/advanced-review")
def advanced_review(
    photo_id: int,
    body: _ReviewIn,
    session: Session = Depends(get_session),
) -> dict:
    if not get_external_allow_send(session):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "external API send is disabled — enable in Settings → 외부 전송 동의",
        )

    model = body.model or get_external_default_model(session)
    if model not in MODELS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unsupported model: {model}")

    provider = get_provider(model) or "anthropic"
    api_key = api_keys.get(provider)
    if not api_key:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{provider} API key not set — Settings → 외부 API 키",
        )

    content = _prepare_for_api(_load_source(session, photo_id), get_external_strip_exif(session))

    prompt = (body.prompt or DEFAULT_ADVANCED_PROMPT).strip() or DEFAULT_ADVANCED_PROMPT

    try:
        client = make_adapter(model, api_key)
        rev = _save_review(session, photo_id, client.review(content, prompt), prompt)
    except Exception as exc:  # noqa: BLE001
        log.exception("advanced review failed (%s)", model)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"API call failed: {exc}") from exc

    return {
        "id": rev.id,
        "model_id": rev.model_id,
        "response": rev.response,
        "cost_usd": rev.cost_usd,
        "tokens_in": rev.tokens_in,
        "tokens_out": rev.tokens_out,
        "created_at": rev.created_at.isoformat(),
    }


@router.get("/api/photos/{photo_id}/advanced-reviews")
def list_reviews(photo_id: int, session: Session = Depends(get_session)) -> list[dict]:
    rows = (
        session.execute(
            select(AdvancedReview)
            .where(AdvancedReview.photo_id == photo_id)
            .order_by(AdvancedReview.created_at.desc())
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": r.id,
            "model_id": r.model_id,
            "prompt": r.prompt,
            "response": r.response,
            "cost_usd": r.cost_usd,
            "tokens_in": r.tokens_in,
            "tokens_out": r.tokens_out,
            "user_note": r.user_note,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


@router.delete("/api/advanced-reviews/{review_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_review(review_id: int, session: Session = Depends(get_session)) -> None:
    n = session.execute(
        AdvancedReview.__table__.delete().where(AdvancedReview.id == review_id)
    ).rowcount
    session.commit()
    if not n:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "review not found")


@router.get("/api/advanced/cost-preview")
def cost_preview(
    photo_id: int,
    model: str | None = Query(None),
    session: Session = Depends(get_session),
) -> dict:
    """이미지 픽셀 기준 추정. 실제 호출 없음."""
    photo = session.get(Photo, photo_id)
    if photo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "photo not found")

    chosen_model = model or get_external_default_model(session)
    if chosen_model not in MODELS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unsupported model: {chosen_model}")

    # 실제로 보내는 크기(축소 후) 기준
    width, height = _api_size(photo.width or 1024, photo.height or 768)
    cost = _estimate_cost_no_call(chosen_model, width, height)
    return {
        "model": chosen_model,
        "cost_usd_estimate": round(cost, 5),
        "image_width": width,
        "image_height": height,
    }


def _estimate_cost_no_call(model: str, width: int, height: int, typical_out: int = 1024) -> float:
    """가격표와 이미지 크기만으로 추정. 출력은 보통 나오는 길이로 가정한다 (상한이 아님)."""
    in_p, out_p = get_price(model)
    if model.startswith("claude"):
        image_tokens = max(1, (width * height) // 750)
    elif model.startswith("gpt"):
        image_tokens = max(85, (width * height) // 1500)
    elif model.startswith("gemini"):
        tiles_w = max(1, width // 768) + 1
        tiles_h = max(1, height // 768) + 1
        image_tokens = tiles_w * tiles_h * 258
    else:
        image_tokens = max(1, (width * height) // 750)
    in_tokens = image_tokens + 100
    return (in_tokens * in_p + typical_out * out_p) / 1_000_000


# ─── 다큐멘터리 패널 평가 ────────────────────────────────────────────────
#
# 유명 다큐멘터리 사진작가들의 비평 관점에서 같은 사진을 N번 평가한다.
# 각 페르소나는 그 작가의 잘 알려진 미학적 가치/관점을 따라 점수와 비평을 낸다.
# (작가 본인을 흉내내는 것이 아니라 그 스타일/철학의 비평가 페르소나로 동작)

DOCUMENTARY_PERSONAS: dict[str, dict[str, str]] = {
    "cartier-bresson": {
        "name": "Henri Cartier-Bresson 스타일",
        "description": "결정적 순간(decisive moment), 기하학적 구도, 거리 사진의 즉흥성",
        "prompt_focus": (
            "the 'decisive moment' aesthetic — the precise instant when "
            "form and content align in a single frame. Geometry, timing, "
            "and the photographer's invisibility on the street."
        ),
    },
    "salgado": {
        "name": "Sebastião Salgado 스타일",
        "description": "인도주의·환경, 흑백 톤, 노동·존엄·재해의 서사적 규모",
        "prompt_focus": (
            "humanitarian and environmental gravity — dignity in labor, "
            "monumental tonal range in black-and-white, the sublime "
            "scale of human or natural drama, ethical witness."
        ),
    },
    "eugene-smith": {
        "name": "W. Eugene Smith 스타일",
        "description": "휴머니즘 포토 에세이, 도덕적 차원, 감정의 깊이",
        "prompt_focus": (
            "humanist photo essay tradition — moral dimension, "
            "compassionate intimacy, dramatic chiaroscuro, the photograph "
            "as an argument about human condition."
        ),
    },
    "mary-ellen-mark": {
        "name": "Mary Ellen Mark 스타일",
        "description": "주변부의 사람들, 친밀한 초상, 사회적 다큐멘터리",
        "prompt_focus": (
            "intimate documentary portraiture of marginalized lives — "
            "trust and proximity with the subject, unflinching honesty, "
            "the photograph as a long-term relationship rather than a snap."
        ),
    },
}


def _build_panel_prompt(persona_id: str, persona: dict[str, str]) -> str:
    return (
        f"You are reviewing a photograph from the perspective of a documentary "
        f"photography critic informed by {persona['name']}: "
        f"{persona['prompt_focus']}\n\n"
        "Evaluate this photograph as documentary work. Be specific and concrete "
        "(do not generalize). Address:\n"
        "1. Subject and storytelling — what real-world moment is captured?\n"
        "2. Decisive moment / authenticity — is it candid and true?\n"
        "3. Composition and visual language relative to documentary tradition\n"
        "4. Emotional truth and viewer's empathy\n"
        "5. Shortcomings as a documentary image\n\n"
        "Conclude with a single line in the EXACT format:\n"
        "  SCORE: NN/100\n"
        "where NN is your documentary-photography score (0–100). Be honest — "
        "if the image is a casual snapshot or pure aesthetic with no documentary "
        "value, give a low score. Reserve 80+ for images with genuine "
        "photojournalistic depth."
    )


class _PanelIn(BaseModel):
    photographers: list[str] | None = None  # None or empty → all personas
    model: str | None = None
    note: str | None = None


def _extract_score(text: str) -> float | None:
    """'SCORE: NN/100' 형식의 0–100 점수. **SCORE:** 72 같은 강조 표시도 읽는다. 없으면 None.

    결론은 마지막 줄에 오므로 여러 번 나오면 마지막 것을 쓴다.
    """
    num = r"(\d{1,3}(?:\.\d+)?)"
    found = re.findall(rf"SCORE[\s*_:：]*{num}[\s*_]*/\s*100", text, re.IGNORECASE) or re.findall(
        rf"SCORE[\s*_]*[:：][\s*_]*{num}", text, re.IGNORECASE
    )
    if not found:
        return None
    v = float(found[-1])
    return v if v <= 100 else None


@router.get("/api/advanced/panel-personas")
def list_personas() -> dict:
    """사용 가능한 다큐멘터리 비평 페르소나 목록."""
    return {
        "personas": [
            {"id": pid, "name": p["name"], "description": p["description"]}
            for pid, p in DOCUMENTARY_PERSONAS.items()
        ],
    }


@router.post("/api/photos/{photo_id}/documentary-panel")
def documentary_panel(
    photo_id: int,
    body: _PanelIn,
    session: Session = Depends(get_session),
) -> dict:
    """선택된 다큐 페르소나들로 동일 사진을 N번 평가. 각각이 AdvancedReview로 저장됨."""
    if not get_external_allow_send(session):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "external API send is disabled — enable in Settings",
        )

    model = body.model or get_external_default_model(session)
    if model not in MODELS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unsupported model: {model}")

    provider = get_provider(model) or "anthropic"
    api_key = api_keys.get(provider)
    if not api_key:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{provider} API key not set",
        )

    requested = body.photographers
    if not requested:
        requested = list(DOCUMENTARY_PERSONAS.keys())
    unknown = [p for p in requested if p not in DOCUMENTARY_PERSONAS]
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"unknown persona(s): {unknown}"
        )

    content = _prepare_for_api(_load_source(session, photo_id), get_external_strip_exif(session))

    results: list[dict] = []
    for persona_id in requested:
        persona = DOCUMENTARY_PERSONAS[persona_id]
        prompt = _build_panel_prompt(persona_id, persona)
        try:
            client = make_adapter(model, api_key)
            r = client.review(content, prompt)
            # 어느 페르소나의 평가인지 보이도록 model_id에 접미사를 붙인다.
            review = _save_review(
                session,
                photo_id,
                r,
                prompt,
                model_id=f"{r.model_id}#panel:{persona_id}",
                user_note=body.note,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("panel review failed (%s, %s)", persona_id, model)
            results.append(
                {"persona_id": persona_id, "persona_name": persona["name"], "error": str(exc)}
            )
            continue
        score = _extract_score(r.response)
        results.append(
            {
                "id": review.id,
                "persona_id": persona_id,
                "persona_name": persona["name"],
                "model_id": review.model_id,
                "score": score,
                "response": review.response,
                "cost_usd": review.cost_usd,
                "tokens_in": review.tokens_in,
                "tokens_out": review.tokens_out,
                "created_at": review.created_at.isoformat(),
            }
        )

    return {"results": results}


@router.get("/api/advanced/models")
def list_models() -> dict:
    return {
        "models": [
            {
                "id": m,
                "provider": info.provider,
                "input_price_per_million": info.input_price,
                "output_price_per_million": info.output_price,
            }
            for m, info in MODELS.items()
        ],
    }


class _TranslateIn(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    target_lang: str = Field(default="Korean", max_length=40)
    review_id: int | None = None  # 비용 추적용 (선택)


@router.post("/api/advanced/translate")
def translate_text(body: _TranslateIn, session: Session = Depends(get_session)) -> dict:
    """고급 평가 결과 등 텍스트를 지정 언어로 번역. 텍스트-only LLM 사용 (저렴한 모델 자동 선택).

    provider 선택 순서:
      1) 기본 모델의 provider에 키가 있으면 그 provider의 텍스트-기본 모델 사용
      2) 없으면 TEXT_DEFAULTS에 등록된 다른 provider 중 키가 있는 것 사용
      3) 어느 provider도 키가 없으면 409
    """
    from ..settings_store import get_external_allow_send, get_external_default_model

    if not get_external_allow_send(session):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "external API send is disabled — enable in Settings",
        )

    default_model = get_external_default_model(session)
    preferred_provider = get_provider(default_model)
    # 후보 provider 순서: 선호 provider 먼저, 그 다음 TEXT_DEFAULTS에 등록된 나머지
    candidates: list[str] = []
    if preferred_provider:
        candidates.append(preferred_provider)
    for p in TEXT_DEFAULTS:
        if p not in candidates:
            candidates.append(p)

    provider: str | None = None
    api_key: str | None = None
    for p in candidates:
        k = api_keys.get(p)
        if k:
            provider = p
            api_key = k
            break

    if provider is None or api_key is None:
        configured = [p for p in TEXT_DEFAULTS if api_keys.get(p)]
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"no API key registered — configure one in Settings (tried: {', '.join(candidates)}; configured: {configured or 'none'})",
        )

    text_model = TEXT_DEFAULTS.get(provider, default_model)

    prompt = (
        f"Translate the following text into {body.target_lang}. "
        "Preserve formatting (line breaks, bullets, headings). "
        "Do not add any preamble, explanation, or quotation marks — output the translation only.\n\n"
        f"---\n{body.text}\n---"
    )

    try:
        result = call_text_llm(provider, text_model, api_key, prompt)
    except Exception as exc:  # noqa: BLE001
        log.exception("translate failed")
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"translate failed: {exc}"
        ) from exc

    cost = record_text_cost(session, f"{provider}:{text_model}", text_model, result)
    translated = result.text.strip()
    if not translated:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "translate failed: empty response")

    return {
        "translated": translated + (_TRUNCATED_NOTE if result.truncated else ""),
        "model": f"{provider}:{text_model}",
        "tokens_in": result.tokens_in,
        "tokens_out": result.tokens_out,
        "cost_usd": cost,
    }
