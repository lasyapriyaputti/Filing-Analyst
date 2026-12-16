"""Repository for document chunks."""

from collections.abc import Sequence
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.orm import Session

from filing_analyst.db.models import Chunk


class ChunkRepository:
    """Data access helpers for ``chunks``."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_id(self, chunk_id: str) -> Chunk | None:
        """Fetch a chunk by primary key."""
        return self._session.get(Chunk, chunk_id)

    def get_many_by_ids(self, chunk_ids: Sequence[str]) -> list[Chunk]:
        """Fetch multiple chunks by ID, preserving requested ID order where present."""
        if not chunk_ids:
            return []
        stmt = select(Chunk).where(Chunk.id.in_(list(chunk_ids)))
        by_id = {chunk.id: chunk for chunk in self._session.scalars(stmt).all()}
        return [by_id[cid] for cid in chunk_ids if cid in by_id]

    def list_by_document(
        self, document_id: str, *, index_version: str | None = None
    ) -> list[Chunk]:
        """List chunks for a document ordered by chunk_index."""
        stmt = select(Chunk).where(Chunk.document_id == document_id)
        if index_version is not None:
            stmt = stmt.where(Chunk.index_version == index_version)
        stmt = stmt.order_by(Chunk.chunk_index.asc())
        return list(self._session.scalars(stmt).all())

    def replace_for_document(
        self, document_id: str, index_version: str, chunks: Sequence[Chunk]
    ) -> list[Chunk]:
        """Replace all chunks for a (document_id, index_version) pair."""
        self._session.execute(
            delete(Chunk).where(
                Chunk.document_id == document_id,
                Chunk.index_version == index_version,
            )
        )
        for chunk in chunks:
            chunk.document_id = document_id
            chunk.index_version = index_version
            chunk.content_hash = chunk.content_hash.lower()
        self._session.add_all(chunks)
        self._session.flush()
        return list(chunks)

    def count_by_index_version(self, index_version: str) -> int:
        """Count chunks stored for an index version."""
        stmt = select(func.count()).select_from(Chunk).where(Chunk.index_version == index_version)
        return int(self._session.scalar(stmt) or 0)

    def delete_by_document(self, document_id: str, *, index_version: str | None = None) -> int:
        """Delete chunks for a document (optionally scoped to one index_version)."""
        stmt = delete(Chunk).where(Chunk.document_id == document_id)
        if index_version is not None:
            stmt = stmt.where(Chunk.index_version == index_version)
        result = cast(CursorResult[Any], self._session.execute(stmt))
        return int(result.rowcount or 0)
