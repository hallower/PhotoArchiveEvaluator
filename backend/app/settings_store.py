"""런타임 설정 (settings 테이블) 접근 헬퍼.

config.py는 부팅 시 환경변수/.env에서 읽는 정적 설정.
settings_store는 사용자가 UI에서 수정 가능한 동적 설정.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .storage.models import Setting

# 키 상수
EVAL_PROMPT = "eval.prompt"
EVAL_DOCUMENTARY_PROMPT = "eval.documentary_prompt"
EVAL_MAX_WORKERS = "eval.max_workers"
EXTERNAL_ALLOW_SEND = "external.allow_send"
EXTERNAL_STRIP_EXIF = "external.strip_exif"
EXTERNAL_DEFAULT_MODEL = "external.default_model"
LIBRARY_MIN_SCORE = "library.min_score"
SCAN_LOCAL_PATHS = "scan.local.paths"  # JSON list[str]
SCAN_DSM_PATHS = "scan.dsm.paths"  # JSON list[str]
BACKUP_AUTO_DAYS = "backup.auto_days"  # 자동 백업 간격(일). 0이면 끔
LAST_FULL_RESCAN = "scan.last_full_rescan_at"  # ISO 시각 — 전체 재스캔을 끝까지 마친 때

DEFAULT_EVAL_PROMPT = (
    "a high-quality aesthetic photograph with strong composition, "
    "balanced lighting, mood, and emotional impact, suitable for "
    "a photography portfolio or contest"
)
DEFAULT_DOCUMENTARY_PROMPT = (
    "a powerful documentary photograph capturing an authentic "
    "decisive moment of real human life — candid, photojournalistic, "
    "showing social reality, emotional truth, and storytelling depth, "
    "suitable for a photo essay or photojournalism portfolio"
)
DEFAULT_MIN_SCORE = 80.0  # 0-100 스케일. raw 6.2 ≈ 80 (strong photo)
DEFAULT_MAX_WORKERS = 2  # GPU 1개 + 다운로드 오버랩 가정 시 2가 sweet spot
MAX_ALLOWED_WORKERS = 6
DEFAULT_ADVANCED_PROMPT = (
    "You are a senior photography reviewer. Analyze this photograph with focus on:\n"
    "1. Composition and framing\n"
    "2. Lighting and tonal quality\n"
    "3. Subject and storytelling\n"
    "4. Technical execution (focus, exposure, color)\n"
    "5. Overall mood and emotional impact\n\n"
    "Conclude with: (a) specific strengths, (b) areas to improve, "
    "(c) suitability for portfolio/contest submission with reasoning."
)
DEFAULT_EXTERNAL_MODEL = "claude-sonnet-4-6"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get(session: Session, key: str, default: str | None = None) -> str | None:
    row = session.execute(select(Setting).where(Setting.key == key)).scalar_one_or_none()
    return row.value if row else default


def set_value(session: Session, key: str, value: str) -> None:
    row = session.execute(select(Setting).where(Setting.key == key)).scalar_one_or_none()
    if row:
        row.value = value
        row.updated_at = _utc_now()
    else:
        session.add(Setting(key=key, value=value))
    session.commit()


def get_eval_prompt(session: Session) -> str:
    return get(session, EVAL_PROMPT, default=DEFAULT_EVAL_PROMPT) or DEFAULT_EVAL_PROMPT


def get_documentary_prompt(session: Session) -> str:
    return (
        get(session, EVAL_DOCUMENTARY_PROMPT, default=DEFAULT_DOCUMENTARY_PROMPT)
        or DEFAULT_DOCUMENTARY_PROMPT
    )


def get_min_score(session: Session) -> float:
    raw = get(session, LIBRARY_MIN_SCORE)
    if raw is None:
        return DEFAULT_MIN_SCORE
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_MIN_SCORE


def set_min_score(session: Session, value: float) -> None:
    set_value(session, LIBRARY_MIN_SCORE, str(value))


def get_max_workers(session: Session) -> int:
    raw = get(session, EVAL_MAX_WORKERS)
    if raw is None:
        return DEFAULT_MAX_WORKERS
    try:
        n = int(raw)
        return max(1, min(MAX_ALLOWED_WORKERS, n))
    except ValueError:
        return DEFAULT_MAX_WORKERS


def set_max_workers(session: Session, n: int) -> None:
    n = max(1, min(MAX_ALLOWED_WORKERS, int(n)))
    set_value(session, EVAL_MAX_WORKERS, str(n))


def get_backup_auto_days(session: Session) -> int:
    try:
        return max(0, int(get(session, BACKUP_AUTO_DAYS) or 0))
    except ValueError:
        return 0


def get_external_allow_send(session: Session) -> bool:
    raw = get(session, EXTERNAL_ALLOW_SEND)
    return (raw or "false").lower() == "true"


def set_external_allow_send(session: Session, allow: bool) -> None:
    set_value(session, EXTERNAL_ALLOW_SEND, "true" if allow else "false")


def get_external_strip_exif(session: Session) -> bool:
    raw = get(session, EXTERNAL_STRIP_EXIF)
    if raw is None:
        return True  # 기본 ON (개인정보 보호)
    return raw.lower() == "true"


def set_external_strip_exif(session: Session, strip: bool) -> None:
    set_value(session, EXTERNAL_STRIP_EXIF, "true" if strip else "false")


def get_external_default_model(session: Session) -> str:
    return get(session, EXTERNAL_DEFAULT_MODEL, default=DEFAULT_EXTERNAL_MODEL) or DEFAULT_EXTERNAL_MODEL


def set_external_default_model(session: Session, model: str) -> None:
    set_value(session, EXTERNAL_DEFAULT_MODEL, model)


def get_paths_list(session: Session, key: str) -> list[str]:
    import json

    raw = get(session, key)
    if not raw:
        return []
    try:
        v = json.loads(raw)
        if isinstance(v, list):
            return [str(p) for p in v if p]
    except json.JSONDecodeError:
        pass
    return []


def set_paths_list(session: Session, key: str, paths: list[str]) -> None:
    import json

    cleaned = [p.strip() for p in paths if p and p.strip()]
    set_value(session, key, json.dumps(cleaned, ensure_ascii=False))
