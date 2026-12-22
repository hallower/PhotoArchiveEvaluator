"""환경 변수 / .env 기반 설정.

우선순위: 환경변수 (PAE_*) > .env > 기본값.
런타임 변경되는 사용자 설정은 settings 테이블에 저장하며 본 모듈은 부팅 단계만 담당.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/ 폴더. 데이터 위치의 기본값을 여기에 고정한다 — 실행 위치(cwd)에 따라 기본값이
# 바뀌면, 다른 폴더에서 서버를 띄웠을 때 빈 DB와 새 session.key가 조용히 만들어진다.
_BACKEND_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PAE_",
        env_file=_BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 서버
    # (바인드 주소·포트는 start.bat / start.sh가 PAE_HOST, PAE_PORT로 uvicorn에 넘긴다)
    log_level: str = "INFO"
    api_docs: bool = False
    """True면 /docs, /openapi.json을 연다. 로그인 없이 보이므로 개발할 때만."""

    # 스캔
    auto_rescan_hours: int = 24
    """전체 재스캔 간격(시간). 0이면 끔."""
    autoscan: bool = False
    """서버를 켤 때 바로 전체 재스캔 (start.bat --scan)."""

    # 데이터 위치 (상대 경로는 backend/ 기준)
    data_dir: Path = _BACKEND_DIR / "data"
    db_url: str = ""
    """비어 있으면 data_dir/photo_archive.sqlite."""

    # 세션 / 쿠키
    session_secret_env: str = ""
    """비어 있으면 data_dir/session.key를 자동 생성·재사용. 환경변수로 강제 가능."""

    cookie_secure: bool = False
    """HTTPS 배포 시 True. LAN HTTP 개발은 False(기본)."""

    cookie_max_age_days: int = 30

    @model_validator(mode="after")
    def _anchor_paths(self) -> "Settings":
        if not self.data_dir.is_absolute():
            self.data_dir = (_BACKEND_DIR / self.data_dir).resolve()
        if not self.db_url:
            self.db_url = f"sqlite:///{(self.data_dir / 'photo_archive.sqlite').as_posix()}"
        return self

    @property
    def thumb_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


settings = Settings()
