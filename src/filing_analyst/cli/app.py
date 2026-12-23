"""Filing Analyst command-line interface (``fa``)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

import typer
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from filing_analyst.chunk.fixed import (
    BASELINE_INDEX_VERSION,
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_EMBEDDING_MODEL,
    TextTokenizer,
    chunk_document_elements,
    load_embedding_tokenizer,
    to_chunk_models,
)
from filing_analyst.db.models import EvalQuestion, IngestionRun
from filing_analyst.db.repositories.chunks import ChunkRepository
from filing_analyst.db.repositories.documents import DocumentRepository
from filing_analyst.db.repositories.eval import EvalRepository
from filing_analyst.db.session import create_session_factory, session_scope
from filing_analyst.evaluate.gate import evaluate_regression_gate
from filing_analyst.evaluate.judge import (
    MIN_CALIBRATION_ITEMS,
    CalibrationError,
    CalibrationSampleItem,
    CorrectnessJudge,
    compute_calibration_metrics,
    export_calibration_jsonl,
    import_human_labels_jsonl,
    sample_for_calibration,
)
from filing_analyst.evaluate.metrics_answer import FaithfulnessEvaluator
from filing_analyst.evaluate.report import DEFAULT_REPORTS_DIR, write_eval_report
from filing_analyst.evaluate.runner import (
    TestSplitGuardError,
    compare_eval_runs,
    run_evaluation,
)
from filing_analyst.index.embedder import DEFAULT_BATCH_SIZE, DenseEmbedder
from filing_analyst.index.qdrant_store import ChunkPoint, QdrantChunkStore, build_chunk_payload
from filing_analyst.index.versions import resolve_index_spec
from filing_analyst.ingest.financebench import fetch_and_load_financebench
from filing_analyst.llm.cache import MySqlLlmCache
from filing_analyst.llm.client import LLMClient, LLMClientError, LLMMode
from filing_analyst.llm.groq_provider import create_llm_provider
from filing_analyst.logging import configure_logging, get_logger
from filing_analyst.parse.baseline_parser import PARSER_NAME, parse_pdf
from filing_analyst.pipeline.config import DEFAULT_BASELINE_CONFIG_PATH, load_pipeline_config
from filing_analyst.pipeline.pipeline import BaselinePipeline
from filing_analyst.settings import Settings, get_settings

logger = get_logger(__name__)

DEFAULT_CORPUS_MANIFEST = Path("data/manifests/corpus_v1.yaml")

app = typer.Typer(
    name="fa",
    help="Filing Analyst CLI for corpus management, querying, and evaluation.",
    no_args_is_help=True,
)
data_app = typer.Typer(help="Download and prepare corpus and benchmark datasets.")
corpus_app = typer.Typer(help="Register, parse, and chunk filing corpus documents.")
index_app = typer.Typer(help="Build and verify Qdrant vector indexes.")
eval_app = typer.Typer(help="Evaluation metrics, judge calibration, and harness tools.")
calibrate_app = typer.Typer(help="Sample and score human-labelled judge calibration sets.")
eval_app.add_typer(calibrate_app, name="calibrate")
app.add_typer(data_app, name="data")
app.add_typer(corpus_app, name="corpus")
app.add_typer(index_app, name="index")
app.add_typer(eval_app, name="eval")


@dataclass(frozen=True, slots=True)
class CorpusBuildSummary:
    """Processing counts returned by ``build_corpus_from_manifest``."""

    collection_name: str
    index_version: str
    documents_total: int
    documents_created: int
    documents_existing: int
    documents_processed: int
    documents_skipped: int
    elements_written: int
    chunks_written: int
    elements_total_seen: int
    chunks_total_seen: int


@dataclass(frozen=True, slots=True)
class IndexBuildSummary:
    """Counts and metadata returned by ``build_dense_index``."""

    collection_name: str
    index_version: str
    model_name: str
    vector_size: int
    collection_created: bool
    chunks_total: int
    points_upserted: int
    points_skipped: int
    cache_hits: int
    embeddings_computed: int
    documents_indexed: int
    qdrant_point_count: int


@dataclass(frozen=True, slots=True)
class IndexVerifySummary:
    """Consistency verification summary returned by ``verify_dense_index``."""

    collection_name: str
    index_version: str
    mysql_chunk_count: int
    qdrant_point_count: int
    missing_in_qdrant: int
    extra_in_qdrant: int
    matched: bool


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Corpus manifest does not exist: {manifest_path}")
    loaded = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected mapping root in corpus manifest: {manifest_path}")
    return loaded


def _register_collection_and_companies(
    doc_repo: DocumentRepository,
    manifest: dict[str, Any],
) -> tuple[str, dict[str, str]]:
    col_block = manifest.get("collection") or {}
    col_name = str(col_block.get("name") or "financebench_mvp_v1").strip()
    collection = doc_repo.ensure_collection(
        name=col_name,
        description=(
            str(col_block["description"]) if col_block.get("description") is not None else None
        ),
        is_public=bool(col_block.get("is_public", True)),
    )

    company_ids_by_cik: dict[str, str] = {}
    for entry in manifest.get("companies") or []:
        if not isinstance(entry, dict):
            continue
        cik = str(entry["cik"]).strip().zfill(10)
        aliases_raw = entry.get("aliases") or []
        aliases = [str(a) for a in aliases_raw]
        company = doc_repo.upsert_company(
            cik=cik,
            ticker=str(entry["ticker"]) if entry.get("ticker") is not None else None,
            name=str(entry["name"]),
            aliases=aliases,
            sector_gics=(
                str(entry["sector_gics"]) if entry.get("sector_gics") is not None else None
            ),
            fiscal_year_end_mmdd=(
                str(entry["fiscal_year_end_mmdd"])
                if entry.get("fiscal_year_end_mmdd") is not None
                else None
            ),
        )
        company_ids_by_cik[cik] = company.id
    return collection.id, company_ids_by_cik


def _process_single_manifest_doc(
    session: Session,
    *,
    collection_id: str,
    company_ids_by_cik: dict[str, str],
    doc_entry: dict[str, Any],
    base_dir: Path,
    settings: Settings,
    tokenizer: TextTokenizer,
    index_version: str,
    dense_model: str,
    chunk_size: int,
    chunk_overlap: int,
    force: bool,
) -> tuple[bool, bool, int, int, int, int]:
    """Register, parse, and chunk one manifest document.

    Returns ``(created, processed, elem_written, chunk_written, elem_total, chunk_total)``.
    """
    doc_repo = DocumentRepository(session)
    chunk_repo = ChunkRepository(session)

    doc_name = str(doc_entry["doc_name"]).strip()
    cik = str(doc_entry["cik"]).strip().zfill(10)
    company_id = company_ids_by_cik.get(cik)
    if company_id is None:
        company = doc_repo.upsert_company(
            cik=cik,
            ticker=str(doc_entry["ticker"]) if doc_entry.get("ticker") is not None else None,
            name=str(doc_entry.get("company_name") or doc_entry.get("company") or cik),
        )
        company_id = company.id
        company_ids_by_cik[cik] = company_id

    raw_path = Path(str(doc_entry["path"]))
    pdf_path = raw_path if raw_path.is_absolute() else (base_dir / raw_path)
    if not pdf_path.is_file():
        raise FileNotFoundError(f"Manifest PDF missing for {doc_name}: {pdf_path}")

    actual_sha256 = _file_sha256(pdf_path)
    expected_sha = str(doc_entry.get("sha256") or "").strip().lower()
    if expected_sha and actual_sha256 != expected_sha:
        raise ValueError(
            f"SHA-256 mismatch for {doc_name} ({pdf_path}): "
            f"expected {expected_sha}, got {actual_sha256}"
        )

    fiscal_year_raw = doc_entry.get("fiscal_year")
    fiscal_year = int(fiscal_year_raw) if fiscal_year_raw is not None else None
    fiscal_period_raw = doc_entry.get("fiscal_period")
    fiscal_period = str(fiscal_period_raw).strip() if fiscal_period_raw is not None else None
    page_count_hint = doc_entry.get("page_count")

    doc, created = doc_repo.register_manifest_document(
        collection_id=collection_id,
        company_id=company_id,
        doc_name=doc_name,
        form_type=str(doc_entry["form"]).strip(),
        fiscal_year=fiscal_year,
        fiscal_period=fiscal_period,
        source="financebench",
        source_url=str(doc_entry["url"]) if doc_entry.get("url") is not None else None,
        source_format="pdf",
        file_sha256=actual_sha256,
        storage_uri=raw_path.as_posix(),
        page_count=int(page_count_hint) if page_count_hint is not None else None,
    )

    existing_elements = doc_repo.list_elements(doc.id)
    existing_chunks = chunk_repo.list_by_document(doc.id, index_version=index_version)
    if (
        not force
        and not created
        and doc.parser_name == PARSER_NAME
        and existing_elements
        and existing_chunks
    ):
        logger.info(
            "corpus_document_skipped",
            doc_name=doc_name,
            document_id=doc.id,
            elements=len(existing_elements),
            chunks=len(existing_chunks),
        )
        return False, False, 0, 0, len(existing_elements), len(existing_chunks)

    run = doc_repo.add_ingestion_run(
        IngestionRun(id=str(uuid4()), document_id=doc.id, status="running")
    )
    try:
        parsed = parse_pdf(pdf_path, max_pages=settings.max_pages)
        elements = parsed.to_document_elements(doc.id)
        persisted_elements = doc_repo.replace_elements(doc.id, elements)

        fixed_chunks = chunk_document_elements(
            persisted_elements,
            tokenizer=tokenizer,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        chunk_models = to_chunk_models(
            doc.id,
            fixed_chunks,
            index_version=index_version,
            dense_model=dense_model,
        )
        persisted_chunks = chunk_repo.replace_for_document(doc.id, index_version, chunk_models)

        doc_repo.update_parse_result(
            doc.id,
            page_count=parsed.page_count,
            parser_name=parsed.parser_name,
            parser_version=parsed.parser_version,
            status="chunking",
            status_detail=f"baseline:{index_version}",
        )
        doc_repo.complete_ingestion_run(
            run.id,
            status="succeeded",
            stats={
                "doc_name": doc_name,
                "page_count": parsed.page_count,
                "empty_pages": parsed.empty_pages,
                "error_pages": parsed.error_pages,
                "element_count": len(persisted_elements),
                "chunk_count": len(persisted_chunks),
                "index_version": index_version,
            },
        )
    except Exception as exc:
        doc_repo.complete_ingestion_run(run.id, status="failed", error=str(exc))
        doc_repo.update_status(doc.id, "failed", status_detail=str(exc))
        raise

    logger.info(
        "corpus_document_built",
        doc_name=doc_name,
        document_id=doc.id,
        created=created,
        pages=parsed.page_count,
        empty_pages=parsed.empty_pages,
        error_pages=parsed.error_pages,
        elements=len(persisted_elements),
        chunks=len(persisted_chunks),
    )
    return (
        created,
        True,
        len(persisted_elements),
        len(persisted_chunks),
        len(persisted_elements),
        len(persisted_chunks),
    )


def build_corpus_from_manifest(
    *,
    manifest_path: Path = DEFAULT_CORPUS_MANIFEST,
    base_dir: Path | None = None,
    index_version: str = BASELINE_INDEX_VERSION,
    dense_model: str = DEFAULT_EMBEDDING_MODEL,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    limit: int | None = None,
    force: bool = False,
    tokenizer: TextTokenizer | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
) -> CorpusBuildSummary:
    """Register manifest filings in MySQL and populate baseline elements and C0 chunks."""
    resolved_settings = settings or get_settings()
    manifest = _load_manifest(manifest_path)
    resolved_base_dir = base_dir if base_dir is not None else Path.cwd()
    doc_entries = [d for d in (manifest.get("documents") or []) if isinstance(d, dict)]
    if limit is not None:
        doc_entries = doc_entries[:limit]

    resolved_tokenizer = tokenizer or load_embedding_tokenizer(
        dense_model,
        settings=resolved_settings,
    )

    col_name = str((manifest.get("collection") or {}).get("name") or "financebench_mvp_v1").strip()
    documents_created = 0
    documents_existing = 0
    documents_processed = 0
    documents_skipped = 0
    elements_written = 0
    chunks_written = 0
    elements_total_seen = 0
    chunks_total_seen = 0

    if session is not None:
        doc_repo = DocumentRepository(session)
        collection_id, company_ids_by_cik = _register_collection_and_companies(doc_repo, manifest)
        for doc_entry in doc_entries:
            created, processed, ew, cw, et, ct = _process_single_manifest_doc(
                session,
                collection_id=collection_id,
                company_ids_by_cik=company_ids_by_cik,
                doc_entry=doc_entry,
                base_dir=resolved_base_dir,
                settings=resolved_settings,
                tokenizer=resolved_tokenizer,
                index_version=index_version,
                dense_model=dense_model,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                force=force,
            )
            documents_created += int(created)
            documents_existing += int(not created)
            documents_processed += int(processed)
            documents_skipped += int(not processed)
            elements_written += ew
            chunks_written += cw
            elements_total_seen += et
            chunks_total_seen += ct
    else:
        with session_scope() as init_session:
            doc_repo = DocumentRepository(init_session)
            collection_id, company_ids_by_cik = _register_collection_and_companies(
                doc_repo, manifest
            )

        for doc_entry in doc_entries:
            with session_scope() as doc_session:
                created, processed, ew, cw, et, ct = _process_single_manifest_doc(
                    doc_session,
                    collection_id=collection_id,
                    company_ids_by_cik=company_ids_by_cik,
                    doc_entry=doc_entry,
                    base_dir=resolved_base_dir,
                    settings=resolved_settings,
                    tokenizer=resolved_tokenizer,
                    index_version=index_version,
                    dense_model=dense_model,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    force=force,
                )
            documents_created += int(created)
            documents_existing += int(not created)
            documents_processed += int(processed)
            documents_skipped += int(not processed)
            elements_written += ew
            chunks_written += cw
            elements_total_seen += et
            chunks_total_seen += ct

    summary = CorpusBuildSummary(
        collection_name=col_name,
        index_version=index_version,
        documents_total=len(doc_entries),
        documents_created=documents_created,
        documents_existing=documents_existing,
        documents_processed=documents_processed,
        documents_skipped=documents_skipped,
        elements_written=elements_written,
        chunks_written=chunks_written,
        elements_total_seen=elements_total_seen,
        chunks_total_seen=chunks_total_seen,
    )
    logger.info(
        "corpus_build_complete",
        collection=summary.collection_name,
        index_version=summary.index_version,
        documents_total=summary.documents_total,
        documents_created=summary.documents_created,
        documents_existing=summary.documents_existing,
        documents_processed=summary.documents_processed,
        documents_skipped=summary.documents_skipped,
        elements_written=summary.elements_written,
        chunks_written=summary.chunks_written,
        elements_total_seen=summary.elements_total_seen,
        chunks_total_seen=summary.chunks_total_seen,
    )
    return summary


def build_dense_index(
    *,
    index_version: str = BASELINE_INDEX_VERSION,
    model_name: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    upsert_batch_size: int = 128,
    collection_id: str | None = None,
    rebuild: bool = False,
    embedder: DenseEmbedder | None = None,
    store: QdrantChunkStore | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
) -> IndexBuildSummary:
    """Embed stored chunks for ``index_version`` and upsert points into Qdrant."""
    resolved_settings = settings or get_settings()
    spec = resolve_index_spec(index_version, dense_model=model_name)

    def _load_records(db_session: Session) -> list[Any]:
        chunk_repo = ChunkRepository(db_session)
        stored_models = chunk_repo.list_dense_models_by_index_version(
            spec.index_version,
            collection_id=collection_id,
        )
        spec.assert_compatible_models(stored_models)
        return chunk_repo.list_index_records(spec.index_version, collection_id=collection_id)

    if session is not None:
        records = _load_records(session)
    else:
        with session_scope() as read_session:
            records = _load_records(read_session)

    resolved_embedder = embedder or DenseEmbedder(
        model_name=spec.dense_model,
        batch_size=batch_size,
        settings=resolved_settings,
    )
    if resolved_embedder.model_name != spec.dense_model:
        raise ValueError(
            f"Embedder model {resolved_embedder.model_name!r} does not match "
            f"index version model {spec.dense_model!r}."
        )

    owns_store = store is None
    resolved_store = store or QdrantChunkStore(settings=resolved_settings)
    try:
        vector_size = resolved_embedder.dimension
        collection_created = resolved_store.ensure_collection(
            spec.collection_name,
            vector_size=vector_size,
        )
        existing_ids = set() if rebuild else resolved_store.list_point_ids(spec.collection_name)
        pending = [rec for rec in records if rec.chunk.id not in existing_ids]
        points_skipped = len(records) - len(pending)

        cache_hits = 0
        embeddings_computed = 0
        points_upserted = 0

        stream_batch = max(batch_size * 4, upsert_batch_size)
        for start in range(0, len(pending), stream_batch):
            slice_records = pending[start : start + stream_batch]
            embed_result = resolved_embedder.embed_texts(
                [rec.chunk.embed_text for rec in slice_records]
            )
            cache_hits += embed_result.cache_hits
            embeddings_computed += embed_result.computed_count

            points = [
                ChunkPoint(
                    chunk_id=rec.chunk.id,
                    dense_vector=vector,
                    payload=build_chunk_payload(
                        chunk_id=rec.chunk.id,
                        document_id=rec.document.id,
                        collection_id=rec.document.collection_id,
                        company_id=rec.document.company_id,
                        ticker=rec.ticker,
                        form_type=rec.document.form_type,
                        fiscal_year=rec.document.fiscal_year,
                        fiscal_period=rec.document.fiscal_period,
                        period_end=rec.document.period_end_date,
                        filed_date=rec.document.filed_date,
                        item_code=rec.chunk.item_code,
                        section_path=rec.chunk.section_path,
                        statement_type=rec.chunk.statement_type,
                        chunk_type=rec.chunk.chunk_type,
                        page_start=rec.chunk.page_start,
                        page_end=rec.chunk.page_end,
                        is_superseded=rec.document.is_superseded,
                        index_version=rec.chunk.index_version,
                    ),
                )
                for rec, vector in zip(slice_records, embed_result.vectors, strict=True)
            ]
            points_upserted += resolved_store.upsert_points(
                spec.collection_name,
                points,
                batch_size=upsert_batch_size,
            )

        distinct_doc_ids = list(dict.fromkeys(rec.document.id for rec in records))
        indexed_timestamp = datetime.now(UTC).replace(tzinfo=None)

        def _mark_indexed(db_session: Session) -> None:
            doc_repo = DocumentRepository(db_session)
            for doc_id in distinct_doc_ids:
                doc_repo.update_status(
                    doc_id,
                    "indexed",
                    status_detail=f"indexed:{spec.index_version}",
                    indexed_at=indexed_timestamp,
                )

        if distinct_doc_ids:
            if session is not None:
                _mark_indexed(session)
            else:
                with session_scope() as write_session:
                    _mark_indexed(write_session)

        qdrant_point_count = resolved_store.count_points(spec.collection_name)
    finally:
        if owns_store:
            resolved_store.close()

    summary = IndexBuildSummary(
        collection_name=spec.collection_name,
        index_version=spec.index_version,
        model_name=spec.dense_model,
        vector_size=vector_size,
        collection_created=collection_created,
        chunks_total=len(records),
        points_upserted=points_upserted,
        points_skipped=points_skipped,
        cache_hits=cache_hits,
        embeddings_computed=embeddings_computed,
        documents_indexed=len(distinct_doc_ids),
        qdrant_point_count=qdrant_point_count,
    )
    logger.info(
        "index_build_complete",
        collection=summary.collection_name,
        index_version=summary.index_version,
        model=summary.model_name,
        vector_size=summary.vector_size,
        chunks_total=summary.chunks_total,
        points_upserted=summary.points_upserted,
        points_skipped=summary.points_skipped,
        cache_hits=summary.cache_hits,
        embeddings_computed=summary.embeddings_computed,
        documents_indexed=summary.documents_indexed,
        qdrant_point_count=summary.qdrant_point_count,
    )
    return summary


def verify_dense_index(
    *,
    index_version: str = BASELINE_INDEX_VERSION,
    collection_id: str | None = None,
    store: QdrantChunkStore | None = None,
    session: Session | None = None,
    settings: Settings | None = None,
) -> IndexVerifySummary:
    """Compare MySQL chunk counts and IDs against Qdrant points for ``index_version``."""
    resolved_settings = settings or get_settings()
    spec = resolve_index_spec(index_version)

    def _load_ids(db_session: Session) -> set[str]:
        return ChunkRepository(db_session).list_ids_by_index_version(
            spec.index_version,
            collection_id=collection_id,
        )

    if session is not None:
        mysql_ids = _load_ids(session)
    else:
        with session_scope() as read_session:
            mysql_ids = _load_ids(read_session)

    owns_store = store is None
    resolved_store = store or QdrantChunkStore(settings=resolved_settings)
    try:
        qdrant_count = resolved_store.count_points(spec.collection_name)
        qdrant_ids = resolved_store.list_point_ids(spec.collection_name)
    finally:
        if owns_store:
            resolved_store.close()

    missing = len(mysql_ids - qdrant_ids)
    extra = len(qdrant_ids - mysql_ids)
    matched = len(mysql_ids) == qdrant_count and missing == 0 and extra == 0

    summary = IndexVerifySummary(
        collection_name=spec.collection_name,
        index_version=spec.index_version,
        mysql_chunk_count=len(mysql_ids),
        qdrant_point_count=qdrant_count,
        missing_in_qdrant=missing,
        extra_in_qdrant=extra,
        matched=matched,
    )
    logger.info(
        "index_verify_complete",
        collection=summary.collection_name,
        index_version=summary.index_version,
        mysql_chunk_count=summary.mysql_chunk_count,
        qdrant_point_count=summary.qdrant_point_count,
        missing_in_qdrant=summary.missing_in_qdrant,
        extra_in_qdrant=summary.extra_in_qdrant,
        matched=summary.matched,
    )
    return summary


@app.callback()
def _init_cli() -> None:
    """Initialize structured logging from settings."""
    settings = get_settings()
    configure_logging(level=settings.log_level)


@data_app.command("fetch-financebench")
def fetch_financebench_cmd(
    dest: Annotated[
        Path | None,
        typer.Option("--dest", help="Destination directory for FinanceBench files."),
    ] = None,
    force_download: Annotated[
        bool,
        typer.Option("--force-download", help="Re-download FinanceBench archive even if cached."),
    ] = False,
    no_db: Annotated[
        bool,
        typer.Option("--no-db", help="Download and normalize files without writing to MySQL."),
    ] = False,
) -> None:
    """Download the FinanceBench open sample and load questions into MySQL."""
    summary = fetch_and_load_financebench(
        dest_dir=dest,
        force_download=force_download,
        load_db=not no_db,
    )
    typer.echo(
        f"FinanceBench ready at {summary.paths.root_dir}: "
        f"questions={summary.question_count}, "
        f"documents={summary.document_count}, "
        f"pdfs={summary.pdf_count}, "
        f"multi_evidence={summary.multi_evidence_count}, "
        f"db_questions={summary.db_question_count}"
    )


@corpus_app.command("build")
def build_corpus_cmd(
    manifest: Annotated[
        Path,
        typer.Option("--manifest", help="Path to corpus YAML manifest."),
    ] = DEFAULT_CORPUS_MANIFEST,
    index_version: Annotated[
        str,
        typer.Option("--index-version", help="Index version tag stored on chunks."),
    ] = BASELINE_INDEX_VERSION,
    dense_model: Annotated[
        str,
        typer.Option("--dense-model", help="Embedding model whose tokenizer defines C0 tokens."),
    ] = DEFAULT_EMBEDDING_MODEL,
    chunk_size: Annotated[
        int,
        typer.Option("--chunk-size", help="Maximum tokens per fixed chunk."),
    ] = DEFAULT_CHUNK_SIZE,
    chunk_overlap: Annotated[
        int,
        typer.Option("--chunk-overlap", help="Overlapping tokens between consecutive chunks."),
    ] = DEFAULT_CHUNK_OVERLAP,
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="Optional cap on number of manifest documents to process."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Re-parse and replace elements/chunks even if already built."),
    ] = False,
) -> None:
    """Register manifest filings and store baseline page elements and C0 chunks."""
    summary = build_corpus_from_manifest(
        manifest_path=manifest,
        index_version=index_version,
        dense_model=dense_model,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        limit=limit,
        force=force,
    )
    typer.echo(
        f"Corpus build complete ({summary.collection_name}, {summary.index_version}): "
        f"docs={summary.documents_total} "
        f"(created={summary.documents_created}, existing={summary.documents_existing}, "
        f"processed={summary.documents_processed}, skipped={summary.documents_skipped}), "
        f"elements_written={summary.elements_written} (total={summary.elements_total_seen}), "
        f"chunks_written={summary.chunks_written} (total={summary.chunks_total_seen})"
    )


@index_app.command("build")
def build_index_cmd(
    index_version: Annotated[
        str,
        typer.Option("--index-version", help="Index version tag to build in Qdrant."),
    ] = BASELINE_INDEX_VERSION,
    model: Annotated[
        str | None,
        typer.Option("--model", help="Optional embedding model override for custom versions."),
    ] = None,
    batch_size: Annotated[
        int,
        typer.Option("--batch-size", help="Embedding batch size."),
    ] = DEFAULT_BATCH_SIZE,
    rebuild: Annotated[
        bool,
        typer.Option("--rebuild", help="Re-upsert all chunks (still reusing cached embeddings)."),
    ] = False,
) -> None:
    """Embed chunks from MySQL and upsert dense vectors into Qdrant."""
    summary = build_dense_index(
        index_version=index_version,
        model_name=model,
        batch_size=batch_size,
        rebuild=rebuild,
    )
    typer.echo(
        f"Index build complete ({summary.collection_name}, dim={summary.vector_size}): "
        f"chunks={summary.chunks_total}, upserted={summary.points_upserted}, "
        f"skipped={summary.points_skipped}, cache_hits={summary.cache_hits}, "
        f"computed={summary.embeddings_computed}, qdrant_points={summary.qdrant_point_count}"
    )


@index_app.command("verify")
def verify_index_cmd(
    index_version: Annotated[
        str,
        typer.Option("--index-version", help="Index version tag to verify against MySQL."),
    ] = BASELINE_INDEX_VERSION,
) -> None:
    """Verify Qdrant collection point count and IDs match MySQL chunks."""
    summary = verify_dense_index(index_version=index_version)
    typer.echo(
        f"Index verify ({summary.collection_name}): "
        f"mysql_chunks={summary.mysql_chunk_count}, "
        f"qdrant_points={summary.qdrant_point_count}, "
        f"missing={summary.missing_in_qdrant}, "
        f"extra={summary.extra_in_qdrant}, "
        f"matched={summary.matched}"
    )
    if not summary.matched:
        raise typer.Exit(code=1)


@app.command("ask")
def ask_cmd(
    question: Annotated[
        str,
        typer.Argument(help="Financial question to answer from indexed filings."),
    ],
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to pipeline YAML config."),
    ] = DEFAULT_BASELINE_CONFIG_PATH,
    mode: Annotated[
        str,
        typer.Option("--mode", help="LLM mode: live, replay, or record."),
    ] = "live",
    top_k: Annotated[
        int | None,
        typer.Option("--top-k", help="Optional override for retrieved chunk count."),
    ] = None,
    show_chunks: Annotated[
        bool,
        typer.Option("--show-chunks", help="Print retrieved chunk IDs, scores, and pages."),
    ] = False,
) -> None:
    """Answer a financial question using the configured Filing Analyst pipeline."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in ("live", "replay", "record"):
        typer.echo(f"Unsupported --mode {mode!r}; expected live, replay, or record.", err=True)
        raise typer.Exit(code=2)
    llm_mode: LLMMode = normalized_mode  # type: ignore[assignment]

    spec = load_pipeline_config(config)
    try:
        with BaselinePipeline.from_config(spec, mode=llm_mode) as pipeline:
            result = pipeline.run(question, source="cli", top_k=top_k)
    except LLMClientError as exc:
        typer.echo(f"LLM execution error ({llm_mode} mode): {exc}", err=True)
        raise typer.Exit(code=1) from exc

    status_line = f"Status: {result.answer_status}"
    if result.refusal_code:
        status_line += f" ({result.refusal_code})"
    typer.echo(status_line)
    typer.echo("")
    typer.echo(result.answer_text)

    if result.citations:
        typer.echo("")
        typer.echo("Citations:")
        for cit in result.citations:
            if cit.page_start is not None and cit.page_end is not None:
                page_label = (
                    f"p. {cit.page_start}"
                    if cit.page_start == cit.page_end
                    else f"pp. {cit.page_start}-{cit.page_end}"
                )
            else:
                page_label = "page n/a"
            typer.echo(f"- [{cit.doc_name}, {page_label}] (chunk_id={cit.chunk_id})")

    if show_chunks and result.retrieval.chunks:
        typer.echo("")
        typer.echo("Retrieved chunks:")
        for chunk in result.retrieval.chunks:
            typer.echo(
                f"  #{chunk.rank} score={chunk.score:.4f} {chunk.doc_name} "
                f"pp.{chunk.page_start}-{chunk.page_end} chunk_id={chunk.chunk_id}"
            )

    typer.echo("")
    typer.echo(
        f"Trace: query_log_id={result.query_log_id}, "
        f"cached={result.generation.cached}, "
        f"retrieval_ms={result.latency_ms['retrieval_ms']}, "
        f"generation_ms={result.latency_ms['generation_ms']}, "
        f"total_ms={result.latency_ms['total_ms']}"
    )


