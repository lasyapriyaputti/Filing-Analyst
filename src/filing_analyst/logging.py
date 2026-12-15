"""Structured JSON logging with request_id context and secret redaction."""

import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

import structlog
from pydantic import BaseModel, SecretStr
from structlog.types import EventDict, WrappedLogger

REDACTED = "[REDACTED]"

_REQUEST_ID_CTX: ContextVar[str | None] = ContextVar("request_id", default=None)

_SECRET_KEY_RE = re.compile(
    r"(^|.*_)(key|secret|password|passwd|token|credential)$|^authorization$|^x-api-key$",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-~+/=]+")
_ANTHROPIC_KEY_RE = re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{8,}\b")
_URL_CRED_RE = re.compile(r"(://[^:/@\s]+):([^@\s]+)@")


def get_request_id() -> str | None:
    """Return the active request_id from context, if any."""
    return _REQUEST_ID_CTX.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    """Set request_id in the current context and return its reset token."""
    return _REQUEST_ID_CTX.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore request_id to its previous context value."""
    _REQUEST_ID_CTX.reset(token)


@contextmanager
def request_id_context(request_id: str | None) -> Iterator[None]:
    """Temporarily bind request_id into the logging context."""
    token = set_request_id(request_id)
    try:
        yield
    finally:
        reset_request_id(token)


def _scrub_string(value: str) -> str:
    value = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
    value = _ANTHROPIC_KEY_RE.sub(REDACTED, value)
    value = _URL_CRED_RE.sub(rf"\1:{REDACTED}@", value)
    return value


def _redact_value(value: Any, key_name: str | None = None) -> Any:
    if key_name is not None and _SECRET_KEY_RE.match(key_name):
        return REDACTED if value is not None else None

    if isinstance(value, SecretStr):
        return REDACTED

    if isinstance(value, BaseModel):
        return {k: _redact_value(v, key_name=k) for k, v in value.model_dump().items()}

    if isinstance(value, Mapping):
        return {k: _redact_value(v, key_name=str(k)) for k, v in value.items()}

    if isinstance(value, list):
        return [_redact_value(item) for item in value]

    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)

    if isinstance(value, Path | Decimal):
        return str(value)

    if isinstance(value, str):
        return _scrub_string(value)

    return value


def _inject_request_id(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    req_id = get_request_id()
    if req_id is not None and "request_id" not in event_dict:
        event_dict["request_id"] = req_id
    return event_dict


def _redact_event_dict(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    return {k: _redact_value(v, key_name=k) for k, v in event_dict.items()}


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    """Configure structlog and stdlib logging to emit single-line redacted JSON."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    target_stream = stream if stream is not None else sys.stdout

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        _inject_request_id,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_event_dict,
    ]

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = logging.StreamHandler(target_stream)
    handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(numeric_level)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a structlog bound logger."""
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
