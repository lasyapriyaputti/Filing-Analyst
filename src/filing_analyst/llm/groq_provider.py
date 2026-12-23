"""Groq provider implementation behind the LLMProvider protocol."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import groq
from groq.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel

from filing_analyst.llm.client import (
    LLMMessage,
    ProviderError,
    ProviderResult,
    TokenUsage,
    TransientProviderError,
)
from filing_analyst.settings import get_settings


def _normalize_message_content(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        else:
            block_type = type(block).__name__
            raise ProviderError(
                f"Unsupported non-text message content block for GroqProvider: {block_type}"
            )
    return "".join(parts)


def _to_groq_messages(messages: Sequence[LLMMessage]) -> list[ChatCompletionMessageParam]:
    converted: list[dict[str, Any]] = []
    for msg in messages:
        role = msg["role"]
        if role not in ("system", "user", "assistant"):
            raise ProviderError(f"Unsupported message role for GroqProvider: {role!r}")
        converted.append(
            {
                "role": role,
                "content": _normalize_message_content(msg["content"]),
            }
        )
    return converted  # type: ignore[return-value]


def _enforce_strict_schema_node(node: Any) -> Any:
    """Normalize a JSON Schema node for Groq ``json_schema`` strict mode."""
    if isinstance(node, list):
        return [_enforce_strict_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        # Strict JSON Schema rejects sibling keywords (e.g. default/description) next to $ref.
        return {"$ref": node["$ref"]}

    out: dict[str, Any] = {}
    for key, val in node.items():
        if key in ("$defs", "definitions", "properties") and isinstance(val, dict):
            out[key] = {k: _enforce_strict_schema_node(v) for k, v in val.items()}
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(val, list):
            out[key] = [_enforce_strict_schema_node(v) for v in val]
        elif key == "items" or (key == "additionalProperties" and isinstance(val, dict)):
            out[key] = _enforce_strict_schema_node(val)
        else:
            out[key] = val

    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties")
        if isinstance(props, dict):
            out["required"] = list(props.keys())
        out["additionalProperties"] = False

    return out


def build_groq_json_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """Convert a Pydantic ``BaseModel`` into Groq strict ``response_format`` payload."""
    raw_schema = schema.model_json_schema()
    strict_schema = _enforce_strict_schema_node(raw_schema)
    schema_name = schema.__name__[:64] or "structured_output"
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_name,
            "strict": True,
            "schema": strict_schema,
        },
    }


def _parse_retry_after_seconds(headers: Mapping[str, str] | None) -> float | None:
    if not headers:
        return None
    raw_val: str | None = None
    for k, v in headers.items():
        if k.lower() == "retry-after":
            raw_val = v
            break
    if not raw_val:
        return None
    cleaned = raw_val.strip()
    try:
        seconds = float(cleaned)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


class GroqProvider:
    """Adapter around ``groq.Groq.chat.completions.create``."""

    provider_name = "groq"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: groq.Groq | None = None,
        default_max_tokens: int = 4096,
        min_request_interval_s: float = 0.0,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if min_request_interval_s < 0.0:
            raise ValueError(f"min_request_interval_s must be >= 0.0, got {min_request_interval_s}")
        if client is not None:
            self._client = client
        else:
            resolved_key = api_key
            if resolved_key is None:
                settings = get_settings()
                if settings.groq_api_key is not None:
                    resolved_key = settings.groq_api_key.get_secret_value()
            if not resolved_key:
                raise ProviderError(
                    "GROQ_API_KEY is not configured; set it in .env or pass api_key."
                )
            # Disable SDK-level retries so LLMClient handles backoff and Retry-After consistently.
            self._client = groq.Groq(api_key=resolved_key, max_retries=0)
        self._default_max_tokens = default_max_tokens
        self._min_request_interval_s = float(min_request_interval_s)
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._pacing_lock = threading.Lock()
        self._last_request_at: float | None = None

    def _wait_for_pacing_slot(self) -> None:
        """Enforce ``min_request_interval_s`` spacing between live Groq API calls."""
        if self._min_request_interval_s <= 0.0:
            return
        with self._pacing_lock:
            now = self._clock_fn()
            if self._last_request_at is not None:
                while True:
                    elapsed = now - self._last_request_at
                    remaining = self._min_request_interval_s - elapsed
                    if remaining <= 0.0:
                        break
                    self._sleep_fn(remaining)
                    new_now = self._clock_fn()
                    if new_now <= now:
                        # Avoid spinning if a custom test clock did not advance during sleep.
                        now = new_now
                        break
                    now = new_now
            self._last_request_at = now

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        """Execute a single Groq Chat Completions API call."""
        if tools:
            raise ProviderError(
                "Tool calling is not supported by GroqProvider in the current pipeline."
            )

        groq_messages = _to_groq_messages(messages)
        resolved_max_tokens = max_tokens or self._default_max_tokens
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": groq_messages,
            "temperature": float(temperature),
            "max_completion_tokens": int(resolved_max_tokens),
        }
        if schema is not None:
            kwargs["response_format"] = build_groq_json_schema(schema)

        self._wait_for_pacing_slot()
        try:
            completion = self._client.chat.completions.create(**kwargs)
        except groq.RateLimitError as exc:
            headers = getattr(getattr(exc, "response", None), "headers", None)
            retry_after = _parse_retry_after_seconds(headers)
            raise TransientProviderError(
                "Groq transient error: RateLimitError (HTTP 429)",
                retry_after_s=retry_after,
            ) from exc
        except (
            groq.APIConnectionError,
            groq.APITimeoutError,
            groq.InternalServerError,
        ) as exc:
            raise TransientProviderError(f"Groq transient error: {type(exc).__name__}") from exc
        except groq.APIStatusError as exc:
            status_code = getattr(exc, "status_code", 0)
            headers = getattr(getattr(exc, "response", None), "headers", None)
            if status_code == 429 or status_code >= 500:
                retry_after = _parse_retry_after_seconds(headers)
                raise TransientProviderError(
                    f"Groq transient HTTP {status_code}",
                    retry_after_s=retry_after,
                ) from exc
            if status_code == 400:
                raise ProviderError(
                    f"Groq invalid request HTTP 400 (model={model!r}): "
                    "verify model support, schema compatibility, and parameters."
                ) from exc
            if status_code in (401, 403):
                raise ProviderError(f"Groq authentication error HTTP {status_code}") from exc
            raise ProviderError(f"Groq API error HTTP {status_code}") from exc
        except groq.GroqError as exc:
            raise ProviderError(f"Groq SDK error: {type(exc).__name__}") from exc
        finally:
            if self._min_request_interval_s > 0.0:
                with self._pacing_lock:
                    self._last_request_at = self._clock_fn()

        choices = getattr(completion, "choices", None) or []
        if not choices:
            raise ProviderError("Groq returned empty choices list.")
        first_choice = choices[0]
        msg_obj = getattr(first_choice, "message", None)
        raw_text = getattr(msg_obj, "content", None)
        finish_reason = getattr(first_choice, "finish_reason", None)
        if raw_text is None:
            raise ProviderError(
                f"Groq returned null message content (finish_reason={finish_reason!r})."
            )

        raw_content: list[dict[str, Any]] = []
        if msg_obj is not None and hasattr(msg_obj, "model_dump"):
            dumped = msg_obj.model_dump(mode="json")
            if isinstance(dumped, dict):
                raw_content.append(dumped)

        usage_obj = getattr(completion, "usage", None)
        prompt_tokens = _safe_int(getattr(usage_obj, "prompt_tokens", None))
        completion_tokens = _safe_int(getattr(usage_obj, "completion_tokens", None))
        prompt_details = getattr(usage_obj, "prompt_tokens_details", None)
        cached_tokens = _safe_int(getattr(prompt_details, "cached_tokens", None)) or 0

        # Groq prompt_tokens includes cached_tokens; split so PricingTable avoids double-counting.
        uncached_input = (
            max(0, prompt_tokens - cached_tokens) if prompt_tokens is not None else None
        )
        usage = TokenUsage(
            input_tokens=uncached_input,
            output_tokens=completion_tokens,
            cache_read_input_tokens=cached_tokens,
            cache_creation_input_tokens=0,
        )

        return ProviderResult(
            text=str(raw_text),
            model=str(getattr(completion, "model", model) or model),
            usage=usage,
            stop_reason=str(finish_reason) if finish_reason is not None else None,
            provider_message_id=getattr(completion, "id", None),
            raw_content=raw_content,
        )


def create_llm_provider(
    provider_name: str = "groq",
    *,
    api_key: str | None = None,
    default_max_tokens: int = 4096,
    min_request_interval_s: float = 0.0,
) -> GroqProvider:
    """Instantiate the configured external LLM provider (Groq-only)."""
    normalized = provider_name.strip().lower()
    if normalized != "groq":
        raise ProviderError(
            f"Unsupported LLM provider {provider_name!r}; "
            "Groq ('groq') is the sole supported provider."
        )
    return GroqProvider(
        api_key=api_key,
        default_max_tokens=default_max_tokens,
        min_request_interval_s=min_request_interval_s,
    )
