"""Settings from .env (pydantic-settings). Secrets live only in .env, never in code."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    # OpenAI (agents + Cognee)
    openai_api_key: str = ""
    agent_model: str = ""
    llm_provider: str = "openai"
    llm_api_key: str = ""
    ontology_file_path: str = "./config/agentact.owl"

    # Hotdata (optional backend, not used in the tick path)
    hotdata_api_key: str = ""
    hotdata_database_id: str = ""

    # AIsa (market check) - only on when a key exists
    aisa_api_key: str = ""
    aisa_enabled: bool = False
    aisa_max_total_usd: float = 1.0

    # Watcher
    watch_interval_seconds: int = 20
    cooldown_minutes: int = 30
    # Replay (public historical data played back hour by hour; see agentact/replay.py)
    replay_history_days: int = 14
    replay_runway_days: int = 30   # long histories start this many days before their end

    # ElevenLabs
    elevenlabs_api_key: str = ""
    elevenlabs_agent_id: str = ""
    elevenlabs_phone_number_id: str = ""
    alert_to_number: str = ""
    agentact_webhook_secret: str = ""

    # Slack
    slack_bot_token: str = ""
    slack_channel_id: str = ""
    slack_signing_secret: str = ""

    # Email ticket (Resend)
    resend_api_key: str = ""
    alert_email_from: str = ""
    alert_email_to: str = ""

    # Access control (see agentact/security.py)
    agentact_admin_token: str = ""
    agentact_public_demo: bool = False
    # true = email/Slack/phone only log what they would send (tests, QA, demos)
    agentact_disable_channels: bool = False

    # App
    port: int = 8080
    public_base_url: str = ""

    @property
    def model(self) -> str:
        return self.agent_model or "gpt-6-luna"

    @property
    def openai_key(self) -> str:
        return self.openai_api_key or self.llm_api_key

    @property
    def aisa_on(self) -> bool:
        return bool(self.aisa_enabled and self.aisa_api_key)

    @property
    def email_on(self) -> bool:
        return not self.agentact_disable_channels and bool(self.resend_api_key and self.alert_email_from and self.alert_email_to)

    @property
    def slack_on(self) -> bool:
        return not self.agentact_disable_channels and bool(self.slack_bot_token and self.slack_channel_id)

    @property
    def phone_on(self) -> bool:
        return not self.agentact_disable_channels and bool(
            self.elevenlabs_api_key
            and self.elevenlabs_agent_id
            and self.elevenlabs_phone_number_id
            and self.alert_to_number
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
