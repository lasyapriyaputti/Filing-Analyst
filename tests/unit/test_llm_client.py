"""Unit tests for LLMClient, GroqProvider, caching, pricing, retries, repair, and redaction."""

import io
import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import groq
import pytest
from pydantic import BaseModel, Field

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
from filing_analyst.llm.groq_provider import (
    GroqProvider,
    build_groq_json_schema,
    create_llm_provider,
)
from filing_analyst.llm.pricing import load_pricing
from filing_analyst.logging import configure_logging
from filing_analyst.settings import clear_settings_cache

_GROQ_MODEL = "openai/gpt-oss-120b"


class _NestedCitation(BaseModel):
    page: int
    quote: str | None = None


class _AnswerSchema(BaseModel):
    metric: str
    value: int
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    citations: list[_NestedCitation] = Field(default_factory=list)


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
                model=_GROQ_MODEL,
                usage=TokenUsage(input_tokens=1000, output_tokens=200),
                stop_reason="stop",
            )
        ]
    )
    client = LLMClient(provider, cache=cache, pricing=pricing, mode="live")
    msgs: list[LLMMessage] = [{"role": "user", "content": "What is 6*7?"}]

    first = client.complete(msgs, model=_GROQ_MODEL, temperature=0)
    second = client.complete(msgs, model=_GROQ_MODEL, temperature=0)

    assert len(provider.calls) == 1
    assert first.cached is False
    assert second.cached is True
    assert first.text == second.text == "42"
    assert first.cache_key == second.cache_key
    # 1000 * $0.33/M + 200 * $0.71/M = $0.000472
    assert second.cost_usd == Decimal("0.000472")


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
            ProviderResult(text="one", model=_GROQ_MODEL),
            ProviderResult(text="two", model=_GROQ_MODEL),
        ]
    )
    client = LLMClient(provider, cache=cache, mode="live")
    msgs: list[LLMMessage] = [{"role": "user", "content": "Say anything"}]

    r1 = client.complete(msgs, model=_GROQ_MODEL, temperature=0.5)
    r2 = client.complete(msgs, model=_GROQ_MODEL, temperature=0.5)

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
                model=_GROQ_MODEL,
                usage=TokenUsage(input_tokens=500, output_tokens=100),
            )
        ]
    )
    recorder = LLMClient(provider, cache=cache, mode="record")
    msgs: list[LLMMessage] = [{"role": "user", "content": "Revenue?"}]
    recorded = recorder.complete(msgs, model=_GROQ_MODEL)
    assert recorded.cached is False

    replayer = LLMClient(None, cache=cache, mode="replay", provider_name="fake")
    replayed = replayer.complete(msgs, model=_GROQ_MODEL)
    assert replayed.cached is True
    assert replayed.text == "Recorded answer"

    with pytest.raises(ReplayCacheMissError):
        replayer.complete([{"role": "user", "content": "Uncached?"}], model=_GROQ_MODEL)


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
def test_retries_with_backoff_and_retry_after_on_transient_errors() -> None:
    sleeps: list[float] = []
    provider = _FakeProvider(
        [
            TransientProviderError("429 rate limit", retry_after_s=3.5),
            TransientProviderError("503 overloaded"),
            ProviderResult(text="recovered", model=_GROQ_MODEL),
        ]
    )
    client = LLMClient(
        provider,
        mode="live",
        max_retries=2,
        base_backoff_s=1.0,
        sleep_fn=sleeps.append,
    )
    resp = client.complete([{"role": "user", "content": "retry"}], model=_GROQ_MODEL)
    assert resp.text == "recovered"
    assert len(provider.calls) == 3
    assert len(sleeps) == 2
    assert sleeps[0] == pytest.approx(3.5)
    assert 2.0 <= sleeps[1] <= 2.25


