"""Integration tests for dense embeddings, caching, versioning, and Qdrant indexing."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from qdrant_client import models
from sqlalchemy import delete, select
from tests.fixtures.make_fixtures import create_pdf_from_pages
from typer.testing import CliRunner

from filing_analyst.cli.app import (
    app,
    build_corpus_from_manifest,
    build_dense_index,
    verify_dense_index,
)
from filing_analyst.db.models import Collection, Company, Document
from filing_analyst.db.repositories import DocumentRepository
from filing_analyst.db.session import session_scope
from filing_analyst.index.embedder import (
    DenseEmbedder,
    SentenceTransformerBackend,
    SqliteEmbeddingCache,
)
from filing_analyst.index.qdrant_store import (
    PAYLOAD_INDEX_FIELDS,
    ChunkPoint,
    IncompatibleCollectionError,
    QdrantChunkStore,
)
from filing_analyst.index.versions import (
    BASELINE_INDEX_VERSION,
    DEFAULT_DENSE_MODEL,
    DEFAULT_DENSE_VECTOR_NAME,
    DEFAULT_SPARSE_VECTOR_NAME,
    IncompatibleIndexVersionError,
    collection_name_for_version,
    resolve_index_spec,
)
from filing_analyst.settings import Settings


class _DeterministicHashBackend:
    """Offline dense backend whose dimension comes solely from its constructor."""

    def __init__(self, *, model_name: str, dimension: int, revision: str = "rev1") -> None:
        self._model_name = model_name
        self._dimension = dimension
        self._revision = revision
        self.encode_calls: list[list[str]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def revision(self) -> str:
        return self._revision

    @property
    def dimension(self) -> int:
        return self._dimension

    def encode(self, texts: Sequence[str], *, batch_size: int = 32) -> list[list[float]]:
        assert len(texts) <= batch_size
        self.encode_calls.append(list(texts))
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self._dimension
            for token in text.lower().split():
                digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]
                slot = int(digest, 16) % self._dimension
                vec[slot] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            vectors.append([v / norm for v in vec])
        return vectors


class _WordTokenizer:
    def __init__(self) -> None:
        self._to_id: dict[str, int] = {}
        self._to_tok: list[str] = []

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        del add_special_tokens
        out: list[int] = []
        for tok in text.split():
            tid = self._to_id.get(tok)
            if tid is None:
                tid = len(self._to_tok)
                self._to_id[tok] = tid
                self._to_tok.append(tok)
            out.append(tid)
        return out

    def decode(self, token_ids: Sequence[int], skip_special_tokens: bool = True) -> str:
        del skip_special_tokens
        return " ".join(self._to_tok[tid] for tid in token_ids)


@pytest.mark.integration
def test_embedder_dynamic_dimension_batching_and_cache(tmp_path: Path) -> None:
    cache = SqliteEmbeddingCache(tmp_path / "dense_cache.sqlite3")
    backend_12 = _DeterministicHashBackend(model_name="fake/model-a", dimension=12)
    embedder_12 = DenseEmbedder(batch_size=2, backend=backend_12, cache=cache)

    assert embedder_12.dimension == 12
    texts = ["alpha", "beta", "gamma", "delta", "epsilon"]
    first = embedder_12.embed_texts(texts)

    assert first.dimension == 12
    assert first.computed_count == 5
    assert first.cache_hits == 0
    assert len(first.vectors) == 5
    assert all(len(vec) == 12 for vec in first.vectors)
    assert [len(batch) for batch in backend_12.encode_calls] == [2, 2, 1]
    assert math.isclose(sum(x * x for x in first.vectors[0]), 1.0, rel_tol=1e-5)

    # Repeat exact call: hits SQLite cache for all 5 texts without touching backend.
    second = embedder_12.embed_texts(texts)
    assert second.computed_count == 0
    assert second.cache_hits == 5
    assert len(backend_12.encode_calls) == 3
    for v1, v2 in zip(first.vectors, second.vectors, strict=True):
        assert v1 == pytest.approx(v2, rel=1e-6, abs=1e-6)

    # Model with a different dimension reads its own size cleanly and never collides.
    backend_24 = _DeterministicHashBackend(model_name="fake/model-b", dimension=24)
    embedder_24 = DenseEmbedder(batch_size=2, backend=backend_24, cache=cache)
    third = embedder_24.embed_texts(["alpha", "beta"])
    assert embedder_24.dimension == 24
    assert third.dimension == 24
    assert third.computed_count == 2
    assert all(len(vec) == 24 for vec in third.vectors)


@pytest.mark.integration
def test_index_version_compatibility_rules() -> None:
    assert (
        collection_name_for_version(BASELINE_INDEX_VERSION)
        == f"filings_chunks_{BASELINE_INDEX_VERSION}"
    )
    baseline = resolve_index_spec(BASELINE_INDEX_VERSION)
    assert baseline.dense_model == DEFAULT_DENSE_MODEL
    baseline.assert_compatible_models({DEFAULT_DENSE_MODEL})

    with pytest.raises(IncompatibleIndexVersionError):
        resolve_index_spec(BASELINE_INDEX_VERSION, dense_model="BAAI/bge-small-en-v1.5")

    with pytest.raises(IncompatibleIndexVersionError):
        baseline.assert_compatible_models({"BAAI/bge-small-en-v1.5"})

    with pytest.raises(ValueError):
        collection_name_for_version("Invalid Collection!")


@pytest.mark.integration
def test_qdrant_collection_creation_payload_indexes_and_mismatch() -> None:
    store = QdrantChunkStore()
    col_name = f"filings_chunks_test_{uuid4().hex[:8]}"
    try:
        created = store.ensure_collection(col_name, vector_size=16)
        assert created is True
        reused = store.ensure_collection(col_name, vector_size=16)
        assert reused is False

        info = store.client.get_collection(col_name)
        vectors = info.config.params.vectors
        assert isinstance(vectors, dict)
        assert DEFAULT_DENSE_VECTOR_NAME in vectors
        assert vectors[DEFAULT_DENSE_VECTOR_NAME].size == 16
        assert vectors[DEFAULT_DENSE_VECTOR_NAME].distance == models.Distance.COSINE

        sparse_vectors = info.config.params.sparse_vectors
        assert sparse_vectors is not None
        assert DEFAULT_SPARSE_VECTOR_NAME in sparse_vectors
        assert sparse_vectors[DEFAULT_SPARSE_VECTOR_NAME].modifier == models.Modifier.IDF

        payload_schema = info.payload_schema or {}
        assert set(PAYLOAD_INDEX_FIELDS).issubset(set(payload_schema))

        with pytest.raises(IncompatibleCollectionError):
            store.ensure_collection(col_name, vector_size=32)

        point_id = str(uuid4())
        upserted = store.upsert_points(
            col_name,
            [
                ChunkPoint(
                    chunk_id=point_id,
                    dense_vector=[1.0] + [0.0] * 15,
                    payload={"chunk_id": point_id, "document_id": "doc-1", "is_superseded": False},
                )
            ],
        )
        assert upserted == 1
        assert store.count_points(col_name) == 1
        assert store.list_point_ids(col_name) == {point_id}
    finally:
        store.delete_collection(col_name)
        store.close()


@pytest.mark.integration
def test_end_to_end_fixture_index_build_verify_repeat_and_query(tmp_path: Path) -> None:
    pdf_path = create_pdf_from_pages(
        tmp_path / "fixture_10k.pdf",
        [
            "Acme Aerospace FY2024 operating cash flow reached 412 million dollars cleanly.",
            "Beta Semiconductors recorded goodwill impairment expense of 89 million dollars.",
            "Gamma BioPharma maintained dividend payout ratio at 24 percent for shareholders.",
        ],
    )
    file_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    suffix = uuid4().hex[:8]
    collection_name = f"test_idx_col_{suffix}"
    index_version = f"idx_test_{suffix}"
    qdrant_collection = collection_name_for_version(index_version)
    test_cik = f"98{int(suffix, 16) % 100_000_000:08d}"

    hf_cache = Path("data/cache/hf")
    use_real_bge = (hf_cache / "models--BAAI--bge-base-en-v1.5").exists()
    if use_real_bge:
        backend = SentenceTransformerBackend(
            DEFAULT_DENSE_MODEL,
            settings=Settings(hf_home=hf_cache),
        )
        model_name = DEFAULT_DENSE_MODEL
    else:
        backend = _DeterministicHashBackend(model_name="fake/bge-fixture", dimension=16)
        model_name = "fake/bge-fixture"

    manifest_path = tmp_path / "manifest.yaml"
    manifest_payload = {
        "manifest_version": "test_v1",
        "collection": {"name": collection_name, "description": "Index test", "is_public": False},
        "companies": [
            {
                "cik": test_cik,
                "ticker": "ACME",
                "name": f"Acme Test {suffix}",
                "aliases": ["Acme Test"],
                "sector_gics": "Industrials",
                "fiscal_year_end_mmdd": "1231",
            }
        ],
        "documents": [
            {
                "cik": test_cik,
                "ticker": "ACME",
                "company_name": f"Acme Test {suffix}",
                "doc_name": f"ACME_{suffix}_10K",
                "form": "10-K",
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "path": str(pdf_path),
                "sha256": file_sha,
                "url": "https://www.sec.gov/Archives/edgar/data/1/2/acme_10k.pdf",
                "page_count": 3,
            }
        ],
    }
    manifest_path.write_text(yaml.safe_dump(manifest_payload), encoding="utf-8")

    embedder = DenseEmbedder(
        model_name=model_name,
        batch_size=2,
        backend=backend,
        cache=SqliteEmbeddingCache(tmp_path / "emb_cache.sqlite3"),
    )
    store = QdrantChunkStore()
    try:
        corpus_summary = build_corpus_from_manifest(
            manifest_path=manifest_path,
            base_dir=tmp_path,
            index_version=index_version,
            dense_model=model_name,
            chunk_size=12,
            chunk_overlap=2,
            tokenizer=_WordTokenizer(),
        )
        assert corpus_summary.chunks_written >= 3

        # Build #1: computes embeddings & upserts all chunks into Qdrant.
        first = build_dense_index(
            index_version=index_version,
            model_name=model_name,
            batch_size=2,
            embedder=embedder,
            store=store,
        )
        assert first.collection_created is True
        assert first.vector_size == embedder.dimension
        assert first.chunks_total == corpus_summary.chunks_written
        assert first.points_upserted == first.chunks_total
        assert first.embeddings_computed == first.chunks_total
        assert first.qdrant_point_count == first.chunks_total

        # Build #2 (default): skips existing Qdrant points with 0 recomputed embeddings.
        second = build_dense_index(
            index_version=index_version,
            model_name=model_name,
            batch_size=2,
            embedder=embedder,
            store=store,
        )
        assert second.collection_created is False
        assert second.points_skipped == second.chunks_total
        assert second.points_upserted == 0
        assert second.embeddings_computed == 0

        # Build #3 (rebuild=True): re-upserts from embedding cache with 0 recomputation.
        rebuilt = build_dense_index(
            index_version=index_version,
            model_name=model_name,
            batch_size=2,
            rebuild=True,
            embedder=embedder,
            store=store,
        )
        assert rebuilt.points_upserted == rebuilt.chunks_total
        assert rebuilt.cache_hits == rebuilt.chunks_total
        assert rebuilt.embeddings_computed == 0

        verified = verify_dense_index(index_version=index_version, store=store)
        assert verified.matched is True
        assert verified.mysql_chunk_count == verified.qdrant_point_count

        runner = CliRunner()
        cli_verify = runner.invoke(app, ["index", "verify", "--index-version", index_version])
        assert cli_verify.exit_code == 0, cli_verify.output
        assert "matched=True" in cli_verify.output

        # Verify document lifecycle status transitioned to indexed.
        with session_scope() as session:
            doc_repo = DocumentRepository(session)
            col = doc_repo.get_collection_by_name(collection_name)
            assert col is not None
            docs = doc_repo.list_by_collection(col.id)
            assert len(docs) == 1
            assert docs[0].status == "indexed"
            assert docs[0].indexed_at is not None

        # Known query returns the expected Page 1 fixture chunk with full metadata payload.
        query_vec = embedder.embed_query("Acme Aerospace operating cash flow 412 million")
        hits = store.search_dense(qdrant_collection, query_vec, limit=1)
        assert len(hits) == 1
        assert hits[0].payload["ticker"] == "ACME"
        assert hits[0].payload["form_type"] == "10-K"
        assert hits[0].payload["fiscal_year"] == 2024
        assert hits[0].payload["fiscal_period"] == "FY"
        assert hits[0].payload["page_start"] == 1
        assert hits[0].payload["is_superseded"] is False
        assert hits[0].payload["index_version"] == index_version
    finally:
        store.delete_collection(qdrant_collection)
        store.close()
        with session_scope() as cleanup:
            col = cleanup.scalar(select(Collection).where(Collection.name == collection_name))
            if col is not None:
                cleanup.execute(delete(Document).where(Document.collection_id == col.id))
                cleanup.execute(delete(Collection).where(Collection.id == col.id))
            cleanup.execute(delete(Company).where(Company.cik == test_cik))
