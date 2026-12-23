"""Integration tests for MySQL-backed LLM caching, usage, cost, and error handling."""

from collections.abc import Iterator, Sequence
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from filing_analyst.db.session import create_db_engine, create_session_factory
from filing_analyst.llm.cache import MySqlLlmCache
from filing_analyst.llm.client import (
    LLMClient,
    LLMMessage,
    ProviderError,
    ProviderResult,
    ReplayCacheMissError,
    TokenUsage,
    TransientProviderError,
)
from filing_analyst.llm.pricing import load_pricing


class _AnswerPayload(BaseModel):
    answer: int


class _SequencedFakeProvider:
    provider_name = "groq"

    def __init__(self, outcomes: Sequence[ProviderResult | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        _ = (messages, model, schema, tools, temperature, max_tokens)
        self.calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture(scope="module")
def mysql_factory() -> Iterator[tuple[Engine, sessionmaker[Session]]]:
    engine = create_db_engine()
    factory = create_session_factory(engine)
    try:
        yield engine, factory
    finally:
        engine.dispose()


def _delete_cache_keys(factory: sessionmaker[Session], keys: Sequence[str | None]) -> None:
    non_null = [k for k in keys if k is not None]
    if not non_null:
        return
    with factory() as session:
        for key in non_null:
            session.execute(text("DELETE FROM `llm_cache` WHERE `cache_key` = :k"), {"k": key})
        session.commit()


@pytest.mark.integration
def test_mysql_live_cache_hit_usage_and_cost(
    mysql_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, factory = mysql_factory
    cache = MySqlLlmCache(factory)
    pricing = load_pricing()
    msgs: list[LLMMessage] = [{"role": "user", "content": f"Live cache hit {uuid4()}"}]
    keys_to_clean: list[str | None] = []

    try:
        provider = _SequencedFakeProvider(
            [
                ProviderResult(
                    text="Cached MySQL answer",
                    model="openai/gpt-oss-120b",
                    usage=TokenUsage(
                        input_tokens=1000,
                        output_tokens=100,
                        cache_read_input_tokens=500,
                        cache_creation_input_tokens=0,
                    ),
                    stop_reason="stop",
                )
            ]
        )
        client = LLMClient(provider, cache=cache, pricing=pricing, mode="live")

        first = client.complete(msgs, model="openai/gpt-oss-120b", temperature=0)
        keys_to_clean.append(first.cache_key)
        assert first.cached is False
        assert provider.calls == 1
        assert first.usage.total_tokens == 1100
        # 1000 * $0.33/M + 100 * $0.71/M + 500 * $0.17/M = $0.000486
        assert first.cost_usd == Decimal("0.000486")

        second = client.complete(msgs, model="openai/gpt-oss-120b", temperature=0)
        assert second.cached is True
        assert provider.calls == 1
        assert second.text == "Cached MySQL answer"
        assert second.usage == first.usage
        assert second.cost_usd == Decimal("0.000486")

        with factory() as session:
            row = session.execute(
                text(
                    "SELECT `input_tokens`, `output_tokens`, `cost_usd`, `hit_count` "
                    "FROM `llm_cache` WHERE `cache_key` = :k"
                ),
                {"k": first.cache_key},
            ).one()
            assert row == (1000, 100, Decimal("0.000486"), 1)
    finally:
        _delete_cache_keys(factory, keys_to_clean)


@pytest.mark.integration
def test_mysql_record_replay_missing_price_and_replay_miss(
    mysql_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, factory = mysql_factory
    cache = MySqlLlmCache(factory)
    pricing = load_pricing()
    msgs: list[LLMMessage] = [{"role": "user", "content": f"Unknown price {uuid4()}"}]
    keys_to_clean: list[str | None] = []

    try:
        provider = _SequencedFakeProvider(
            [
                ProviderResult(
                    text="Unpriced reply",
                    model="unlisted-model-v1",
                    usage=TokenUsage(input_tokens=250, output_tokens=50),
                )
            ]
        )
        recorder = LLMClient(provider, cache=cache, pricing=pricing, mode="record")
        recorded = recorder.complete(msgs, model="unlisted-model-v1", temperature=0)
        keys_to_clean.append(recorded.cache_key)
        assert recorded.cost_usd is None

        replayer = LLMClient(None, cache=cache, pricing=pricing, mode="replay")
        replayed = replayer.complete(msgs, model="unlisted-model-v1", temperature=0)
        assert replayed.cached is True
        assert replayed.text == "Unpriced reply"
        assert replayed.cost_usd is None

        with pytest.raises(ReplayCacheMissError):
            replayer.complete(
                [{"role": "user", "content": f"Never recorded {uuid4()}"}],
                model="openai/gpt-oss-120b",
            )
    finally:
        _delete_cache_keys(factory, keys_to_clean)


@pytest.mark.integration
def test_mysql_temp_nonzero_and_errors_do_not_poison_cache(
    mysql_factory: tuple[Engine, sessionmaker[Session]],
) -> None:
    _, factory = mysql_factory
    cache = MySqlLlmCache(factory)
    pricing = load_pricing()
    prompt_temp = f"Temp nonzero {uuid4()}"
    prompt_err = f"Error case {uuid4()}"
    keys_to_clean: list[str | None] = []

    try:
        temp_provider = _SequencedFakeProvider(
            [
                ProviderResult(text="sample-1", model="openai/gpt-oss-120b"),
                ProviderResult(text="sample-2", model="openai/gpt-oss-120b"),
            ]
        )
        client = LLMClient(temp_provider, cache=cache, pricing=pricing, mode="live")
        r1 = client.complete(
            [{"role": "user", "content": prompt_temp}],
            model="openai/gpt-oss-120b",
            temperature=0.3,
        )
        r2 = client.complete(
            [{"role": "user", "content": prompt_temp}],
            model="openai/gpt-oss-120b",
            temperature=0.3,
        )
        assert r1.cache_key is None
        assert r2.cache_key is None
        assert temp_provider.calls == 2

        err_provider = _SequencedFakeProvider(
            [
                TransientProviderError("temporary outage"),
                ProviderResult(
                    text='{"answer": 99}',
                    model="openai/gpt-oss-120b",
                    usage=TokenUsage(input_tokens=100, output_tokens=10),
                ),
            ]
        )
        sleeps: list[float] = []
        retry_client = LLMClient(
            err_provider,
            cache=cache,
            pricing=pricing,
            mode="live",
            max_retries=1,
            base_backoff_s=0.01,
            sleep_fn=sleeps.append,
        )
        ok = retry_client.complete(
            [{"role": "user", "content": prompt_err}],
            model="openai/gpt-oss-120b",
            schema=_AnswerPayload,
            temperature=0,
        )
        keys_to_clean.append(ok.cache_key)
        assert ok.parsed == _AnswerPayload(answer=99)
        assert len(sleeps) == 1

        fatal_provider = _SequencedFakeProvider([ProviderError("400 bad request")])
        fatal_client = LLMClient(fatal_provider, cache=cache, pricing=pricing, mode="live")
        fatal_msgs: list[LLMMessage] = [{"role": "user", "content": f"Fatal {uuid4()}"}]
        with pytest.raises(ProviderError):
            fatal_client.complete(fatal_msgs, model="openai/gpt-oss-120b", temperature=0)

        replayer = LLMClient(None, cache=cache, pricing=pricing, mode="replay")
        with pytest.raises(ReplayCacheMissError):
            replayer.complete(fatal_msgs, model="openai/gpt-oss-120b", temperature=0)
    finally:
        _delete_cache_keys(factory, keys_to_clean)
