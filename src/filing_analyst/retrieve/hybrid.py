"""Baseline dense-only top-k retriever against Qdrant and MySQL chunk metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.db.models import Chunk, Company, Document
from filing_analyst.db.session import session_scope
from filing_analyst.index.embedder import DenseEmbedder
from filing_analyst.index.qdrant_store import QdrantChunkStore
from filing_analyst.index.versions import BASELINE_INDEX_VERSION, collection_name_for_version
from filing_analyst.timing import stage_timer


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    """Single retrieved chunk enriched with MySQL text, document, and page metadata."""

    rank: int
    chunk_id: str
    score: float
    text: str
    embed_text: str
    document_id: str
    doc_name: str
    collection_id: str
    company_id: str
    company_name: str | None
    ticker: str | None
    form_type: str
    fiscal_year: int | None
    fiscal_period: str | None
    page_start: int | None
    page_end: int | None
    chunk_type: str
    index_version: str


@dataclass(frozen=True, slots=True)
class RetrievalResult:
    """Ranked dense-only retrieval output and execution trace."""

    query: str
    index_version: str
    collection_name: str
    top_k: int
    chunks: tuple[RetrievedChunk, ...]
    elapsed_ms: float

    def to_trace_dict(self) -> dict[str, Any]:
        """Serialize retrieval metadata and scores for ``query_logs.retrieval_trace``."""
        return {
            "mode": "dense_only",
            "index_version": self.index_version,
            "collection_name": self.collection_name,
            "top_k": self.top_k,
            "filters_applied": False,
            "chunk_ids": [chunk.chunk_id for chunk in self.chunks],
            "scores": [chunk.score for chunk in self.chunks],
            "hits": [
                {
                    "rank": chunk.rank,
                    "chunk_id": chunk.chunk_id,
                    "score": chunk.score,
                    "document_id": chunk.document_id,
                    "doc_name": chunk.doc_name,
                    "ticker": chunk.ticker,
                    "form_type": chunk.form_type,
                    "fiscal_year": chunk.fiscal_year,
                    "fiscal_period": chunk.fiscal_period,
                    "page_start": chunk.page_start,
                    "page_end": chunk.page_end,
                }
                for chunk in self.chunks
            ],
            "elapsed_ms": self.elapsed_ms,
        }


def _fetch_chunk_metadata(
    db_session: Session,
    chunk_ids: list[str],
) -> dict[str, tuple[Chunk, Document, Company]]:
    if not chunk_ids:
        return {}
    stmt = (
        select(Chunk, Document, Company)
        .join(Document, Chunk.document_id == Document.id)
        .join(Company, Document.company_id == Company.id)
        .where(Chunk.id.in_(chunk_ids))
    )
    rows = db_session.execute(stmt).all()
    return {chunk.id: (chunk, doc, company) for chunk, doc, company in rows}


class DenseRetriever:
    """Dense-only Qdrant retriever without metadata filtering (B0 baseline)."""

    def __init__(
        self,
        *,
        embedder: DenseEmbedder,
        store: QdrantChunkStore,
        index_version: str = BASELINE_INDEX_VERSION,
        session: Session | None = None,
    ) -> None:
        self._embedder = embedder
        self._store = store
        self._index_version = index_version
        self._collection_name = collection_name_for_version(index_version)
        self._session = session

    @property
    def index_version(self) -> str:
        """Target index version queried by this retriever."""
        return self._index_version

    @property
    def collection_name(self) -> str:
        """Target Qdrant collection name."""
        return self._collection_name

    def retrieve(self, query: str, *, top_k: int = 5) -> RetrievalResult:
        """Retrieve top-k unfiltered chunks matching ``query`` in deterministic order."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise ValueError("Query text must not be empty.")
        if top_k < 1:
            raise ValueError(f"top_k must be >= 1, got {top_k}")

        with stage_timer("retrieval") as timer:
            if not self._store.collection_exists(self._collection_name):
                raw_hits = []
            else:
                query_vector = self._embedder.embed_query(cleaned_query)
                # Baseline B0 runs unfiltered dense top-k retrieval (`query_filter=None`).
                raw_hits = self._store.search_dense(
                    self._collection_name,
                    query_vector,
                    limit=top_k,
                    query_filter=None,
                )

            ordered_hits = sorted(
                raw_hits,
                key=lambda item: (-round(item.score, 12), item.chunk_id),
            )
            hit_ids = [hit.chunk_id for hit in ordered_hits]

            if hit_ids:
                if self._session is not None:
                    by_id = _fetch_chunk_metadata(self._session, hit_ids)
                else:
                    with session_scope() as read_session:
                        by_id = _fetch_chunk_metadata(read_session, hit_ids)
            else:
                by_id = {}

            retrieved: list[RetrievedChunk] = []
            for hit in ordered_hits:
                joined = by_id.get(hit.chunk_id)
                if joined is None:
                    continue
                chunk, doc, company = joined
                retrieved.append(
                    RetrievedChunk(
                        rank=len(retrieved) + 1,
                        chunk_id=chunk.id,
                        score=float(hit.score),
                        text=chunk.text,
                        embed_text=chunk.embed_text,
                        document_id=doc.id,
                        doc_name=doc.doc_name,
                        collection_id=doc.collection_id,
                        company_id=company.id,
                        company_name=company.name,
                        ticker=company.ticker,
                        form_type=doc.form_type,
                        fiscal_year=doc.fiscal_year,
                        fiscal_period=doc.fiscal_period,
                        page_start=chunk.page_start,
                        page_end=chunk.page_end,
                        chunk_type=chunk.chunk_type,
                        index_version=chunk.index_version,
                    )
                )

        return RetrievalResult(
            query=cleaned_query,
            index_version=self._index_version,
            collection_name=self._collection_name,
            top_k=top_k,
            chunks=tuple(retrieved),
            elapsed_ms=timer.elapsed_ms,
        )