@pytest.mark.unit
def test_non_transient_provider_error_does_not_retry() -> None:
    sleeps: list[float] = []
    provider = _FakeProvider([ProviderError("400 bad request")])
    client = LLMClient(provider, mode="live", max_retries=2, sleep_fn=sleeps.append)

    with pytest.raises(ProviderError):
        client.complete([{"role": "user", "content": "bad"}], model=_GROQ_MODEL)

    assert len(provider.calls) == 1
    assert sleeps == []


@pytest.mark.unit
def test_structured_output_repair_retry_succeeds_and_fails_after_exhaustion() -> None:
    cache = InMemoryLlmCache()
    provider = _FakeProvider(
        [
            ProviderResult(
                text="{not valid json",
                model=_GROQ_MODEL,
                usage=TokenUsage(input_tokens=100, output_tokens=20),
            ),
            ProviderResult(
                text='```json\n{"metric": "revenue", "value": 42}\n```',
                model=_GROQ_MODEL,
                usage=TokenUsage(input_tokens=150, output_tokens=30),
            ),
        ]
    )
    client = LLMClient(provider, cache=cache, pricing=load_pricing(), mode="live")
    resp = client.complete(
        [{"role": "user", "content": "Extract metric"}],
        model=_GROQ_MODEL,
        schema=_AnswerSchema,
    )

    assert resp.parsed == _AnswerSchema(metric="revenue", value=42)
    assert resp.repair_attempts == 1
    assert resp.usage.input_tokens == 250
    assert resp.usage.output_tokens == 50

    bad_provider = _FakeProvider(
        [
            ProviderResult(text="still bad", model=_GROQ_MODEL),
            ProviderResult(text='{"metric": "only"}', model=_GROQ_MODEL),
        ]
    )
    strict_client = LLMClient(bad_provider, mode="live", repair_retries=1)
    with pytest.raises(StructuredOutputError):
        strict_client.complete(
            [{"role": "user", "content": "Extract metric"}],
            model=_GROQ_MODEL,
            schema=_AnswerSchema,
        )


@pytest.mark.unit
def test_groq_strict_schema_builder_normalizes_nested_defs_and_required() -> None:
    fmt = build_groq_json_schema(_AnswerSchema)
    assert fmt["type"] == "json_schema"
    js = fmt["json_schema"]
    assert js["name"] == "_AnswerSchema"
    assert js["strict"] is True

    root = js["schema"]
    assert root["additionalProperties"] is False
    assert set(root["required"]) == {"metric", "value", "confidence", "citations"}
    assert root["properties"]["confidence"]["minimum"] == 0.0
    assert root["properties"]["confidence"]["maximum"] == 1.0

    nested_def = root["$defs"]["_NestedCitation"]
    assert nested_def["additionalProperties"] is False
    assert set(nested_def["required"]) == {"page", "quote"}


@pytest.mark.unit
def test_groq_provider_initialization_reads_settings_and_rejects_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_settings_cache()
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "")
    try:
        with pytest.raises(ProviderError, match="GROQ_API_KEY"):
            GroqProvider(api_key=None)

        monkeypatch.setenv("GROQ_API_KEY", "gsk_from_env_1234567890")
        clear_settings_cache()
        provider = GroqProvider()
        assert provider.provider_name == "groq"
    finally:
        clear_settings_cache()