@calibrate_app.command("sample")
def calibrate_sample_cmd(
    input_path: Annotated[
        Path,
        typer.Option("--input", "-i", help="Source JSONL containing judge-graded items."),
    ],
    output_path: Annotated[
        Path,
        typer.Option("--output", "-o", help="Output JSONL path for human annotation."),
    ],
    sample_size: Annotated[
        int,
        typer.Option("--n", help="Number of items to sample (minimum 30 recommended)."),
    ] = MIN_CALIBRATION_ITEMS,
    disagreements: Annotated[
        int,
        typer.Option("--disagreements", help="Minimum disagreement-hinted items to prioritize."),
    ] = 10,
    seed: Annotated[
        int,
        typer.Option("--seed", help="Deterministic sampling seed."),
    ] = 42,
) -> None:
    """Sample judge-graded items into an annotation JSONL file for human labelling."""
    if not input_path.is_file():
        typer.echo(f"Input JSONL not found: {input_path}", err=True)
        raise typer.Exit(code=1)

    pool: list[CalibrationSampleItem] = []
    for raw_line in input_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        row = json.loads(line)
        pool.append(
            CalibrationSampleItem(
                item_id=str(row["item_id"]),
                question=str(row.get("question") or ""),
                gold_answer=str(row.get("gold_answer") or ""),
                system_answer=str(row.get("system_answer") or ""),
                judge_verdict=row["judge_verdict"],
                judge_reason=str(row.get("judge_reason") or ""),
                judge_confidence=float(row.get("judge_confidence") or 0.0),
                human_label=None,
                disagreement_hint=bool(row.get("disagreement_hint", False)),
                notes=str(row.get("notes") or ""),
            )
        )

    sampled = sample_for_calibration(
        pool,
        sample_size=sample_size,
        min_disagreement_target=disagreements,
        seed=seed,
    )
    export_calibration_jsonl(sampled, output_path)
    typer.echo(f"Exported {len(sampled)} calibration items to {output_path}")


