"""Canonical-JSON request hashing and cache backends for LLM calls."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy.orm import Session, sessionmaker

from filing_analyst.db.models import LlmCache
from filing_analyst.db.repositories.llm_cache import LlmCacheRepository
from filing_analyst.db.session import session_scope


def canonical_json(payload: Any) -> str:
    """Serialize ``payload`` deterministically for SHA-256 cache key hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_cache_key(request_payload: Mapping[str, Any]) -> str:
    """Return the lowercase SHA-256 hex digest of canonical JSON ``request_payload``."""
    encoded = canonical_json(request_payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class CacheEntry:
    """Provider-neutral cached LLM request/response record."""

    cache_key: str
    provider: str
    model: str
    request_json: dict[str, Any]
    response_json: dict[str, Any]
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    hit_count: int = 0


class LlmCacheBackend(Protocol):
    """Persistence interface for cached LLM calls."""

    def get(self, cache_key: str) -> CacheEntry | None:
        """Fetch an entry by cache_key and record a hit if found."""

    def put(self, entry: CacheEntry) -> None:
        """Persist or update a cache entry."""


class InMemoryLlmCache:
    """In-memory LLM cache backend for fast deterministic unit tests."""

    def __init__(self) -> None:
        self._entries: dict[str, CacheEntry] = {}

    def get(self, cache_key: str) -> CacheEntry | None:
        entry = self._entries.get(cache_key.lower())
        if entry is None:
            return None
        entry.hit_count += 1
        return entry

    def put(self, entry: CacheEntry) -> None:
        key = entry.cache_key.lower()
        self._entries[key] = CacheEntry(
            cache_key=key,
            provider=entry.provider,
            model=entry.model,
            request_json=dict(entry.request_json),
            response_json=dict(entry.response_json),
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cost_usd=entry.cost_usd,
            hit_count=entry.hit_count,
        )

    def __len__(self) -> int:
        return len(self._entries)


class MySqlLlmCache:
    """MySQL-backed LLM cache using the ``llm_cache`` table."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def get(self, cache_key: str) -> CacheEntry | None:
        with session_scope(self._session_factory) as session:
            repo = LlmCacheRepository(session)
            row = repo.get_and_increment_hit(cache_key)
            if row is None:
                return None
            return CacheEntry(
                cache_key=row.cache_key,
                provider=row.provider,
                model=row.model,
                request_json=dict(row.request_json),
                response_json=dict(row.response_json),
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cost_usd=row.cost_usd,
                hit_count=row.hit_count,
            )

    def put(self, entry: CacheEntry) -> None:
        with session_scope(self._session_factory) as session:
            repo = LlmCacheRepository(session)
            repo.put(
                LlmCache(
                    cache_key=entry.cache_key.lower(),
                    provider=entry.provider,
                    model=entry.model,
                    request_json=dict(entry.request_json),
                    response_json=dict(entry.response_json),
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    cost_usd=entry.cost_usd,
                    hit_count=entry.hit_count,
                )
            )