@pytest.mark.unit
def test_groq_provider_messages_usage_caching_and_never_logs_api_key() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)

    fake_secret = "gsk_never_leak_this_secret_key_999"  # noqa: S105
    mock_sdk_client = MagicMock(spec=groq.Groq)

    payload_text = json.dumps({"metric": "eps", "value": 5, "confidence": 0.9, "citations": []})
    mock_msg = MagicMock()
    mock_msg.content = payload_text
    mock_msg.model_dump.return_value = {"role": "assistant", "content": payload_text}

    mock_choice = MagicMock()
    mock_choice.message = mock_msg
    mock_choice.finish_reason = "stop"

    mock_prompt_details = MagicMock()
    mock_prompt_details.cached_tokens = 200

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 1200
    mock_usage.completion_tokens = 100
    mock_usage.prompt_tokens_details = mock_prompt_details

    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_response.model = _GROQ_MODEL
    mock_response.id = "chatcmpl_test_123"
    mock_response.usage = mock_usage
    mock_sdk_client.chat.completions.create.return_value = mock_response

    provider = GroqProvider(api_key=fake_secret, client=mock_sdk_client)
    llm = LLMClient(provider, cache=InMemoryLlmCache(), pricing=load_pricing(), mode="live")
    resp = llm.complete(
        [
            {"role": "system", "content": "Return JSON only."},
            {"role": "user", "content": "EPS?"},
        ],
        model=_GROQ_MODEL,
        schema=_AnswerSchema,
        temperature=0.0,
        max_tokens=512,
    )

    assert resp.parsed == _AnswerSchema(metric="eps", value=5, confidence=0.9, citations=[])
    # 1200 total prompt - 200 cached = 1000 uncached input tokens + 200 cache read + 100 output
    assert resp.usage.input_tokens == 1000
    assert resp.usage.cache_read_input_tokens == 200
    assert resp.usage.output_tokens == 100
    # Cost: (1000 * 0.33 + 100 * 0.71 + 200 * 0.17) / 1e6 = 0.000435
    assert resp.cost_usd == Decimal("0.000435")

    call_kwargs = mock_sdk_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["messages"] == [
        {"role": "system", "content": "Return JSON only."},
        {"role": "user", "content": "EPS?"},
    ]
    assert call_kwargs["temperature"] == 0.0
    assert call_kwargs["max_completion_tokens"] == 512
    assert call_kwargs["response_format"]["type"] == "json_schema"
    assert call_kwargs["response_format"]["json_schema"]["strict"] is True

    log_text = buf.getvalue()
    assert fake_secret not in log_text
    assert "llm_complete" in log_text


@pytest.mark.unit
def test_groq_provider_rejects_tools_and_maps_errors_and_retry_after() -> None:
    mock_sdk_client = MagicMock(spec=groq.Groq)
    provider = GroqProvider(api_key="gsk_fake_key_000000", client=mock_sdk_client)  # noqa: S106

    with pytest.raises(ProviderError, match="Tool calling is not supported"):
        provider.complete(
            [{"role": "user", "content": "hi"}],
            model=_GROQ_MODEL,
            tools=[{"type": "function", "function": {"name": "calc"}}],
        )

    resp_429 = MagicMock(status_code=429, headers={"Retry-After": "4.25"})
    mock_sdk_client.chat.completions.create.side_effect = groq.RateLimitError(
        "rate limited", response=resp_429, body=None
    )
    with pytest.raises(TransientProviderError) as rate_exc:
        provider.complete([{"role": "user", "content": "hi"}], model=_GROQ_MODEL)
    assert rate_exc.value.retry_after_s == pytest.approx(4.25)

    resp_500 = MagicMock(status_code=503, headers={"retry-after": "2"})
    mock_sdk_client.chat.completions.create.side_effect = groq.InternalServerError(
        "server busy", response=resp_500, body=None
    )
    with pytest.raises(TransientProviderError):
        provider.complete([{"role": "user", "content": "hi"}], model=_GROQ_MODEL)

    mock_sdk_client.chat.completions.create.side_effect = groq.APIConnectionError(
        request=MagicMock()
    )
    with pytest.raises(TransientProviderError):
        provider.complete([{"role": "user", "content": "hi"}], model=_GROQ_MODEL)

    resp_401 = MagicMock(status_code=401, headers={})
    mock_sdk_client.chat.completions.create.side_effect = groq.AuthenticationError(
        "invalid key", response=resp_401, body=None
    )
    with pytest.raises(ProviderError, match="401"):
        provider.complete([{"role": "user", "content": "hi"}], model=_GROQ_MODEL)

    resp_400 = MagicMock(status_code=400, headers={})
    mock_sdk_client.chat.completions.create.side_effect = groq.BadRequestError(
        "unsupported schema", response=resp_400, body=None
    )
    with pytest.raises(ProviderError, match="HTTP 400"):
        provider.complete([{"role": "user", "content": "hi"}], model=_GROQ_MODEL)


