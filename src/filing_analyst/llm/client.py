"""Provider-agnostic LLM client with cache, retries, usage/cost, and schema repair."""

import json
import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Protocol, TypedDict

from pydantic import BaseModel, ValidationError

from filing_analyst.llm.cache import CacheEntry, LlmCacheBackend, compute_cache_key
from filing_analyst.llm.pricing import PricingTable, load_pricing
from filing_analyst.logging import get_logger

LLMMode = Literal["live", "replay", "record"]

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


class LLMMessage(TypedDict):
    """Single chat message passed to an LLM provider."""

    role: Literal["system", "user", "assistant"]
    content: str | list[dict[str, Any]]


@dataclass(frozen=True)
class TokenUsage:
    """Token counts reported by a provider or accumulated across retries."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        in_tok = (
            None
            if self.input_tokens is None or other.input_tokens is None
            else self.input_tokens + other.input_tokens
        )
        out_tok = (
            None
            if self.output_tokens is None or other.output_tokens is None
            else self.output_tokens + other.output_tokens
        )
        return TokenUsage(
            input_tokens=in_tok,
            output_tokens=out_tok,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=(
                self.cache_creation_input_tokens + other.cache_creation_input_tokens
            ),
        )


@dataclass
class ProviderResult:
    """Raw normalized response returned by an ``LLMProvider`` implementation."""

    text: str
    model: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    stop_reason: str | None = None
    provider_message_id: str | None = None
    raw_content: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class LLMResponse[TModel: BaseModel]:
    """Response returned to callers from ``LLMClient.complete``."""

    text: str
    model: str
    usage: TokenUsage
    cost_usd: Decimal | None
    cached: bool
    cache_key: str | None
    parsed: TModel | None = None
    repair_attempts: int = 0
    stop_reason: str | None = None


class LLMClientError(Exception):
    """Base error raised by the LLM client."""


class ProviderError(LLMClientError):
    """Non-retryable provider failure."""


class TransientProviderError(LLMClientError):
    """Retryable transient provider error (429, timeout, 5xx, connection)."""

    def __init__(self, message: str, *, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ReplayCacheMissError(LLMClientError):
    """Raised in ``replay`` mode when no cached response exists for the request."""


class StructuredOutputError(LLMClientError):
    """Raised when structured output fails Pydantic validation after repair retry."""


class LLMProvider(Protocol):
    """Protocol implemented by all model providers."""

    provider_name: str

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        """Run one completion request against the backing model provider."""


def _strip_json_fences(raw_text: str) -> str:
    match = _JSON_FENCE_RE.match(raw_text)
    if match:
        return match.group(1).strip()
    return raw_text.strip()


def _parse_schema[TModel: BaseModel](raw_text: str, schema: type[TModel]) -> TModel:
    cleaned = _strip_json_fences(raw_text)
    return schema.model_validate_json(cleaned)


def _add_costs(a: Decimal | None, b: Decimal | None) -> Decimal | None:
    if a is None or b is None:
        return None
    return a + b


def _build_request_payload(
    *,
    provider_name: str,
    model: str,
    messages: Sequence[LLMMessage],
    schema: type[BaseModel] | None,
    tools: Sequence[dict[str, Any]] | None,
    temperature: float,
    max_tokens: int,
) -> dict[str, Any]:
    return {
        "provider": provider_name,
        "model": model,
        "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
        "schema": schema.model_json_schema() if schema is not None else None,
        "tools": list(tools) if tools is not None else None,
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
    }


class LLMClient:
    """Unified LLM gateway with canonical caching, replay/record modes, retries, and repair."""

    def __init__(
        self,
        provider: LLMProvider | None,
        *,
        cache: LlmCacheBackend | None = None,
        pricing: PricingTable | None = None,
        mode: LLMMode = "live",
        provider_name: str | None = None,
        max_retries: int = 2,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 60.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        default_max_tokens: int = 4096,
        repair_retries: int = 1,
    ) -> None:
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries}")
        if base_backoff_s < 0.0:
            raise ValueError(f"base_backoff_s must be >= 0.0, got {base_backoff_s}")
        if max_backoff_s < 0.0:
            raise ValueError(f"max_backoff_s must be >= 0.0, got {max_backoff_s}")
        if repair_retries < 0:
            raise ValueError(f"repair_retries must be >= 0, got {repair_retries}")
        self._provider = provider
        self._cache = cache
        self._pricing = pricing if pricing is not None else load_pricing()
        self._mode: LLMMode = mode
        self._provider_name = (
            provider_name
            if provider_name is not None
            else (provider.provider_name if provider is not None else "groq")
        )
        self._max_retries = max_retries
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s
        self._sleep = sleep_fn
        self._default_max_tokens = default_max_tokens
        self._default_repair_retries = repair_retries
        self._logger = get_logger("filing_analyst.llm")

    def _call_with_backoff(
        self,
        *,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None,
        tools: Sequence[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> ProviderResult:
        if self._provider is None:
            raise ProviderError("No LLM provider configured for non-replay execution.")

        attempt = 0
        while True:
            try:
                return self._provider.complete(
                    messages=messages,
                    model=model,
                    schema=schema,
                    tools=tools,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            except TransientProviderError as exc:
                if attempt >= self._max_retries:
                    attempts = attempt + 1
                    self._logger.error(
                        "llm_retries_exhausted",
                        model=model,
                        mode=self._mode,
                        attempts=attempts,
                        max_retries=self._max_retries,
                        retry_after_s=exc.retry_after_s,
                        error=str(exc),
                    )
                    raise TransientProviderError(
                        f"{exc} (retries exhausted after {attempts} attempt(s), "
                        f"max_retries={self._max_retries})",
                        retry_after_s=exc.retry_after_s,
                    ) from exc
                raw_backoff = self._base_backoff_s * (2**attempt) + random.uniform(0.0, 0.25)  # noqa: S311
                bounded_backoff = (
                    min(self._max_backoff_s, raw_backoff)
                    if self._max_backoff_s > 0.0
                    else raw_backoff
                )
                delay = (
                    max(bounded_backoff, exc.retry_after_s)
                    if exc.retry_after_s is not None
                    else bounded_backoff
                )
                self._logger.warning(
                    "llm_transient_retry",
                    model=model,
                    attempt=attempt + 1,
                    delay_s=round(delay, 3),
                    retry_after_s=exc.retry_after_s,
                    error=str(exc),
                )
                self._sleep(delay)
                attempt += 1

    def _response_from_cache(self, cached_entry: CacheEntry, cache_key: str) -> LLMResponse[Any]:
        usage = TokenUsage(
            input_tokens=cached_entry.input_tokens,
            output_tokens=cached_entry.output_tokens,
            cache_read_input_tokens=int(
                cached_entry.response_json.get("cache_read_input_tokens", 0) or 0
            ),
            cache_creation_input_tokens=int(
                cached_entry.response_json.get("cache_creation_input_tokens", 0) or 0
            ),
        )
        cost = self._pricing.compute_cost_usd(
            cached_entry.model,
            usage.input_tokens,
            usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            cache_creation_input_tokens=usage.cache_creation_input_tokens,
        )
        self._logger.info(
            "llm_complete",
            model=cached_entry.model,
            mode=self._mode,
            cached=True,
            cache_key=cache_key,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_input_tokens=usage.cache_read_input_tokens,
            total_tokens=usage.total_tokens,
            cost_usd=str(cost) if cost is not None else None,
        )
        return LLMResponse(
            text=str(cached_entry.response_json.get("text", "")),
            model=cached_entry.model,
            usage=usage,
            cost_usd=cost,
            cached=True,
            cache_key=cache_key,
            stop_reason=cached_entry.response_json.get("stop_reason"),
        )

    def _execute_single(
        self,
        *,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None,
        tools: Sequence[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse[Any]:
        provider_name = self._provider_name
        cacheable = float(temperature) == 0.0 and self._cache is not None
        request_payload = _build_request_payload(
            provider_name=provider_name,
            model=model,
            messages=messages,
            schema=schema,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        cache_key = compute_cache_key(request_payload) if float(temperature) == 0.0 else None

        if self._mode == "replay":
            if self._cache is None or cache_key is None:
                raise ReplayCacheMissError(
                    "Replay mode requires a cache backend and temperature == 0."
                )
            cached_entry = self._cache.get(cache_key)
            if cached_entry is None:
                raise ReplayCacheMissError(f"Cache miss in replay mode for key {cache_key}")
            return self._response_from_cache(cached_entry, cache_key)

        if self._mode == "live" and cacheable and cache_key is not None and self._cache is not None:
            cached_entry = self._cache.get(cache_key)
            if cached_entry is not None:
                return self._response_from_cache(cached_entry, cache_key)

        result = self._call_with_backoff(
            messages=messages,
            model=model,
            schema=schema,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        cost = self._pricing.compute_cost_usd(
            result.model,
            result.usage.input_tokens,
            result.usage.output_tokens,
            cache_read_input_tokens=result.usage.cache_read_input_tokens,
            cache_creation_input_tokens=result.usage.cache_creation_input_tokens,
        )

        if cacheable and cache_key is not None and self._cache is not None:
            self._cache.put(
                CacheEntry(
                    cache_key=cache_key,
                    provider=provider_name,
                    model=result.model,
                    request_json=request_payload,
                    response_json={
                        "text": result.text,
                        "stop_reason": result.stop_reason,
                        "provider_message_id": result.provider_message_id,
                        "raw_content": result.raw_content,
                        "cache_read_input_tokens": result.usage.cache_read_input_tokens,
                        "cache_creation_input_tokens": result.usage.cache_creation_input_tokens,
                    },
                    input_tokens=result.usage.input_tokens,
                    output_tokens=result.usage.output_tokens,
                    cost_usd=cost,
                )
            )

        self._logger.info(
            "llm_complete",
            model=result.model,
            mode=self._mode,
            cached=False,
            cache_key=cache_key,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            cache_read_input_tokens=result.usage.cache_read_input_tokens,
            total_tokens=result.usage.total_tokens,
            cost_usd=str(cost) if cost is not None else None,
        )
        return LLMResponse(
            text=result.text,
            model=result.model,
            usage=result.usage,
            cost_usd=cost,
            cached=False,
            cache_key=cache_key,
            stop_reason=result.stop_reason,
        )

    def complete[TModel: BaseModel](
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[TModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        *,
        max_tokens: int | None = None,
        repair_retries: int | None = None,
    ) -> LLMResponse[TModel]:
        """Execute an LLM completion with optional Pydantic schema validation & repair."""
        effective_max_tokens = max_tokens or self._default_max_tokens
        effective_repair_retries = (
            self._default_repair_retries if repair_retries is None else repair_retries
        )
        first = self._execute_single(
            messages=messages,
            model=model,
            schema=schema,
            tools=tools,
            temperature=temperature,
            max_tokens=effective_max_tokens,
        )
        if schema is None:
            return first

        try:
            parsed = _parse_schema(first.text, schema)
            first.parsed = parsed
            return first
        except (ValidationError, json.JSONDecodeError, ValueError) as first_err:
            if effective_repair_retries < 1:
                raise StructuredOutputError(
                    f"Response failed schema {schema.__name__} validation: {first_err}"
                ) from first_err

            repair_prompt = (
                f"Your previous JSON output failed validation for {schema.__name__}.\n"
                f"Error: {first_err}\n"
                "Return ONLY valid JSON matching this schema:\n"
                f"{json.dumps(schema.model_json_schema(), sort_keys=True)}"
            )
            repair_messages: list[LLMMessage] = [
                *messages,
                {"role": "assistant", "content": first.text},
                {"role": "user", "content": repair_prompt},
            ]
            repaired = self._execute_single(
                messages=repair_messages,
                model=model,
                schema=schema,
                tools=tools,
                temperature=temperature,
                max_tokens=effective_max_tokens,
            )
            total_usage = first.usage + repaired.usage
            total_cost = _add_costs(first.cost_usd, repaired.cost_usd)

            try:
                parsed = _parse_schema(repaired.text, schema)
            except (ValidationError, json.JSONDecodeError, ValueError) as repair_err:
                raise StructuredOutputError(
                    f"Response failed schema {schema.__name__} after repair: {repair_err}"
                ) from repair_err

            return LLMResponse(
                text=repaired.text,
                model=repaired.model,
                usage=total_usage,
                cost_usd=total_cost,
                cached=first.cached and repaired.cached,
                cache_key=repaired.cache_key,
                parsed=parsed,
                repair_attempts=1,
                stop_reason=repaired.stop_reason,
            )
