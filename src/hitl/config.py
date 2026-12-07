"""Runtime configuration from environment variables (see `.env.example`)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All tunables in one place. Secrets are `SecretStr` so they never print by accident."""

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    database_url: str = "postgresql+psycopg://hitl_worker@localhost:5432/hitl"

    # LLM provider and its limits.
    llm_provider: Literal["mock", "gemini"] = "mock"
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-2.0-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = Field(default=3, ge=0, le=10)
    llm_backoff_base_seconds: float = 1.0
    llm_backoff_max_seconds: float = 20.0
    llm_calls_per_minute: int = Field(default=10, ge=1)
    llm_daily_token_budget: int = Field(default=200_000, ge=1)
    llm_max_input_chars: int = Field(default=8_000, ge=500)
    llm_max_output_tokens: int = Field(default=1_024, ge=64)
    llm_usd_per_1k_input_tokens: float = 0.0
    llm_usd_per_1k_output_tokens: float = 0.0

    # Agent policy.
    max_tool_calls_per_request: int = Field(default=4, ge=1, le=10)

    # Action execution.
    smtp_host: str = "mail-sink"
    smtp_port: int = 1025
    smtp_timeout_seconds: float = 10.0
    mail_from: str = "intake@harborvale.example"
    action_max_attempts: int = Field(default=5, ge=1)
    request_max_attempts: int = Field(default=3, ge=1)
    action_backoff_base_seconds: float = 2.0
    action_backoff_max_seconds: float = 300.0
    lease_seconds: int = Field(default=300, ge=10)
    worker_poll_seconds: float = 2.0
    worker_heartbeat_file: str = "/tmp/worker-heartbeat"  # noqa: S108 - tmpfs in the container

    # Web UI and intake API.
    reviewer_username: str = "reviewer"
    reviewer_password: SecretStr = SecretStr("")
    session_secret: SecretStr = SecretStr("")
    intake_token: SecretStr = SecretStr("")
    cookie_secure: bool = False
    login_max_failures: int = 5
    login_window_seconds: int = 300

    eval_report_path: str = "eval/report.json"
    firm_name: str = "Harbor & Vale Legal (fictional)"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings (read once from the environment)."""
    return Settings()