@pytest.mark.unit
def test_provider_selection_from_config_groq_only(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_settings_cache()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_cfg_dispatch_test_key")
    try:
        provider = create_llm_provider("groq", min_request_interval_s=2.5)
        assert isinstance(provider, GroqProvider)
        assert provider.provider_name == "groq"

        with pytest.raises(ProviderError, match="Groq .* sole supported provider"):
            create_llm_provider("anthropic")
    finally:
        clear_settings_cache()


@pytest.mark.unit
def test_groq_provider_enforces_configurable_request_delay() -> None:
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    mock_sdk_client = MagicMock(spec=groq.Groq)
    mock_msg = MagicMock(content="ok")
    mock_msg.model_dump.return_value = {"role": "assistant", "content": "ok"}
    mock_choice = MagicMock(message=mock_msg, finish_reason="stop")
    mock_usage = MagicMock(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)
    mock_sdk_client.chat.completions.create.return_value = MagicMock(
        choices=[mock_choice],
        model=_GROQ_MODEL,
        id="chatcmpl_delay",
        usage=mock_usage,
    )

    with pytest.raises(ValueError, match="min_request_interval_s"):
        GroqProvider(api_key="gsk_fake", client=mock_sdk_client, min_request_interval_s=-1.0)  # noqa: S106

    provider = GroqProvider(
        api_key="gsk_fake_key",  # noqa: S106
        client=mock_sdk_client,
        min_request_interval_s=5.0,
        clock_fn=fake_clock,
        sleep_fn=fake_sleep,
    )
    msgs: list[LLMMessage] = [{"role": "user", "content": "hello"}]

    provider.complete(msgs, model=_GROQ_MODEL)
    assert sleeps == []

    now[0] += 1.5
    provider.complete(msgs, model=_GROQ_MODEL)
    assert sleeps == [pytest.approx(3.5)]
    assert now[0] == pytest.approx(105.0)

    now[0] += 6.0
    provider.complete(msgs, model=_GROQ_MODEL)
    assert len(sleeps) == 1


@pytest.mark.unit
def test_bounded_exponential_backoff_and_retry_exhaustion_reporting() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)
    sleeps: list[float] = []
    provider = _FakeProvider(
        [
            TransientProviderError("429 rate limit", retry_after_s=None),
            TransientProviderError("503 server error"),
            TransientProviderError("503 server error"),
            TransientProviderError("429 rate limit", retry_after_s=6.0),
            TransientProviderError("429 rate limit", retry_after_s=2.0),
        ]
    )
    client = LLMClient(
        provider,
        mode="live",
        max_retries=4,
        base_backoff_s=1.0,
        max_backoff_s=2.5,
        sleep_fn=sleeps.append,
    )

    with pytest.raises(
        TransientProviderError, match="retries exhausted after 5 attempt"
    ) as exc_info:
        client.complete([{"role": "user", "content": "sensitive filing text"}], model=_GROQ_MODEL)

    assert len(provider.calls) == 5
    assert exc_info.value.retry_after_s == pytest.approx(2.0)
    # Attempts 0..3: 1.0..1.25, 2.0..2.25, capped 2.5, Retry-After 6.0 (> 2.5 cap).
    assert len(sleeps) == 4
    assert 1.0 <= sleeps[0] <= 1.25
    assert 2.0 <= sleeps[1] <= 2.25
    assert sleeps[2] == pytest.approx(2.5)
    assert sleeps[3] == pytest.approx(6.0)

    logs = buf.getvalue()
    assert "llm_retries_exhausted" in logs
    assert "attempts" in logs
    assert "sensitive filing text" not in logs


