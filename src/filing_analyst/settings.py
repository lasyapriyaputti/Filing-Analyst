"""Application settings loaded from environment variables and optional .env file.

This module is the only place in the codebase permitted to read environment
variables. Behavioural pipeline parameters belong in experiment YAML configs,
not here.
"""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
AppEnv = Literal["dev", "test", "prod"]


class Settings(BaseSettings):
    """Typed runtime configuration sourced from ``FA_*`` and ``ANTHROPIC_API_KEY``."""

    model_config = SettingsConfigDict(
        env_prefix="FA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    env: AppEnv = "dev"
    database_url: SecretStr | None = None
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("anthropic_api_key", "ANTHROPIC_API_KEY"),
    )
    edgar_user_agent: str | None = None
    edgar_max_rps: float = Field(default=8.0, gt=0.0, le=8.0)
    data_dir: Path = Path("data")
    hf_home: Path | None = None
    default_pipeline: str = "full_v1"
    daily_budget_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    daily_max_llm_calls: int | None = Field(default=None, ge=1)
    log_level: LogLevel = "INFO"
    log_retention_days: int = Field(default=90, ge=1)
    api_url: str = "http://127.0.0.1:8000"
    api_key: SecretStr | None = None
    max_upload_mb: int = Field(default=60, ge=1)
    max_pages: int = Field(default=600, ge=1)

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("qdrant_url", "api_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings loaded from environment / .env."""
    return Settings()


def clear_settings_cache() -> None:
    """Clear the cached Settings instance (primarily for tests)."""
    get_settings.cache_clear()
