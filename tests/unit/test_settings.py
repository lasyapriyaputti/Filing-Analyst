"""Unit tests for application settings and .env.example completeness."""

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from filing_analyst.settings import Settings, clear_settings_cache, get_settings

SECTION_10_ENV_VARS = {
    "FA_ENV",
    "FA_DATABASE_URL",
    "FA_QDRANT_URL",
    "FA_QDRANT_API_KEY",
    "ANTHROPIC_API_KEY",
    "FA_EDGAR_USER_AGENT",
    "FA_EDGAR_MAX_RPS",
    "FA_DATA_DIR",
    "FA_HF_HOME",
    "FA_DEFAULT_PIPELINE",
    "FA_DAILY_BUDGET_USD",
    "FA_DAILY_MAX_LLM_CALLS",
    "FA_LOG_LEVEL",
    "FA_LOG_RETENTION_DAYS",
    "FA_API_URL",
    "FA_API_KEY",
    "FA_MAX_UPLOAD_MB",
    "FA_MAX_PAGES",
}


@pytest.mark.unit
def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in SECTION_10_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    settings = Settings(_env_file=None)
    assert settings.env == "dev"
    assert settings.qdrant_url == "http://127.0.0.1:6333"
    assert settings.edgar_max_rps == 8.0
    assert settings.data_dir == Path("data")
    assert settings.default_pipeline == "full_v1"
    assert settings.log_level == "INFO"
    assert settings.log_retention_days == 90
    assert settings.api_url == "http://127.0.0.1:8000"
    assert settings.max_upload_mb == 60
    assert settings.max_pages == 600


@pytest.mark.unit
def test_settings_reads_env_vars_and_masks_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_anthropic = "sk-ant-fake-test-value-999"
    fake_api_key = "fa-fake-api-secret-888"
    fake_qdrant_key = "qd-fake-key-777"
    fake_db_url = "mysql+pymysql://fa:super-secret-db-pass@127.0.0.1:3306/fa?charset=utf8mb4"

    monkeypatch.setenv("FA_ENV", "test")
    monkeypatch.setenv("FA_DATABASE_URL", fake_db_url)
    monkeypatch.setenv("FA_QDRANT_URL", "http://127.0.0.1:6333/")
    monkeypatch.setenv("FA_QDRANT_API_KEY", fake_qdrant_key)
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake_anthropic)
    monkeypatch.setenv("FA_EDGAR_USER_AGENT", "TestAgent test@example.com")
    monkeypatch.setenv("FA_EDGAR_MAX_RPS", "5")
    monkeypatch.setenv("FA_DAILY_BUDGET_USD", "12.50")
    monkeypatch.setenv("FA_DAILY_MAX_LLM_CALLS", "250")
    monkeypatch.setenv("FA_LOG_LEVEL", "debug")
    monkeypatch.setenv("FA_API_KEY", fake_api_key)

    settings = Settings(_env_file=None)
    assert settings.env == "test"
    assert settings.qdrant_url == "http://127.0.0.1:6333"
    assert settings.edgar_max_rps == 5.0
    assert settings.daily_budget_usd == Decimal("12.50")
    assert settings.daily_max_llm_calls == 250
    assert settings.log_level == "DEBUG"
    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == fake_anthropic

    rendered = f"{settings!r} {settings!s}"
    for secret in (fake_anthropic, fake_api_key, fake_qdrant_key, "super-secret-db-pass"):
        assert secret not in rendered


@pytest.mark.unit
def test_settings_rejects_excessive_edgar_rps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FA_EDGAR_MAX_RPS", "9")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.unit
def test_settings_cache_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_settings_cache()
    monkeypatch.setenv("FA_DEFAULT_PIPELINE", "b0_baseline")
    first = get_settings()
    assert first.default_pipeline == "b0_baseline"

    monkeypatch.setenv("FA_DEFAULT_PIPELINE", "full_v1")
    assert get_settings() is first

    clear_settings_cache()
    second = get_settings()
    assert second is not first
    assert second.default_pipeline == "full_v1"
    clear_settings_cache()


@pytest.mark.unit
def test_env_example_lists_all_section_10_variables() -> None:
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    assert env_example.exists()

    defined_keys: set[str] = set()
    for raw_line in env_example.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, _ = line.partition("=")
        defined_keys.add(key.strip())

    missing = SECTION_10_ENV_VARS - defined_keys
    assert not missing, f"Missing Section 10 variables in .env.example: {sorted(missing)}"