@pytest.mark.unit
def test_65s_pacing_applies_to_retries_repair_calls_and_logs_total_tokens() -> None:
    buf = io.StringIO()
    configure_logging(level="INFO", stream=buf)
    now = [1000.0]
    call_timestamps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    def _mk_response(content: str, in_tok: int, out_tok: int) -> MagicMock:
        msg = MagicMock(content=content)
        msg.model_dump.return_value = {"role": "assistant", "content": content}
        choice = MagicMock(message=msg, finish_reason="stop")
        usage = MagicMock(
            prompt_tokens=in_tok,
            completion_tokens=out_tok,
            prompt_tokens_details=None,
        )
        return MagicMock(
            choices=[choice],
            model=_GROQ_MODEL,
            id="chatcmpl_pacing",
            usage=usage,
        )

    resp_429_short = MagicMock(status_code=429, headers={"Retry-After": "10"})
    err_429_short = groq.RateLimitError("429 short", response=resp_429_short, body=None)
    resp_429_long = MagicMock(status_code=429, headers={"Retry-After": "80"})
    err_429_long = groq.RateLimitError("429 long", response=resp_429_long, body=None)

    outcomes: list[Any] = [
        err_429_short,
        _mk_response("{bad json", 3700, 100),  # initial response fails Pydantic validation
        err_429_long,
        _mk_response(
            '{"metric": "eps", "value": 7, "confidence": 1.0, "citations": []}', 3900, 440
        ),
    ]

    mock_sdk_client = MagicMock(spec=groq.Groq)

    def fake_create(**_kwargs: Any) -> Any:
        # Record timestamp at actual SDK call entry and simulate 1.5s network latency.
        call_timestamps.append(now[0])
        now[0] += 1.5
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    mock_sdk_client.chat.completions.create.side_effect = fake_create

    provider = GroqProvider(
        api_key="gsk_fake_key_pacing",  # noqa: S106
        client=mock_sdk_client,
        min_request_interval_s=65.0,
        clock_fn=fake_clock,
        sleep_fn=fake_sleep,
    )
    client = LLMClient(
        provider,
        cache=InMemoryLlmCache(),
        pricing=load_pricing(),
        mode="live",
        max_retries=2,
        base_backoff_s=1.0,
        max_backoff_s=60.0,
        sleep_fn=fake_sleep,
        repair_retries=1,
    )

    resp = client.complete(
        [{"role": "user", "content": "Extract EPS"}],
        model=_GROQ_MODEL,
        schema=_AnswerSchema,
        temperature=0.0,
    )

    assert resp.parsed == _AnswerSchema(metric="eps", value=7, confidence=1.0, citations=[])
    assert resp.repair_attempts == 1
    assert len(call_timestamps) == 4
    # Call 0 (1000.0) -> 429 Retry-After 10s -> pacing extends gap after 1001.5 to >= 65.0s.
    assert call_timestamps[1] - (call_timestamps[0] + 1.5) >= 65.0
    # Call 1 (1066.5) -> malformed JSON -> repair call waits >= 65.0s (1133.0).
    assert call_timestamps[2] - (call_timestamps[1] + 1.5) >= 65.0
    # Call 2 (1133.0) -> 429 Retry-After 80s (> 65s) -> waits full 80s (1214.5).
    assert call_timestamps[3] - (call_timestamps[2] + 1.5) >= 80.0

    # Verify per-request total_tokens is logged cleanly for 8,000 TPM monitoring.
    log_records = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    complete_logs = [rec for rec in log_records if rec.get("event") == "llm_complete"]
    assert len(complete_logs) == 2
    assert complete_logs[0]["total_tokens"] == 3800
    assert complete_logs[1]["total_tokens"] == 4340
    assert complete_logs[1]["total_tokens"] < 8000