@calibrate_app.command("score")
def calibrate_score_cmd(
    input_path: Annotated[
        Path,
        typer.Option("--input", "-i", help="Human-annotated calibration JSONL file."),
    ],
) -> None:
    """Compute agreement and Cohen's kappa from human-labelled calibration JSONL."""
    try:
        items = import_human_labels_jsonl(input_path, require_min_items=True)
        report = compute_calibration_metrics(items, require_min_items=True)
    except (FileNotFoundError, CalibrationError) as exc:
        typer.echo(f"Calibration error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"Calibration ({report.total_items} items): "
        f"agreement={report.percent_agreement:.4f} "
        f"({report.agreement_count}/{report.total_items}), "
        f"expected={report.expected_agreement:.4f}, "
        f"cohens_kappa={report.cohens_kappa:.4f}, "
        f"passes_target={report.passes_kappa_target}"
    )
    typer.echo(f"Confusion matrix: {json.dumps(report.confusion_matrix)}")


def _format_ci_line(label: str, block: dict[str, Any] | None, *, as_percent: bool = True) -> str:
    if not block:
        return f"  {label}: n/a"
    trials = block.get("trials", block.get("count", 0))
    if not trials:
        return f"  {label}: n/a (n=0)"
    pt = float(block.get("point", 0.0))
    lo = float(block.get("ci_lower", pt))
    hi = float(block.get("ci_upper", pt))
    if as_percent:
        return f"  {label}: {pt * 100:.1f}% [95% CI: {lo * 100:.1f}%, {hi * 100:.1f}%] (n={trials})"
    return f"  {label}: {pt:.3f} [95% CI: {lo:.3f}, {hi:.3f}] (n={trials})"


