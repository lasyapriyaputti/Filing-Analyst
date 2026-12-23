"""Baseline B0 pipeline wiring: question -> dense retrieval -> generation -> query logging."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

from sqlalchemy.orm import Session

from filing_analyst.db.repositories.query_logs import QueryLogRepository
from filing_analyst.db.session import create_session_factory, session_scope
from filing_analyst.index.embedder import DenseEmbedder
from filing_analyst.index.qdrant_store import QdrantChunkStore
from filing_analyst.llm.cache import LlmCacheBackend, MySqlLlmCache
from filing_analyst.llm.client import LLMClient, LLMMode, LLMProvider
from filing_analyst.llm.groq_provider import create_llm_provider
from filing_analyst.logging import get_logger, get_request_id
from filing_analyst.pipeline.config import (
    PipelineConfigSpec,
    ensure_pipeline_config_record,
    load_pipeline_config,
)
from filing_analyst.reason.generator import AnswerCitation, BaselineGenerator, GenerationResult
from filing_analyst.retrieve.hybrid import DenseRetriever, RetrievalResult
from filing_analyst.settings import Settings, get_settings

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PipelineResult:
    """Complete result returned by executing the baseline QA pipeline."""

    query_log_id: str | None
    question: str
    answer_status: str
    refusal_code: str | None
    answer_text: str
    citations: tuple[AnswerCitation, ...]
    retrieval: RetrievalResult
    generation: GenerationResult
    latency_ms: dict[str, float]
    pipeline_name: str
    config_hash: str


class BaselinePipeline:
    """Baseline B0 retrieval-augmented generation pipeline."""

    def __init__(
        self,
        *,
        config: PipelineConfigSpec,
        retriever: DenseRetriever,
        generator: BaselineGenerator,
        session: Session | None = None,
        persist_logs: bool = True,
        owned_store: QdrantChunkStore | None = None,
    ) -> None:
        self._config = config
        self._retriever = retriever
        self._generator = generator
        self._session = session
        self._persist_logs = persist_logs
        self._owned_store = owned_store

    def close(self) -> None:
        """Release any resources owned by this pipeline instance."""
        if self._owned_store is not None:
            self._owned_store.close()
            self._owned_store = None

    def __enter__(self) -> BaselinePipeline:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @classmethod
    def from_config(
        cls,
        config: PipelineConfigSpec | None = None,
        *,
        mode: LLMMode = "live",
        provider: LLMProvider | None = None,
        cache: LlmCacheBackend | None = None,
        embedder: DenseEmbedder | None = None,
        store: QdrantChunkStore | None = None,
        session: Session | None = None,
        settings: Settings | None = None,
        persist_logs: bool = True,
        min_request_interval_s: float = 0.0,
        max_retries: int = 2,
        max_backoff_s: float = 60.0,
        repair_retries: int = 1,
    ) -> BaselinePipeline:
        """Construct a ``BaselinePipeline`` wired from config and runtime dependencies."""
        resolved_settings = settings or get_settings()
        resolved_config = config or load_pipeline_config(settings=resolved_settings)

        resolved_embedder = embedder or DenseEmbedder(
            model_name=resolved_config.embedding.model,
            batch_size=resolved_config.embedding.batch_size,
            settings=resolved_settings,
        )
        owns_store = store is None
        resolved_store = store or QdrantChunkStore(settings=resolved_settings)

        retriever = DenseRetriever(
            embedder=resolved_embedder,
            store=resolved_store,
            index_version=resolved_config.index_version,
            session=session,
        )

        resolved_provider = provider
        if resolved_provider is None and mode != "replay":
            resolved_provider = create_llm_provider(
                resolved_config.generation.provider,
                min_request_interval_s=min_request_interval_s,
            )

        resolved_cache: LlmCacheBackend = (
            cache if cache is not None else MySqlLlmCache(create_session_factory())
        )
        llm_client = LLMClient(
            resolved_provider,
            cache=resolved_cache,
            mode=mode,
            provider_name=resolved_config.generation.provider,
            max_retries=max_retries,
            max_backoff_s=max_backoff_s,
            repair_retries=repair_retries,
        )
        generator = BaselineGenerator(
            llm_client,
            model=resolved_config.generation.model,
            temperature=resolved_config.generation.temperature,
            max_tokens=resolved_config.generation.max_tokens,
            prompt_version=resolved_config.generation.prompt_version,
        )
        return cls(
            config=resolved_config,
            retriever=retriever,
            generator=generator,
            session=session,
            persist_logs=persist_logs,
            owned_store=resolved_store if owns_store else None,
        )

    def run(
        self,
        question: str,
        *,
        source: str = "cli",
        top_k: int | None = None,
    ) -> PipelineResult:
        """Execute dense retrieval, answer generation, and query log persistence."""
        effective_top_k = top_k if top_k is not None else self._config.retrieval.top_k
        started = perf_counter()
        retrieval = self._retriever.retrieve(question, top_k=effective_top_k)

        try:
            generation = self._generator.generate(retrieval.query, retrieval.chunks)
        except Exception as exc:
            error_total_ms = round((perf_counter() - started) * 1000.0, 3)
            if self._persist_logs:
                self._write_query_log(
                    question=retrieval.query,
                    source=source,
                    retrieval=retrieval,
                    answer_status="error",
                    refusal_code="GENERATION_ERROR",
                    answer_text=str(exc),
                    citations=[],
                    latency_ms={
                        "retrieval_ms": retrieval.elapsed_ms,
                        "total_ms": error_total_ms,
                    },
                    token_usage=None,
                    cost_usd=None,
                    model_ids={
                        "generation": self._config.generation.model,
                        "embedding": self._config.embedding.model,
                    },
                    prompt_versions={"generation": self._config.generation.prompt_version},
                )
            raise

        total_ms = round((perf_counter() - started) * 1000.0, 3)
        latency_ms = {
            "retrieval_ms": retrieval.elapsed_ms,
            "generation_ms": generation.elapsed_ms,
            "total_ms": total_ms,
        }

        query_log_id: str | None = None
        if self._persist_logs:
            query_log_id = self._write_query_log(
                question=retrieval.query,
                source=source,
                retrieval=retrieval,
                answer_status=generation.answer_status,
                refusal_code=generation.refusal_code,
                answer_text=generation.answer_text,
                citations=[cit.to_dict() for cit in generation.citations],
                latency_ms=latency_ms,
                token_usage={
                    "input_tokens": generation.usage.input_tokens,
                    "output_tokens": generation.usage.output_tokens,
                    "cache_read_input_tokens": generation.usage.cache_read_input_tokens,
                    "total_tokens": generation.usage.total_tokens,
                    "cached": generation.cached,
                    "cache_key": generation.cache_key,
                },
                cost_usd=generation.cost_usd,
                model_ids={
                    "generation": generation.model,
                    "embedding": self._config.embedding.model,
                },
                prompt_versions={"generation": generation.prompt_version},
            )

        logger.info(
            "baseline_pipeline_complete",
            pipeline=self._config.name,
            config_hash=self._config.config_hash,
            query_log_id=query_log_id,
            answer_status=generation.answer_status,
            refusal_code=generation.refusal_code,
            retrieved_chunks=len(retrieval.chunks),
            citations=len(generation.citations),
            cached=generation.cached,
            retrieval_ms=retrieval.elapsed_ms,
            generation_ms=generation.elapsed_ms,
            total_ms=total_ms,
        )
        return PipelineResult(
            query_log_id=query_log_id,
            question=retrieval.query,
            answer_status=generation.answer_status,
            refusal_code=generation.refusal_code,
            answer_text=generation.answer_text,
            citations=generation.citations,
            retrieval=retrieval,
            generation=generation,
            latency_ms=latency_ms,
            pipeline_name=self._config.name,
            config_hash=self._config.config_hash,
        )

    def _write_query_log(
        self,
        *,
        question: str,
        source: str,
        retrieval: RetrievalResult,
        answer_status: str,
        refusal_code: str | None,
        answer_text: str | None,
        citations: list[dict[str, object]],
        latency_ms: dict[str, float],
        token_usage: dict[str, object] | None,
        cost_usd: object,
        model_ids: dict[str, str],
        prompt_versions: dict[str, str],
    ) -> str:
        from decimal import Decimal

        resolved_cost = cost_usd if isinstance(cost_usd, Decimal) else None
        req_id = get_request_id() or str(uuid4())

        def _persist(db_session: Session) -> str:
            cfg_row = ensure_pipeline_config_record(db_session, self._config)
            row = QueryLogRepository(db_session).log_query(
                question=question,
                answer_status=answer_status,
                source=source,
                request_id=req_id,
                retrieval_trace=retrieval.to_trace_dict(),
                refusal_code=refusal_code,
                answer_text=answer_text,
                citations=citations,
                latency_ms=latency_ms,
                token_usage=token_usage,
                cost_usd=resolved_cost,
                model_ids=model_ids,
                prompt_versions=prompt_versions,
                pipeline_config_id=cfg_row.id,
            )
            return row.id

        if self._session is not None:
            return _persist(self._session)
        with session_scope() as write_session:
            return _persist(write_session)
