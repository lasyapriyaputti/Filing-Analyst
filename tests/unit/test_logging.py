"""Unit tests for structured JSON logging, request_id context, and secret redaction."""

import io
import json
import logging

import pytest
from pydantic import SecretStr

from filing_analyst.logging import (
    REDACTED,
    configure_logging,
    get_logger,
    get_request_id,
    request_id_context,
)
from filing_analyst.settings import Settings


@pytest.mark.unit
def test_logging_emits_json_with_request_id() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)
    logger = get_logger("test.logger")

    assert get_request_id() is None
    with request_id_context("req-abc-123"):
        assert get_request_id() == "req-abc-123"
        logger.info("hello_world", step="unit")
    assert get_request_id() is None

    logger.info("after_context")

    lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    assert len(lines) == 2

    assert lines[0]["event"] == "hello_world"
    assert lines[0]["level"] == "info"
    assert lines[0]["request_id"] == "req-abc-123"
    assert lines[0]["step"] == "unit"
    assert "timestamp" in lines[0]

    assert lines[1]["event"] == "after_context"
    assert "request_id" not in lines[1]


@pytest.mark.unit
def test_logging_redacts_keys_authorization_and_settings() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)
    logger = get_logger("test.redaction")

    fake_api_key = "fake-api-key-12345"
    fake_custom_key = "fake-custom-key-67890"
    fake_auth = "Bearer secret-bearer-token-xyz"
    fake_anthropic = "sk-ant-fakekeyvalue99999"
    fake_db_pass = "superSecretDbPass"  # noqa: S105

    settings = Settings(
        _env_file=None,
        anthropic_api_key=SecretStr(fake_anthropic),
        api_key=SecretStr(fake_api_key),
        database_url=SecretStr(f"mysql+pymysql://fa:{fake_db_pass}@127.0.0.1:3306/fa"),
    )

    logger.info(
        "secret_test",
        FAKE_KEY=fake_custom_key,
        api_key=fake_api_key,
        Authorization=fake_auth,
        headers={
            "Authorization": fake_auth,
            "X-Api-Key": fake_api_key,
            "Accept": "application/json",
        },
        msg_with_inline=f"header Authorization {fake_auth} and key {fake_anthropic}",
        dsn=f"mysql+pymysql://fa:{fake_db_pass}@127.0.0.1:3306/fa",
        settings=settings,
    )

    raw_output = buf.getvalue()
    secrets = (
        fake_api_key,
        fake_custom_key,
        "secret-bearer-token-xyz",
        fake_anthropic,
        fake_db_pass,
    )
    for secret in secrets:
        assert secret not in raw_output

    payload = json.loads(raw_output.strip())
    assert payload["FAKE_KEY"] == REDACTED
    assert payload["api_key"] == REDACTED
    assert payload["Authorization"] == REDACTED
    assert payload["headers"]["Authorization"] == REDACTED
    assert payload["headers"]["X-Api-Key"] == REDACTED
    assert payload["headers"]["Accept"] == "application/json"
    assert payload["settings"]["anthropic_api_key"] == REDACTED
    assert payload["settings"]["database_url"] == REDACTED
    assert f":{REDACTED}@" in payload["dsn"]


@pytest.mark.unit
def test_stdlib_logging_also_emits_redacted_json() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)
    stdlib_logger = logging.getLogger("external.lib")

    with request_id_context("req-stdlib-1"):
        stdlib_logger.warning("called with Bearer topsecret987")

    raw_output = buf.getvalue().strip()
    assert "topsecret987" not in raw_output
    payload = json.loads(raw_output)
    assert payload["request_id"] == "req-stdlib-1"
    assert payload["level"] == "warning"
    assert REDACTED in payload["event"]
