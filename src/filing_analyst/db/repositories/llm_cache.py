"""Repository for persistent LLM cache rows in MySQL 8.4."""

from sqlalchemy import select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.orm import Session

from filing_analyst.db.models import LlmCache


class LlmCacheRepository:
    """Data access helpers for ``llm_cache``."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, cache_key: str) -> LlmCache | None:
        """Fetch a cached entry by lowercase SHA-256 cache_key."""
        normalized = cache_key.lower()
        stmt = select(LlmCache).where(LlmCache.cache_key == normalized)
        return self._session.scalar(stmt)

    def get_and_increment_hit(self, cache_key: str) -> LlmCache | None:
        """Fetch a cached entry and increment its hit_count if present."""
        normalized = cache_key.lower()
        entry = self.get(normalized)
        if entry is None:
            return None
        self._session.execute(
            update(LlmCache)
            .where(LlmCache.cache_key == normalized)
            .values(hit_count=LlmCache.hit_count + 1)
        )
        self._session.refresh(entry)
        return entry

    def put(self, entry: LlmCache) -> LlmCache:
        """Insert or update a cached LLM response using ON DUPLICATE KEY UPDATE."""
        normalized_key = entry.cache_key.lower()
        stmt = mysql_insert(LlmCache).values(
            cache_key=normalized_key,
            provider=entry.provider,
            model=entry.model,
            request_json=entry.request_json,
            response_json=entry.response_json,
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            cost_usd=entry.cost_usd,
            hit_count=entry.hit_count,
        )
        upsert_stmt = stmt.on_duplicate_key_update(
            response_json=stmt.inserted.response_json,
            input_tokens=stmt.inserted.input_tokens,
            output_tokens=stmt.inserted.output_tokens,
            cost_usd=stmt.inserted.cost_usd,
        )
        self._session.execute(upsert_stmt)
        self._session.flush()
        stored = self.get(normalized_key)
        if stored is None:
            raise RuntimeError(f"Failed to reload cached entry {normalized_key}")
        return stored