@eval_app.command("run")
def eval_run_cmd(
    config: Annotated[
        Path,
        typer.Option("--config", "-c", help="Path to pipeline YAML config."),
    ] = DEFAULT_BASELINE_CONFIG_PATH,
    dataset: Annotated[
        str,
        typer.Option("--dataset", help="Evaluation dataset name in MySQL."),
    ] = "financebench_open",
    dataset_version: Annotated[
        str,
        typer.Option("--dataset-version", help="Evaluation dataset version."),
    ] = "v1",
    split: Annotated[
        str,
        typer.Option("--split", help="Dataset split to evaluate: dev, test, or all."),
    ] = "dev",
    mode: Annotated[
        str,
        typer.Option("--mode", help="LLM execution mode: live, replay, or record."),
    ] = "replay",
    max_concurrency: Annotated[
        int,
        typer.Option("--max-concurrency", help="Maximum concurrent evaluation workers."),
    ] = 1,
    resume_run_id: Annotated[
        str | None,
        typer.Option("--resume-run-id", help="Resume an existing interrupted evaluation run ID."),
    ] = None,
    force_test: Annotated[
        bool,
        typer.Option(
            "--force-test",
            help="Explicitly override the one-shot test-split execution guard.",
        ),
    ] = False,
    max_questions: Annotated[
        int | None,
        typer.Option("--max-questions", help="Optional limit on questions evaluated."),
    ] = None,
    request_delay: Annotated[
        float,
        typer.Option(
            "--request-delay",
            min=0.0,
            help="Minimum delay in seconds between live Groq API requests.",
        ),
    ] = 0.0,
    max_retries: Annotated[
        int,
        typer.Option(
            "--max-retries",
            min=0,
            help="Maximum bounded transient retries per LLM call.",
        ),
    ] = 2,
    repair_retries: Annotated[
        int,
        typer.Option(
            "--repair-retries",
            min=0,
            help="Maximum JSON schema repair retries per structured LLM call.",
        ),
    ] = 1,
    use_judge: Annotated[
        bool,
        typer.Option("--use-judge", help="Enable LLM correctness and faithfulness judges."),
    ] = False,
    judge_calibrated: Annotated[
        bool,
        typer.Option(
            "--judge-calibrated",
            help="Mark judge output as calibrated (requires >= 30 human labels / U-04).",
        ),
    ] = False,
    notes: Annotated[
        str | None,
        typer.Option("--notes", help="Optional run notes persisted to eval_runs.notes."),
    ] = None,
    write_report: Annotated[
        bool,
        typer.Option(
            "--write-report/--no-write-report",
            help="Write report.md, results.csv, and summary.json after completion.",
        ),
    ] = True,
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", help="Parent directory for run reports."),
    ] = DEFAULT_REPORTS_DIR,
) -> None:
    """Execute a resumable evaluation run on a frozen split and persist metrics."""
    normalized_mode = mode.strip().lower()
    if normalized_mode not in ("live", "replay", "record"):
        typer.echo(f"Unsupported --mode {mode!r}; expected live, replay, or record.", err=True)
        raise typer.Exit(code=2)
    llm_mode: LLMMode = normalized_mode  # type: ignore[assignment]

    spec = load_pipeline_config(config)
    try:
        shared_provider = (
            create_llm_provider(
                spec.generation.provider,
                min_request_interval_s=request_delay,
            )
            if llm_mode != "replay"
            else None
        )
        judge_obj: CorrectnessJudge | None = None
        faith_obj: FaithfulnessEvaluator | None = None
        judge_model_name: str | None = None
        if use_judge:
            judge_client = LLMClient(
                shared_provider,
                cache=MySqlLlmCache(create_session_factory()),
                mode=llm_mode,
                provider_name=spec.generation.provider,
                max_retries=max_retries,
                repair_retries=repair_retries,
            )
            judge_model_name = spec.generation.model
            judge_obj = CorrectnessJudge(judge_client, model=judge_model_name)
            faith_obj = FaithfulnessEvaluator(judge_client, model=judge_model_name)

        with BaselinePipeline.from_config(
            spec,
            mode=llm_mode,
            provider=shared_provider,
            persist_logs=True,
            min_request_interval_s=request_delay,
            max_retries=max_retries,
            repair_retries=repair_retries,
        ) as pipeline:
            output = run_evaluation(
                dataset_name=dataset,
                dataset_version=dataset_version,
                split=split,
                config=spec,
                question_runner=lambda item: pipeline.run(
                    item.question,
                    source="eval",
                ),
                llm_mode=llm_mode,
                max_concurrency=max_concurrency,
                resume_run_id=resume_run_id,
                force_test=force_test,
                correctness_judge=judge_obj,
                faithfulness_evaluator=faith_obj,
                judge_calibrated=judge_calibrated,
                judge_model=judge_model_name,
                notes=notes,
                max_questions=max_questions,
            )
    except (TestSplitGuardError, ValueError, FileNotFoundError, LLMClientError) as exc:
        typer.echo(f"Evaluation error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    summary = output.summary
    ret = summary.get("retrieval", {})
    corr = summary.get("correctness", {})
    refs = summary.get("refusals", {})
    lat = summary.get("latency_ms", {})
    counts = summary.get("counts", {})

    typer.echo(f"Run ID: {output.run_id}")
    typer.echo(
        f"Dataset: {summary.get('dataset')} (split={summary.get('split')}) · "
        f"status={output.status} · completed={counts.get('completed', 0)} · "
        f"errors={counts.get('errors', 0)}"
    )
    if summary.get("uncalibrated_judge_notice"):
        typer.echo(f"Notice: {summary['uncalibrated_judge_notice']}")
    typer.echo(_format_ci_line("Doc Recall@5", ret.get("doc_recall_at_5")))
    typer.echo(_format_ci_line("Page Hit@5", ret.get("page_hit_at_5")))
    typer.echo(_format_ci_line("Page Hit@10", ret.get("page_hit_at_10")))
    typer.echo(_format_ci_line("MRR", ret.get("mrr"), as_percent=False))
    typer.echo(_format_ci_line("Numeric Correctness", corr.get("numeric")))
    typer.echo(_format_ci_line("Correct Refusal Rate", refs.get("correct_refusal_rate")))
    typer.echo(
        f"  Latency (ms): p50={lat.get('p50', 0.0):.1f}, "
        f"p95={lat.get('p95', 0.0):.1f}, mean={lat.get('mean', 0.0):.1f}"
    )

    if write_report:
        with session_scope() as session:
            md_path, csv_path, summary_path = write_eval_report(
                session,
                output.run_id,
                output_dir=output_dir / output.run_id,
            )
        typer.echo(f"Report written: {md_path}, {csv_path}, {summary_path}")


@eval_app.command("report")
def eval_report_cmd(
    run_id: Annotated[str, typer.Argument(help="Evaluation run ID in eval_runs.")],
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", "-o", help="Target directory for report artifacts."),
    ] = None,
) -> None:
    """Write Markdown, CSV, and JSON summary reports for an evaluation run."""
    with session_scope() as session:
        try:
            md_path, csv_path, summary_path = write_eval_report(
                session,
                run_id,
                output_dir=output_dir,
            )
        except ValueError as exc:
            typer.echo(f"Report error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    typer.echo(f"Report written for run {run_id}:")
    typer.echo(f"  Markdown: {md_path}")
    typer.echo(f"  CSV:      {csv_path}")
    typer.echo(f"  Summary:  {summary_path}")


@eval_app.command("compare")
def eval_compare_cmd(
    run_a: Annotated[str, typer.Argument(help="Baseline run ID.")],
    run_b: Annotated[str, typer.Argument(help="Candidate run ID.")],
    n_resamples: Annotated[
        int,
        typer.Option("--n-resamples", help="Bootstrap resample count."),
    ] = 10_000,
    seed: Annotated[int, typer.Option("--seed", help="Deterministic bootstrap seed.")] = 42,
) -> None:
    """Compare two evaluation runs on common questions with bootstrap CIs and McNemar tests."""
    with session_scope() as session:
        try:
            comparison = compare_eval_runs(
                session,
                run_a,
                run_b,
                n_resamples=n_resamples,
                seed=seed,
            )
        except ValueError as exc:
            typer.echo(f"Compare error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    typer.echo(
        f"Comparison {run_a} -> {run_b} "
        f"(split={comparison['split']}, n={comparison['common_questions']}):"
    )
    metrics = comparison.get("metrics", {})
    for name, block in metrics.items():
        if not isinstance(block, dict):
            continue
        delta = float(block.get("delta_mean", 0.0))
        lo = float(block.get("ci_lower", delta))
        hi = float(block.get("ci_upper", delta))
        pairs = int(block.get("n_pairs", 0))
        line = f"  {name}: delta={delta:+.4f} [95% CI: {lo:+.4f}, {hi:+.4f}] (n={pairs})"
        mcnemar = block.get("mcnemar")
        if isinstance(mcnemar, dict):
            line += (
                f" | McNemar p={float(mcnemar.get('exact_p_value', 1.0)):.4f} "
                f"(only_a={mcnemar.get('b_only_a', 0)}, "
                f"only_b={mcnemar.get('c_only_b', 0)})"
            )
        typer.echo(line)

    parity = comparison.get("output_parity")
    if isinstance(parity, dict):
        matched = int(parity.get("exact_matches", 0))
        compared = int(parity.get("compared_questions", 0))
        mismatch_count = int(parity.get("mismatch_count", 0))
        typer.echo(
            f"  Exact output parity (answer_text, answer_status, citations, refusal_outcome): "
            f"{matched}/{compared} matches (mismatches={mismatch_count})"
        )


@eval_app.command("gate")
def eval_gate_cmd(
    candidate_run_id: Annotated[str, typer.Argument(help="Candidate evaluation run ID.")],
    baseline_run_id: Annotated[
        str | None,
        typer.Option("--baseline-run-id", help="Baseline run ID in eval_runs."),
    ] = None,
    baseline_manifest: Annotated[
        Path,
        typer.Option(
            "--baseline-manifest",
            help="Frozen baseline manifest JSON when --baseline-run-id is omitted.",
        ),
    ] = Path("eval/baselines/main.json"),
) -> None:
    """Run Section 9.5 regression gate comparing candidate run against baseline."""
    with session_scope() as session:
        repo = EvalRepository(session)
        cand_run = repo.get_run(candidate_run_id)
        if cand_run is None or cand_run.summary is None:
            typer.echo(f"Candidate run or summary not found: {candidate_run_id}", err=True)
            raise typer.Exit(code=1)
        cand_summary = dict(cand_run.summary)

        base_summary: dict[str, Any] | None = None
        if baseline_run_id is not None:
            base_run = repo.get_run(baseline_run_id)
            if base_run is None or base_run.summary is None:
                typer.echo(f"Baseline run or summary not found: {baseline_run_id}", err=True)
                raise typer.Exit(code=1)
            base_summary = dict(base_run.summary)
        else:
            if not baseline_manifest.is_file():
                typer.echo(f"Baseline manifest not found: {baseline_manifest}", err=True)
                raise typer.Exit(code=1)
            manifest_data = json.loads(baseline_manifest.read_text(encoding="utf-8"))
            ref_run_id = manifest_data.get("primary_run_id") or manifest_data.get("test_run_id")
            if ref_run_id:
                base_run = repo.get_run(str(ref_run_id))
                if base_run is not None and base_run.summary is not None:
                    base_summary = dict(base_run.summary)
            if base_summary is None and isinstance(manifest_data.get("summary"), dict):
                base_summary = dict(manifest_data["summary"])

        if base_summary is None:
            typer.echo("Could not resolve baseline summary from DB or manifest.", err=True)
            raise typer.Exit(code=1)

    report = evaluate_regression_gate(
        baseline_summary=base_summary,
        candidate_summary=cand_summary,
    )
    typer.echo(f"Regression Gate: {'PASS' if report.passed else 'FAIL'}")
    for check in report.checks:
        state = "PASS" if check.passed else "FAIL"
        typer.echo(
            f"  [{state}] {check.metric}: baseline={check.baseline_value:.4f}, "
            f"candidate={check.candidate_value:.4f}, delta={check.delta:+.4f} "
            f"({check.threshold_description})"
        )
    if not report.passed:
        raise typer.Exit(code=1)


@eval_app.command("failures")
def eval_failures_cmd(
    run_id: Annotated[str, typer.Argument(help="Evaluation run ID in eval_runs.")],
) -> None:
    """List failed, errored, or missed questions for an evaluation run."""
    with session_scope() as session:
        repo = EvalRepository(session)
        run = repo.get_run(run_id)
        if run is None:
            typer.echo(f"Eval run not found: {run_id}", err=True)
            raise typer.Exit(code=1)
        results = repo.list_results(run_id)
        q_ids = [r.question_id for r in results]
        q_map: dict[str, EvalQuestion] = {}
        if q_ids:
            q_rows = list(
                session.execute(select(EvalQuestion).where(EvalQuestion.id.in_(q_ids))).scalars()
            )
            q_map = {q.id: q for q in q_rows}

    failing_rows: list[
        tuple[str, str | None, str | None, str | None, str | None, float | None, str | None]
    ] = []
    for r in results:
        ret = r.retrieval or {}
        ph10_raw = ret.get("page_hit_at_10")
        ph10 = float(ph10_raw) if ph10_raw is not None else None
        is_fail = (
            r.answer_status == "error"
            or r.correctness == "incorrect"
            or r.refusal_outcome in ("over_refusal", "hallucinated_answer")
            or (ret.get("status") == "evaluated" and ph10 is not None and ph10 < 0.5)
            or r.failure_category is not None
        )
        if is_fail:
            q = q_map.get(r.question_id)
            ext_id = q.external_id if q is not None else r.question_id
            err_raw = (r.judge_raw or {}).get("error")
            err_msg = str(err_raw) if err_raw else None
            failing_rows.append(
                (
                    ext_id,
                    r.answer_status,
                    r.correctness,
                    r.refusal_outcome,
                    r.failure_category,
                    ph10,
                    err_msg,
                )
            )

    typer.echo(f"Failures for run {run_id}: {len(failing_rows)}/{len(results)}")
    for ext_id, ans_status, corr, ref_out, fcat, ph10, err in failing_rows:
        typer.echo(
            f"  - {ext_id}: status={ans_status}, correctness={corr}, "
            f"refusal={ref_out}, page_hit@10={ph10}, category={fcat}, error={err}"
        )


if __name__ == "__main__":
    app()
