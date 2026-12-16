"""Anthropic provider implementation behind the LLMProvider protocol."""

from collections.abc import Sequence
from typing import Any

import anthropic
from pydantic import BaseModel

from filing_analyst.llm.client import (
    LLMMessage,
    ProviderError,
    ProviderResult,
    TokenUsage,
    TransientProviderError,
)
from filing_analyst.settings import get_settings


def _split_system_and_messages(
    messages: Sequence[LLMMessage],
) -> tuple[str | None, list[dict[str, Any]]]:
    system_parts: list[str] = []
    chat_messages: list[dict[str, Any]] = []
    for msg in messages:
        if msg["role"] == "system":
            content = msg["content"]
            if isinstance(content, str):
                system_parts.append(content)
            else:
                system_parts.append(str(content))
        else:
            chat_messages.append({"role": msg["role"], "content": msg["content"]})
    system_prompt = "\n\n".join(part for part in system_parts if part) or None
    return system_prompt, chat_messages


class AnthropicProvider:
    """Adapter around ``anthropic.Anthropic.messages.create``."""

    provider_name = "anthropic"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: anthropic.Anthropic | None = None,
        default_max_tokens: int = 4096,
    ) -> None:
        if client is not None:
            self._client = client
        else:
            resolved_key = api_key
            if resolved_key is None:
                settings = get_settings()
                if settings.anthropic_api_key is not None:
                    resolved_key = settings.anthropic_api_key.get_secret_value()
            if not resolved_key:
                raise ProviderError(
                    "ANTHROPIC_API_KEY is not configured; set it in .env or pass api_key."
                )
            self._client = anthropic.Anthropic(api_key=resolved_key)
        self._default_max_tokens = default_max_tokens

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        """Execute a single Anthropic Messages API call."""
        # anthropic==2.21.0 MessageCreateParams omits temperature; kept for protocol.
        _ = temperature
        system_prompt, chat_messages = _split_system_and_messages(messages)

        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens or self._default_max_tokens,
            "messages": chat_messages,
        }
        if system_prompt is not None:
            kwargs["system"] = system_prompt
        if tools is not None:
            kwargs["tools"] = list(tools)
        if schema is not None:
            kwargs["output_config"] = {
                "format": {
                    "type": "json_schema",
                    "schema": anthropic.transform_schema(schema),
                }
            }

        try:
            message = self._client.messages.create(**kwargs)
        except (
            anthropic.RateLimitError,
            anthropic.APIConnectionError,
            anthropic.APITimeoutError,
            anthropic.InternalServerError,
            anthropic.OverloadedError,
            anthropic.ServiceUnavailableError,
            anthropic.GatewayTimeoutError,
            anthropic.RetryableError,
        ) as exc:
            raise TransientProviderError(
                f"Anthropic transient error: {type(exc).__name__}"
            ) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code == 429 or exc.status_code >= 500:
                raise TransientProviderError(f"Anthropic transient HTTP {exc.status_code}") from exc
            raise ProviderError(f"Anthropic API error HTTP {exc.status_code}") from exc
        except anthropic.AnthropicError as exc:
            raise ProviderError(f"Anthropic SDK error: {type(exc).__name__}") from exc

        text_parts: list[str] = []
        raw_content: list[dict[str, Any]] = []
        for block in message.content:
            if hasattr(block, "model_dump"):
                raw_content.append(block.model_dump(mode="json"))
            if getattr(block, "type", None) == "text":
                text_parts.append(str(getattr(block, "text", "")))

        usage_obj = message.usage
        usage = TokenUsage(
            input_tokens=getattr(usage_obj, "input_tokens", None),
            output_tokens=getattr(usage_obj, "output_tokens", None),
            cache_read_input_tokens=int(getattr(usage_obj, "cache_read_input_tokens", 0) or 0),
            cache_creation_input_tokens=int(
                getattr(usage_obj, "cache_creation_input_tokens", 0) or 0
            ),
        )

        return ProviderResult(
            text="".join(text_parts),
            model=getattr(message, "model", model),
            usage=usage,
            stop_reason=getattr(message, "stop_reason", None),
            provider_message_id=getattr(message, "id", None),
            raw_content=raw_content,
        )
