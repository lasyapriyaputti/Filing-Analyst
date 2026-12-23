"""Qdrant collection lifecycle, payload indexing, and chunk point storage."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlparse

from qdrant_client import QdrantClient, models

from filing_analyst.index.versions import DEFAULT_DENSE_VECTOR_NAME, DEFAULT_SPARSE_VECTOR_NAME
from filing_analyst.logging import get_logger
from filing_analyst.settings import Settings, get_settings

logger = get_logger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

PAYLOAD_INDEX_FIELDS: dict[str, models.PayloadSchemaType] = {
    "document_id": models.PayloadSchemaType.KEYWORD,
    "collection_id": models.PayloadSchemaType.KEYWORD,
    "company_id": models.PayloadSchemaType.KEYWORD,
    "form_type": models.PayloadSchemaType.KEYWORD,
    "fiscal_year": models.PayloadSchemaType.INTEGER,
    "fiscal_period": models.PayloadSchemaType.KEYWORD,
    "item_code": models.PayloadSchemaType.KEYWORD,
    "statement_type": models.PayloadSchemaType.KEYWORD,
    "is_superseded": models.PayloadSchemaType.BOOL,
}


class IncompatibleCollectionError(RuntimeError):
    """Raised when an existing Qdrant collection has incompatible vector configuration."""


@dataclass(frozen=True, slots=True)
class ChunkPoint:
    """Qdrant point payload and dense vector for one MySQL chunk row."""

    chunk_id: str
    dense_vector: Sequence[float]
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ScoredChunkPoint:
    """Search result returned from a Qdrant vector query."""

    chunk_id: str
    score: float
    payload: dict[str, Any]


def build_chunk_payload(
    *,
    chunk_id: str,
    document_id: str,
    collection_id: str,
    company_id: str,
    ticker: str | None,
    form_type: str,
    fiscal_year: int | None,
    fiscal_period: str | None,
    period_end: date | str | None,
    filed_date: date | str | None,
    item_code: str | None,
    section_path: str | None,
    statement_type: str | None,
    chunk_type: str,
    page_start: int | None,
    page_end: int | None,
    is_superseded: bool,
    index_version: str,
) -> dict[str, Any]:
    """Build the canonical Section 5.3a Qdrant payload dictionary for a chunk."""
    period_end_str = period_end.isoformat() if isinstance(period_end, date) else period_end
    filed_date_str = filed_date.isoformat() if isinstance(filed_date, date) else filed_date
    return {
        "chunk_id": chunk_id,
        "document_id": document_id,
        "collection_id": collection_id,
        "company_id": company_id,
        "ticker": ticker,
        "form_type": form_type,
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
        "period_end": period_end_str,
        "filed_date": filed_date_str,
        "item_code": item_code,
        "section_path": section_path,
        "statement_type": statement_type,
        "chunk_type": chunk_type,
        "page_start": page_start,
        "page_end": page_end,
        "is_superseded": is_superseded,
        "index_version": index_version,
    }


def _validate_local_qdrant_url(qdrant_url: str) -> str:
    parsed = urlparse(qdrant_url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported Qdrant URL scheme in {qdrant_url!r}")
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Qdrant URL must point to loopback (127.0.0.1/localhost), got {qdrant_url!r}"
        )
    return qdrant_url


class QdrantChunkStore:
    """Wrapper over QdrantClient managing named dense+bm25 collections and chunk payloads."""

    def __init__(
        self,
        *,
        client: QdrantClient | None = None,
        settings: Settings | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if client is not None:
            self._client = client
            self._owns_client = False
            return

        resolved = settings or get_settings()
        url = _validate_local_qdrant_url(resolved.qdrant_url)
        api_key = resolved.qdrant_api_key.get_secret_value() if resolved.qdrant_api_key else None
        self._client = QdrantClient(url=url, api_key=api_key, timeout=int(timeout_seconds))
        self._owns_client = True

    @property
    def client(self) -> QdrantClient:
        """Underlying ``QdrantClient`` instance."""
        return self._client

    def close(self) -> None:
        """Close the client if owned by this store."""
        if self._owns_client:
            self._client.close()

    def collection_exists(self, collection_name: str) -> bool:
        """Return whether ``collection_name`` already exists in Qdrant."""
        return bool(self._client.collection_exists(collection_name))

    def ensure_collection(self, collection_name: str, *, vector_size: int) -> bool:
        """Ensure collection exists with ``dense`` (cosine) and ``bm25`` (IDF) vectors.

        Returns ``True`` if created, ``False`` if an existing compatible collection was reused.
        """
        if vector_size <= 0:
            raise ValueError(f"vector_size must be > 0, got {vector_size}")

        created = False
        if not self.collection_exists(collection_name):
            self._client.create_collection(
                collection_name=collection_name,
                vectors_config={
                    DEFAULT_DENSE_VECTOR_NAME: models.VectorParams(
                        size=vector_size,
                        distance=models.Distance.COSINE,
                    )
                },
                sparse_vectors_config={
                    DEFAULT_SPARSE_VECTOR_NAME: models.SparseVectorParams(
                        modifier=models.Modifier.IDF,
                    )
                },
            )
            created = True
            logger.info(
                "qdrant_collection_created",
                collection=collection_name,
                dense_dim=vector_size,
                sparse_vector=DEFAULT_SPARSE_VECTOR_NAME,
            )
        else:
            self._validate_existing_collection(collection_name, expected_dim=vector_size)

        self._ensure_payload_indexes(collection_name)
        return created

    def _validate_existing_collection(self, collection_name: str, *, expected_dim: int) -> None:
        info = self._client.get_collection(collection_name)
        params = info.config.params
        vectors = params.vectors
        if not isinstance(vectors, dict) or DEFAULT_DENSE_VECTOR_NAME not in vectors:
            raise IncompatibleCollectionError(
                f"Existing collection {collection_name!r} is missing named vector "
                f"{DEFAULT_DENSE_VECTOR_NAME!r}."
            )
        dense_params = vectors[DEFAULT_DENSE_VECTOR_NAME]
        if dense_params.size != expected_dim:
            raise IncompatibleCollectionError(
                f"Collection {collection_name!r} has dense dimension {dense_params.size}, "
                f"expected {expected_dim} from loaded model."
            )
        if dense_params.distance != models.Distance.COSINE:
            raise IncompatibleCollectionError(
                f"Collection {collection_name!r} uses distance {dense_params.distance}, "
                f"expected {models.Distance.COSINE}."
            )

        sparse_vectors = params.sparse_vectors
        if not sparse_vectors or DEFAULT_SPARSE_VECTOR_NAME not in sparse_vectors:
            raise IncompatibleCollectionError(
                f"Existing collection {collection_name!r} is missing sparse vector "
                f"{DEFAULT_SPARSE_VECTOR_NAME!r}."
            )
        bm25_params = sparse_vectors[DEFAULT_SPARSE_VECTOR_NAME]
        if bm25_params.modifier != models.Modifier.IDF:
            raise IncompatibleCollectionError(
                f"Collection {collection_name!r} sparse vector {DEFAULT_SPARSE_VECTOR_NAME!r} "
                f"uses modifier {bm25_params.modifier}, expected {models.Modifier.IDF}."
            )

    def _ensure_payload_indexes(self, collection_name: str) -> None:
        info = self._client.get_collection(collection_name)
        existing_schema = info.payload_schema or {}
        for field_name, field_schema in PAYLOAD_INDEX_FIELDS.items():
            if field_name in existing_schema:
                continue
            self._client.create_payload_index(
                collection_name=collection_name,
                field_name=field_name,
                field_schema=field_schema,
                wait=True,
            )

    def upsert_points(
        self,
        collection_name: str,
        points: Sequence[ChunkPoint],
        *,
        batch_size: int = 128,
    ) -> int:
        """Upsert chunk dense vectors and payloads in batches."""
        if batch_size <= 0:
            raise ValueError(f"batch_size must be > 0, got {batch_size}")
        if not points:
            return 0

        total = 0
        for start in range(0, len(points), batch_size):
            batch = points[start : start + batch_size]
            structs = [
                models.PointStruct(
                    id=point.chunk_id,
                    vector={DEFAULT_DENSE_VECTOR_NAME: [float(x) for x in point.dense_vector]},
                    payload=point.payload,
                )
                for point in batch
            ]
            self._client.upsert(collection_name=collection_name, points=structs, wait=True)
            total += len(structs)
        return total

    def count_points(self, collection_name: str) -> int:
        """Return exact point count in ``collection_name`` (or ``0`` if absent)."""
        if not self.collection_exists(collection_name):
            return 0
        result = self._client.count(collection_name=collection_name, exact=True)
        return int(result.count)

    def list_point_ids(self, collection_name: str, *, batch_size: int = 512) -> set[str]:
        """Scroll and return all point IDs stored in ``collection_name``."""
        if not self.collection_exists(collection_name):
            return set()
        ids: set[str] = set()
        offset: Any = None
        while True:
            records, next_offset = self._client.scroll(
                collection_name=collection_name,
                limit=batch_size,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
            for rec in records:
                ids.add(str(rec.id))
            if next_offset is None or not records:
                break
            offset = next_offset
        return ids

    def search_dense(
        self,
        collection_name: str,
        query_vector: Sequence[float],
        *,
        limit: int = 5,
        query_filter: models.Filter | None = None,
    ) -> list[ScoredChunkPoint]:
        """Run a dense vector similarity search against ``dense`` named vectors."""
        response = self._client.query_points(
            collection_name=collection_name,
            query=[float(x) for x in query_vector],
            using=DEFAULT_DENSE_VECTOR_NAME,
            query_filter=query_filter,
            limit=limit,
            with_payload=True,
        )
        return [
            ScoredChunkPoint(
                chunk_id=str(pt.id),
                score=float(pt.score),
                payload=dict(pt.payload or {}),
            )
            for pt in response.points
        ]

    def delete_by_document(self, collection_name: str, document_id: str) -> None:
        """Delete all Qdrant points belonging to ``document_id``."""
        if not self.collection_exists(collection_name):
            return
        self._client.delete(
            collection_name=collection_name,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="document_id",
                            match=models.MatchValue(value=document_id),
                        )
                    ]
                )
            ),
            wait=True,
        )

    def delete_collection(self, collection_name: str) -> bool:
        """Delete ``collection_name`` if it exists."""
        if not self.collection_exists(collection_name):
            return False
        return bool(self._client.delete_collection(collection_name))
