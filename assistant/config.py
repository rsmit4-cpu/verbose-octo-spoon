"""Configuratie uit omgevingsvariabelen (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _ids(raw: str) -> set[int]:
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


@dataclass(frozen=True)
class Config:
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    allowed_user_ids: set[int] = field(default_factory=lambda: _ids(os.getenv("ALLOWED_USER_IDS", "")))
    timezone: ZoneInfo = ZoneInfo(os.getenv("TIMEZONE", "Europe/Amsterdam"))
    model: str = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
    effort: str = os.getenv("CLAUDE_EFFORT", "medium")
    data_dir: Path = Path(os.getenv("DATA_DIR", "./data"))
    ms_client_id: str = os.getenv("MS_CLIENT_ID", "")
    ms_tenant: str = os.getenv("MS_TENANT", "consumers")
    voice_replies: str = os.getenv("VOICE_REPLIES", "auto")  # auto = terugpraten als jij inspreekt; aan; uit
    briefing_time: str = os.getenv("BRIEFING_TIME", "07:30")  # 'uit' = geen ochtendoverzicht
    api_token: str = os.getenv("API_TOKEN", "")
    api_host: str = os.getenv("API_HOST", "0.0.0.0")
    api_port: int = int(os.getenv("API_PORT", "8080"))

    sales_interval_minutes: int = int(os.getenv("SALES_INTERVAL_MINUTES", "120"))
    sales_max_runs: int = int(os.getenv("SALES_MAX_RUNS_PER_DAY", "8"))
    sales_max_connects: int = int(os.getenv("SALES_MAX_CONNECTS_PER_DAY", "20"))
    sales_max_messages: int = int(os.getenv("SALES_MAX_MESSAGES_PER_DAY", "20"))
    sales_morning: str = os.getenv("SALES_MORNING", "08:00")

    @property
    def sales_profile(self) -> Path:
        return self.data_dir / "sales_profile.md"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "assistant.db"

    @property
    def google_credentials(self) -> Path:
        return self.data_dir / "google_credentials.json"

    @property
    def google_token(self) -> Path:
        return self.data_dir / "google_token.json"

    @property
    def ms_token_cache(self) -> Path:
        return self.data_dir / "ms_token_cache.json"


def load() -> Config:
    cfg = Config()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg
