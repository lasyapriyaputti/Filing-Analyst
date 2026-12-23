"""Integration tests for the B0 baseline retrieval, generation, logging, and CLI pipeline."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from pydantic import BaseModel
from sqlalchemy import delete, select
from tests.fixtures.make_fixtures import create_pdf_from_pages
from typer.testing import CliRunner

from filing_analyst.cli.app import app, build_corpus_from_manifest, build_dense_index
from filing_analyst.db.models import (
    Collection,
    Company,
    Document,
    LlmCache,
    PipelineConfig,
    QueryLog,
)
from filing_analyst.db.repositories import QueryLogRepository
from filing_analyst.db.session import create_session_factory, session_scope
from filing_analyst.index.embedder import DenseEmbedder, SqliteEmbeddingCache
from filing_analyst.index.qdrant_store import QdrantChunkStore
from filing_analyst.index.versions import collection_name_for_version
from filing_analyst.llm.cache import InMemoryLlmCache, MySqlLlmCache, compute_cache_key
from filing_analyst.llm.client import (
    LLMClient,
    LLMMessage,
    ProviderResult,
    TokenUsage,
)
from filing_analyst.pipeline.config import (
    DEFAULT_BASELINE_CONFIG_PATH,
    PipelineConfigSpec,
    ensure_pipeline_config_record,
    load_pipeline_config,
)
from filing_analyst.pipeline.pipeline import BaselinePipeline
from filing_analyst.reason.generator import (
    BaselineGenerator,
    GeneratedAnswerSchema,
    build_baseline_messages,
)
from filing_analyst.retrieve.hybrid import DenseRetriever


class _DeterministicHashBackend:
    """Offline dense embedder backend whose dimension is controlled by the test."""

    def __init__(self, *, model_name: str = "fake/b0-dense", dimension: int = 16) -> None:
        self._model_name = model_name
        self._dimension = dimension

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def revision(self) -> str:
        return "rev1"

    @property
    def dimension(self) -> int:
        return self._dimension

    def encode(self, texts: Sequence[str], *, batch_size: int = 32) -> list[list[float]]:
        del batch_size
        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self._dimension
            for tok in text.lower().split():
                digest = hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8]
                slot = int(digest, 16) % self._dimension
                vec[slot] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


class _WordTokenizer:
    def __init__(self) -> None:
        self._to_id: dict[str, int] = {}
        self._to_tok: list[str] = []

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        del add_special_tokens
        ids: list[int] = []
        for tok in text.split():
            tid = self._to_id.get(tok)
            if tid is None:
                tid = len(self._to_tok)
                self._to_id[tok] = tid
                self._to_tok.append(tok)
            ids.append(tid)
        return ids

    def decode(self, token_ids: Sequence[int], skip_special_tokens: bool = True) -> str:
        del skip_special_tokens
        return " ".join(self._to_tok[tid] for tid in token_ids)


class _FakeLLMProvider:
    """Fake LLM provider returning grounded or insufficient-evidence JSON responses."""

    provider_name = "groq"

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.calls: int = 0

    def complete(
        self,
        messages: Sequence[LLMMessage],
        model: str,
        schema: type[BaseModel] | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ProviderResult:
        del messages, schema, tools, temperature, max_tokens
        self.calls += 1
        return ProviderResult(
            text=json.dumps(self._payload),
            model=model,
            usage=TokenUsage(input_tokens=150, output_tokens=45),
            stop_reason="end_turn",
        )


def _setup_fixture_corpus(
    tmp_path: Path,
    *,
    suffix: str,
    model_name: str = "fake/b0-dense",
    dimension: int = 16,
) -> tuple[str, str, str, str, DenseEmbedder, QdrantChunkStore]:
    pdf_path = create_pdf_from_pages(
        tmp_path / "fixture_b0_10k.pdf",
        [
            "Orion Energy FY2024 consolidated revenue reached 840 million dollars total revenue.",
            "Orion Energy operating cash flow totaled 215 million dollars during FY2024.",
            "Orion Energy capital expenditures were 92 million dollars for grid upgrades.",
            "Orion Energy long term debt decreased to 310 million dollars by year end.",
            "Orion Energy research and development expense totaled 48 million dollars yearly.",
            "Orion Energy paid 25 million dollars in common dividends during fiscal FY2024.",
        ],
    )
    file_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    collection_name = f"test_b0_col_{suffix}"
    index_version = f"idx_test_b0_{suffix}"
    qdrant_col = collection_name_for_version(index_version)
    test_cik = f"97{int(suffix, 16) % 100_000_000:08d}"

    manifest_path = tmp_path / "manifest.yaml"
    manifest_payload = {
        "manifest_version": "test_b0",
        "collection": {"name": collection_name, "description": "B0 fixture", "is_public": False},
        "companies": [
            {
                "cik": test_cik,
                "ticker": "ORN",
                "name": f"Orion Energy {suffix}",
                "aliases": ["Orion Energy"],
                "sector_gics": "Energy",
                "fiscal_year_end_mmdd": "1231",
            }
        ],
        "documents": [
            {
                "cik": test_cik,
                "ticker": "ORN",
                "company_name": f"Orion Energy {suffix}",
                "doc_name": f"ORION_{suffix}_10K",
                "form": "10-K",
                "fiscal_year": 2024,
                "fiscal_period": "FY",
                "path": str(pdf_path),
                "sha256": file_sha,
                "url": "https://www.sec.gov/Archives/edgar/data/1/2/orion.pdf",
                "page_count": 6,
            }
        ],
    }
    manifest_path.write_text(yaml.safe_dump(manifest_payload), encoding="utf-8")

    embedder = DenseEmbedder(
        model_name=model_name,
        batch_size=4,
        backend=_DeterministicHashBackend(model_name=model_name, dimension=dimension),
        cache=SqliteEmbeddingCache(tmp_path / "emb_cache.sqlite3"),
    )
    store = QdrantChunkStore()
    build_corpus_from_manifest(
        manifest_path=manifest_path,
        base_dir=tmp_path,
        index_version=index_version,
        dense_model=model_name,
        chunk_size=12,
        chunk_overlap=2,
        tokenizer=_WordTokenizer(),
    )
    build_dense_index(
        index_version=index_version,
        model_name=model_name,
        batch_size=4,
        embedder=embedder,
        store=store,
    )
    return collection_name, test_cik, index_version, qdrant_col, embedder, store


def _cleanup_fixture(
    *,
    collection_name: str,
    test_cik: str,
    qdrant_col: str,
    store: QdrantChunkStore,
    query_log_ids: Sequence[str] = (),
    config_hash: str | None = None,
    cache_keys: Sequence[str] = (),
) -> None:
    store.delete_collection(qdrant_col)
    store.close()
    with session_scope() as cleanup:
        if query_log_ids:
            cleanup.execute(delete(QueryLog).where(QueryLog.id.in_(list(query_log_ids))))
        if cache_keys:
            cleanup.execute(delete(LlmCache).where(LlmCache.cache_key.in_(list(cache_keys))))
        if config_hash is not None:
            cleanup.execute(delete(PipelineConfig).where(PipelineConfig.config_hash == config_hash))
        col = cleanup.scalar(select(Collection).where(Collection.name == collection_name))
        if col is not None:
            cleanup.execute(delete(Document).where(Document.collection_id == col.id))
            cleanup.execute(delete(Collection).where(Collection.id == col.id))
        cleanup.execute(delete(Company).where(Company.cik == test_cik))


@pytest.mark.integration
def test_b0_config_loading_and_hash_registration() -> None:
    from filing_analyst.pipeline.config import DEFAULT_HISTORICAL_ANTHROPIC_B0_CONFIG_PATH

    spec = load_pipeline_config(DEFAULT_BASELINE_CONFIG_PATH)
    assert spec.name == "b0_groq"
    assert spec.generation.provider == "groq"
    assert spec.generation.model == "openai/gpt-oss-120b"
    assert spec.retrieval.mode == "dense_only"
    assert spec.retrieval.top_k == 5
    assert spec.retrieval.use_filters is False
    assert spec.rerank.enabled is False
    assert spec.gate.enabled is False
    assert spec.verify.enabled is False

    historical_spec = load_pipeline_config(DEFAULT_HISTORICAL_ANTHROPIC_B0_CONFIG_PATH)
    assert historical_spec.name == "b0_baseline"

    with session_scope() as session:
        first = ensure_pipeline_config_record(session, spec)
        second = ensure_pipeline_config_record(session, spec)
        assert first.id == second.id
        assert first.config_hash == spec.config_hash


@pytest.mark.integration
def test_dense_top5_retrieval_pipeline_replay_citations_and_query_logs(tmp_path: Path) -> None:
    suffix = uuid4().hex[:8]
    collection_name, test_cik, index_version, qdrant_col, embedder, store = _setup_fixture_corpus(
        tmp_path,
        suffix=suffix,
    )
    created_log_ids: list[str] = []
    created_cache_keys: list[str] = []
    cfg_spec = PipelineConfigSpec.model_validate(
        {
            "name": f"b0_test_{suffix}",
            "index_version": index_version,
            "embedding": {"model": embedder.model_name, "batch_size": 4},
            "retrieval": {"mode": "dense_only", "top_k": 5, "use_filters": False},
            "generation": {
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "temperature": 0.0,
                "max_tokens": 512,
                "prompt_version": "b0_v1",
            },
        }
    )

    try:
        retriever = DenseRetriever(
            embedder=embedder,
            store=store,
            index_version=index_version,
        )
        question = "What was Orion Energy FY2024 consolidated revenue?"
        retrieval = retriever.retrieve(question, top_k=5)

        assert len(retrieval.chunks) == 5
        assert retrieval.chunks[0].page_start == 1
        assert retrieval.chunks[0].doc_name == f"ORION_{suffix}_10K"
        assert retrieval.chunks[0].ticker == "ORN"
        assert retrieval.to_trace_dict()["filters_applied"] is False

        target_chunk = retrieval.chunks[0]
        fake_response_payload = {
            "answer_status": "answered",
            "answer": (
                f"Orion Energy FY2024 consolidated revenue was 840 million dollars "
                f"[{target_chunk.doc_name}, p. {target_chunk.page_start}]."
            ),
            "insufficient_evidence": False,
            "citations": [
                {
                    "chunk_id": target_chunk.chunk_id,
                    "doc_name": target_chunk.doc_name,
                    "page_start": target_chunk.page_start,
                    "page_end": target_chunk.page_end,
                    "quote": "consolidated revenue reached 840 million dollars",
                },
                {
                    "chunk_id": "nonexistent-hallucinated-chunk-id",
                    "doc_name": "FAKE_DOC",
                    "page_start": 99,
                    "page_end": 99,
                    "quote": "fabricated",
                },
            ],
        }

        mysql_cache = MySqlLlmCache(create_session_factory())
        fake_provider = _FakeLLMProvider(fake_response_payload)
        record_client = LLMClient(
            fake_provider,
            cache=mysql_cache,
            mode="record",
            provider_name="groq",
        )
        record_pipeline = BaselinePipeline(
            config=cfg_spec,
            retriever=retriever,
            generator=BaselineGenerator(record_client, model="openai/gpt-oss-120b"),
        )
        recorded = record_pipeline.run(question, source="eval")
        assert recorded.query_log_id is not None
        created_log_ids.append(recorded.query_log_id)
        assert recorded.generation.cache_key is not None
        created_cache_keys.append(recorded.generation.cache_key)
        assert fake_provider.calls == 1
        assert recorded.answer_status == "answered"
        assert len(recorded.citations) == 1
        assert recorded.citations[0].chunk_id == target_chunk.chunk_id
        assert recorded.citations[0].page_start == 1
        assert recorded.citations[0].doc_name == target_chunk.doc_name

        # Replay mode: zero provider calls, served from MySqlLlmCache.
        replay_client = LLMClient(
            None,
            cache=mysql_cache,
            mode="replay",
            provider_name="groq",
        )
        replay_pipeline = BaselinePipeline(
            config=cfg_spec,
            retriever=retriever,
            generator=BaselineGenerator(replay_client, model="openai/gpt-oss-120b"),
        )
        replayed = replay_pipeline.run(question, source="cli")
        assert replayed.query_log_id is not None
        created_log_ids.append(replayed.query_log_id)
        assert replayed.generation.cached is True
        assert replayed.answer_text == recorded.answer_text
        assert replayed.citations[0].chunk_id == target_chunk.chunk_id

        with session_scope() as session:
            logged = QueryLogRepository(session).get_by_id(replayed.query_log_id)
            assert logged is not None
            assert logged.question == question
            assert logged.answer_status == "answered"
            assert logged.retrieval_trace is not None
            assert len(logged.retrieval_trace["chunk_ids"]) == 5
            assert len(logged.retrieval_trace["scores"]) == 5
            assert logged.retrieval_trace["chunk_ids"][0] == target_chunk.chunk_id
            assert logged.citations is not None
            assert logged.citations[0]["chunk_id"] == target_chunk.chunk_id
            assert logged.citations[0]["page_start"] == 1
            assert logged.latency_ms is not None
            assert "retrieval_ms" in logged.latency_ms
            assert "generation_ms" in logged.latency_ms
            assert "total_ms" in logged.latency_ms
            assert logged.pipeline_config_id is not None
    finally:
        _cleanup_fixture(
            collection_name=collection_name,
            test_cik=test_cik,
            qdrant_col=qdrant_col,
            store=store,
            query_log_ids=created_log_ids,
            config_hash=cfg_spec.config_hash,
            cache_keys=created_cache_keys,
        )


@pytest.mark.integration
def test_insufficient_evidence_and_empty_retrieval_handling(tmp_path: Path) -> None:
    suffix = uuid4().hex[:8]
    collection_name, test_cik, index_version, qdrant_col, embedder, store = _setup_fixture_corpus(
        tmp_path,
        suffix=suffix,
    )
    created_log_ids: list[str] = []
    cfg_spec = PipelineConfigSpec.model_validate(
        {
            "name": f"b0_refuse_{suffix}",
            "index_version": index_version,
            "embedding": {"model": embedder.model_name, "batch_size": 4},
        }
    )

    try:
        retriever = DenseRetriever(embedder=embedder, store=store, index_version=index_version)
        refusal_provider = _FakeLLMProvider(
            {
                "answer_status": "refused",
                "answer": "The provided filings do not state Orion Energy's FY2024 headcount.",
                "insufficient_evidence": True,
                "citations": [],
            }
        )
        llm_client = LLMClient(
            refusal_provider,
            cache=InMemoryLlmCache(),
            mode="live",
            provider_name="groq",
        )
        pipeline = BaselinePipeline(
            config=cfg_spec,
            retriever=retriever,
            generator=BaselineGenerator(llm_client, model="openai/gpt-oss-120b"),
        )
        result = pipeline.run("How many employees did Orion Energy have in FY2024?")
        assert result.query_log_id is not None
        created_log_ids.append(result.query_log_id)
        assert result.answer_status == "refused"
        assert result.refusal_code == "INSUFFICIENT_EVIDENCE"
        assert result.citations == ()
        assert "headcount" in result.answer_text

        # Missing/empty index short-circuits before calling LLM provider.
        empty_retriever = DenseRetriever(
            embedder=embedder,
            store=store,
            index_version=f"idx_empty_{suffix}",
        )
        empty_pipeline = BaselinePipeline(
            config=cfg_spec,
            retriever=empty_retriever,
            generator=BaselineGenerator(llm_client, model="openai/gpt-oss-120b"),
            persist_logs=False,
        )
        empty_result = empty_pipeline.run("Any question?")
        assert empty_result.answer_status == "refused"
        assert empty_result.refusal_code == "NO_EVIDENCE"
        assert empty_result.generation.cost_usd == Decimal("0")
        assert refusal_provider.calls == 1
    finally:
        _cleanup_fixture(
            collection_name=collection_name,
            test_cik=test_cik,
            qdrant_col=qdrant_col,
            store=store,
            query_log_ids=created_log_ids,
            config_hash=cfg_spec.config_hash,
        )


@pytest.mark.integration
def test_cli_fa_ask_replay_mode() -> None:
    hf_cache = Path("data/cache/hf")
    if not (hf_cache / "models--BAAI--bge-base-en-v1.5").exists():
        pytest.skip("BAAI/bge-base-en-v1.5 weights not cached locally")

    created_log_ids: list[str] = []
    created_cache_keys: list[str] = []
    real_cfg = load_pipeline_config(DEFAULT_BASELINE_CONFIG_PATH)
    real_embedder = DenseEmbedder(
        model_name=real_cfg.embedding.model,
        batch_size=real_cfg.embedding.batch_size,
    )
    store = QdrantChunkStore()
    try:
        real_retriever = DenseRetriever(
            embedder=real_embedder,
            store=store,
            index_version=real_cfg.index_version,
        )
        question = "What was Boeing's Commercial Airplanes revenue in 2022?"
        retrieved = real_retriever.retrieve(question, top_k=real_cfg.retrieval.top_k)
        assert len(retrieved.chunks) == 5
        top_chunk = retrieved.chunks[0]

        messages = build_baseline_messages(question, retrieved.chunks)
        request_payload = {
            "provider": real_cfg.generation.provider,
            "model": real_cfg.generation.model,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "schema": GeneratedAnswerSchema.model_json_schema(),
            "tools": None,
            "temperature": float(real_cfg.generation.temperature),
            "max_tokens": int(real_cfg.generation.max_tokens),
        }
        cache_key = compute_cache_key(request_payload)
        created_cache_keys.append(cache_key)

        answer_json = json.dumps(
            {
                "answer_status": "answered",
                "answer": (
                    f"Boeing Commercial Airplanes 2022 segment figures are reported in "
                    f"[{top_chunk.doc_name}, p. {top_chunk.page_start}]."
                ),
                "insufficient_evidence": False,
                "citations": [
                    {
                        "chunk_id": top_chunk.chunk_id,
                        "doc_name": top_chunk.doc_name,
                        "page_start": top_chunk.page_start,
                        "page_end": top_chunk.page_end,
                        "quote": None,
                    }
                ],
            }
        )
        from filing_analyst.llm.cache import CacheEntry

        MySqlLlmCache(create_session_factory()).put(
            CacheEntry(
                cache_key=cache_key,
                provider=real_cfg.generation.provider,
                model=real_cfg.generation.model,
                request_json=request_payload,
                response_json={
                    "text": answer_json,
                    "model": real_cfg.generation.model,
                    "usage": {"input_tokens": 900, "output_tokens": 60},
                    "stop_reason": "end_turn",
                },
                input_tokens=900,
                output_tokens=60,
                cost_usd=Decimal("0.002400"),
            )
        )

        runner = CliRunner()
        res = runner.invoke(
            app,
            ["ask", question, "--mode", "replay", "--show-chunks"],
        )
        assert res.exit_code == 0, res.output
        assert "Status: answered" in res.output
        assert top_chunk.doc_name in res.output
        assert "cached=True" in res.output

        for line in res.output.splitlines():
            if "query_log_id=" in line:
                part = line.split("query_log_id=", 1)[1].split(",", 1)[0].strip()
                if part and part != "None":
                    created_log_ids.append(part)
    finally:
        store.close()
        with session_scope() as cleanup:
            if created_log_ids:
                cleanup.execute(delete(QueryLog).where(QueryLog.id.in_(created_log_ids)))
            if created_cache_keys:
                cleanup.execute(delete(LlmCache).where(LlmCache.cache_key.in_(created_cache_keys)))


def test_pipeline_from_config_selects_groq_only_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify BaselinePipeline.from_config loads GroqProvider for b0_groq and rejects anthropic."""
    from filing_analyst.llm.client import ProviderError
    from filing_analyst.llm.groq_provider import GroqProvider
    from filing_analyst.pipeline.config import (
        DEFAULT_BASELINE_CONFIG_PATH,
        DEFAULT_HISTORICAL_ANTHROPIC_B0_CONFIG_PATH,
    )
    from filing_analyst.settings import get_settings

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_pipeline_from_config_placeholder")
    get_settings.cache_clear()
    try:
        with BaselinePipeline.from_config(
            load_pipeline_config(DEFAULT_BASELINE_CONFIG_PATH),
            mode="live",
            persist_logs=False,
        ) as pipeline:
            assert isinstance(pipeline._generator._llm_client._provider, GroqProvider)

        with pytest.raises(ProviderError, match="Unsupported LLM provider"):
            BaselinePipeline.from_config(
                load_pipeline_config(DEFAULT_HISTORICAL_ANTHROPIC_B0_CONFIG_PATH),
                mode="live",
                persist_logs=False,
            )
    finally:
        get_settings.cache_clear()
