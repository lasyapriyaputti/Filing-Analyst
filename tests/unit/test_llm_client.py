"""Unit tests for LLMClient, caching, pricing, retries, structured repair, and redaction."""

import io
import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anthropic
import pytest
from pydantic import BaseModel

from filing_analyst.llm.anthropic_provider import AnthropicProvider
from filing_analyst.llm.cache import InMemoryLlmCache, compute_cache_key
from filing_analyst.llm.client import (
    LLMClient,
    LLMMessage,
    ProviderError,
    ProviderResult,
    ReplayCacheMissError,
    StructuredOutputError,
    TokenUsage,
    TransientProviderError,
)
from filing_analyst.llm.pricing import load_pricing
from filing_analyst.logging import configure_logging


class _AnswerSchema(BaseModel):
    metric: str
    value: int


class _FakeProvider:
    provider_name = "fake"

    def __init__(self, outcomes: Sequence[ProviderResult | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        self.calls.append(
            {
                "messages": list(messages),
                "model": model,
                "schema": schema,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.mark.unit
def test_second_identical_call_served_from_cache() -> None:
    cache = InMemoryLlmCache()
    pricing = load_pricing()
    provider = _FakeProvider(
        [
            ProviderResult(
                text="42",
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=1000, output_tokens=200),
                stop_reason="end_turn",
            )
        ]
    )
    client = LLMClient(provider, cache=cache, pricing=pricing, mode="live")
    msgs: list[LLMMessage] = [{"role": "user", "content": "What is 6*7?"}]

    first = client.complete(msgs, model="claude-haiku-5-5", temperature=0)
    second = client.complete(msgs, model="claude-haiku-5-5", temperature=0)

    assert len(provider.calls) == 1
    assert first.cached is False
    assert second.cached is True
    assert first.text == second.text == "42"
    assert first.cache_key == second.cache_key
    assert second.cost_usd == Decimal("0.000200")


@pytest.mark.unit
def test_canonical_json_cache_key_ignores_dict_key_order() -> None:
    k1 = compute_cache_key({"a": 1, "nested": {"x": 10, "y": 20}})
    k2 = compute_cache_key({"nested": {"y": 20, "x": 10}, "a": 1})
    assert k1 == k2
    assert len(k1) == 64


@pytest.mark.unit
def test_temperature_above_zero_bypasses_cache() -> None:
    cache = InMemoryLlmCache()
    provider = _FakeProvider(
        [
            ProviderResult(text="one", model="claude-haiku-5-5"),
            ProviderResult(text="two", model="claude-haiku-5-5"),
        ]
    )
    client = LLMClient(provider, cache=cache, mode="live")
    msgs: list[LLMMessage] = [{"role": "user", "content": "Say anything"}]

    r1 = client.complete(msgs, model="claude-haiku-5-5", temperature=0.5)
    r2 = client.complete(msgs, model="claude-haiku-5-5", temperature=0.5)

    assert len(provider.calls) == 2
    assert r1.cached is False
    assert r2.cached is False
    assert r1.cache_key is None
    assert len(cache) == 0


@pytest.mark.unit
def test_record_and_replay_offline_and_replay_miss_raises() -> None:
    cache = InMemoryLlmCache()
    provider = _FakeProvider(
        [
            ProviderResult(
                text="Recorded answer",
                model="claude-sonnet-5-5",
                usage=TokenUsage(input_tokens=500, output_tokens=100),
            )
        ]
    )
    recorder = LLMClient(provider, cache=cache, mode="record")
    msgs: list[LLMMessage] = [{"role": "user", "content": "Revenue?"}]
    recorded = recorder.complete(msgs, model="claude-sonnet-5-5")
    assert recorded.cached is False

    replayer = LLMClient(None, cache=cache, mode="replay", provider_name="fake")
    replayed = replayer.complete(msgs, model="claude-sonnet-5-5")
    assert replayed.cached is True
    assert replayed.text == "Recorded answer"

    with pytest.raises(ReplayCacheMissError):
        replayer.complete([{"role": "user", "content": "Uncached?"}], model="claude-sonnet-5-5")


@pytest.mark.unit
def test_missing_price_returns_none_cost(tmp_path: Path) -> None:
    empty_pricing = load_pricing(tmp_path / "does_not_exist.yaml")
    provider = _FakeProvider(
        [
            ProviderResult(
                text="ok",
                model="unknown-model-xyz",
                usage=TokenUsage(input_tokens=100, output_tokens=50),
            )
        ]
    )
    client = LLMClient(provider, pricing=empty_pricing, mode="live")
    resp = client.complete([{"role": "user", "content": "hi"}], model="unknown-model-xyz")
    assert resp.cost_usd is None


@pytest.mark.unit
def test_retries_with_backoff_on_transient_errors() -> None:
    sleeps: list[float] = []
    provider = _FakeProvider(
        [
            TransientProviderError("429 rate limit"),
            TransientProviderError("503 overloaded"),
            ProviderResult(text="recovered", model="claude-haiku-5-5"),
        ]
    )
    client = LLMClient(
        provider,
        mode="live",
        max_retries=2,
        base_backoff_s=1.0,
        sleep_fn=sleeps.append,
    )
    resp = client.complete([{"role": "user", "content": "retry"}], model="claude-haiku-5-5")
    assert resp.text == "recovered"
    assert len(provider.calls) == 3
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 1.25
    assert 2.0 <= sleeps[1] <= 2.25


@pytest.mark.unit
def test_non_transient_provider_error_does_not_retry() -> None:
    sleeps: list[float] = []
    provider = _FakeProvider([ProviderError("400 bad request")])
    client = LLMClient(provider, mode="live", max_retries=2, sleep_fn=sleeps.append)

    with pytest.raises(ProviderError):
        client.complete([{"role": "user", "content": "bad"}], model="claude-haiku-5-5")

    assert len(provider.calls) == 1
    assert sleeps == []


@pytest.mark.unit
def test_structured_output_repair_retry_succeeds_and_fails_after_exhaustion() -> None:
    cache = InMemoryLlmCache()
    provider = _FakeProvider(
        [
            ProviderResult(
                text="{not valid json",
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=100, output_tokens=20),
            ),
            ProviderResult(
                text='```json\n{"metric": "revenue", "value": 42}\n```',
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=150, output_tokens=30),
            ),
        ]
    )
    client = LLMClient(provider, cache=cache, pricing=load_pricing(), mode="live")
    resp = client.complete(
        [{"role": "user", "content": "Extract metric"}],
        model="claude-haiku-5-5",
        schema=_AnswerSchema,
    )

    assert resp.parsed == _AnswerSchema(metric="revenue", value=42)
    assert resp.repair_attempts == 1
    assert resp.usage.input_tokens == 250
    assert resp.usage.output_tokens == 50

    bad_provider = _FakeProvider(
        [
            ProviderResult(text="still bad", model="claude-haiku-5-5"),
            ProviderResult(text='{"metric": "only"}', model="claude-haiku-5-5"),
        ]
    )
    strict_client = LLMClient(bad_provider, mode="live", repair_retries=1)
    with pytest.raises(StructuredOutputError):
        strict_client.complete(
            [{"role": "user", "content": "Extract metric"}],
            model="claude-haiku-5-5",
            schema=_AnswerSchema,
        )


@pytest.mark.unit
def test_anthropic_provider_never_logs_api_key() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)

    fake_secret = "sk-ant-api03-never-leak-this-secret-key-999"  # noqa: S105
    mock_sdk_client = MagicMock(spec=anthropic.Anthropic)
    mock_block = MagicMock()
    mock_block.type = "text"
    mock_block.text = json.dumps({"metric": "eps", "value": 5})
    mock_block.model_dump.return_value = {"type": "text", "text": mock_block.text}

    mock_response = MagicMock()
    mock_response.content = [mock_block]
    mock_response.model = "claude-haiku-5-5"
    mock_response.stop_reason = "end_turn"
    mock_response.id = "msg_test_123"
    mock_response.usage = MagicMock(
        input_tokens=120,
        output_tokens=15,
        cache_read_input_tokens=0,
        cache_creation_input_tokens=0,
    )
    mock_sdk_client.messages.create.return_value = mock_response

    provider = AnthropicProvider(api_key=fake_secret, client=mock_sdk_client)
    llm = LLMClient(provider, cache=InMemoryLlmCache(), pricing=load_pricing(), mode="live")
    resp = llm.complete(
        [
            {"role": "system", "content": "Return JSON only."},
            {"role": "user", "content": "EPS?"},
        ],
        model="claude-haiku-5-5",
        schema=_AnswerSchema,
    )

    assert resp.parsed == _AnswerSchema(metric="eps", value=5)
    call_kwargs = mock_sdk_client.messages.create.call_args.kwargs
    assert call_kwargs["system"] == "Return JSON only."
    assert "output_config" in call_kwargs
    assert "temperature" not in call_kwargs

    log_text = buf.getvalue()
    assert fake_secret not in log_text
    assert "llm_complete" in log_text


@pytest.mark.unit
def test_anthropic_provider_error_mapping_and_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ProviderError, match="ANTHROPIC_API_KEY"):
        AnthropicProvider(api_key=None)

    mock_sdk_client = MagicMock(spec=anthropic.Anthropic)
    resp_429 = MagicMock(status_code=429, headers={})
    mock_sdk_client.messages.create.side_effect = anthropic.RateLimitError(
        "rate limited", response=resp_429, body=None
    )
    provider = AnthropicProvider(api_key="sk-ant-fake-key", client=mock_sdk_client)  # noqa: S106
    with pytest.raises(TransientProviderError):
        provider.complete([{"role": "user", "content": "hi"}], model="claude-haiku-5-5")

    resp_401 = MagicMock(status_code=401, headers={})
    mock_sdk_client.messages.create.side_effect = anthropic.AuthenticationError(
        "invalid key", response=resp_401, body=None
    )
    with pytest.raises(ProviderError):
        provider.complete([{"role": "user", "content": "hi"}], model="claude-haiku-5-5")
