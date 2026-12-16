"""Integration tests for MySQL 8.4 MVP schema, constraints, migrations, and repositories."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from filing_analyst.db.models import (
    Chunk,
    Collection,
    Company,
    Document,
    DocumentElement,
    EvalDataset,
    EvalQuestion,
    IngestionRun,
    PipelineConfig,
    QueryLog,
    User,
)
from filing_analyst.db.repositories import (
    ChunkRepository,
    DocumentRepository,
    QueryLogRepository,
)
from filing_analyst.db.session import create_db_engine, create_session_factory

EXPECTED_MVP_TABLES = {
    "users",
    "collections",
    "companies",
    "pipeline_configs",
    "documents",
    "ingestion_runs",
    "document_elements",
    "chunks",
    "query_logs",
    "llm_cache",
    "eval_datasets",
    "eval_questions",
    "eval_runs",
    "eval_results",
}


@pytest.fixture(scope="module")
def db_engine() -> Iterator[Engine]:
    engine = create_db_engine()
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def session_factory(db_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(db_engine)


def _uid() -> str:
    return str(uuid4())


@pytest.mark.integration
def test_schema_tables_collations_and_no_timestamp(db_engine: Engine) -> None:
    inspector = inspect(db_engine)
    tables = set(inspector.get_table_names())
    missing = EXPECTED_MVP_TABLES - tables
    assert not missing, f"Missing MVP tables: {sorted(missing)}"

    with db_engine.connect() as conn:
        timestamp_cols = conn.execute(
            text(
                "SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND DATA_TYPE = 'timestamp'"
            )
        ).fetchall()
        assert timestamp_cols == [], f"Found disallowed TIMESTAMP columns: {timestamp_cols}"

        hash_collations = conn.execute(
            text(
                "SELECT TABLE_NAME, COLUMN_NAME, COLLATION_NAME "
                "FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND ("
                "(TABLE_NAME = 'documents' AND COLUMN_NAME = 'file_sha256') OR "
                "(TABLE_NAME = 'chunks' AND COLUMN_NAME = 'content_hash') OR "
                "(TABLE_NAME = 'pipeline_configs' AND COLUMN_NAME = 'config_hash') OR "
                "(TABLE_NAME = 'llm_cache' AND COLUMN_NAME = 'cache_key')"
                ")"
            )
        ).fetchall()
        assert len(hash_collations) == 4
        for table_name, col_name, collation_name in hash_collations:
            assert collation_name == "utf8mb4_bin", (
                f"{table_name}.{col_name} expected utf8mb4_bin, got {collation_name}"
            )

        idx_rows = conn.execute(text("SHOW INDEX FROM `query_logs`")).fetchall()
        idx_names = {row[2] for row in idx_rows}
        assert {"idx_query_logs_created", "idx_query_logs_user", "idx_query_logs_status"} <= (
            idx_names
        )


@pytest.mark.integration
def test_duplicate_sha_rejected(session_factory: sessionmaker[Session]) -> None:
    col_id = _uid()
    comp_id = _uid()
    doc1_id = _uid()
    doc2_id = _uid()
    sha = "a" * 64

    with session_factory() as session:
        session.add(Collection(id=col_id, name=f"col-{col_id}"))
        session.add(Company(id=comp_id, cik=col_id[:10], name="Test Corp"))
        session.commit()

    try:
        with session_factory() as session:
            repo = DocumentRepository(session)
            repo.create(
                Document(
                    id=doc1_id,
                    collection_id=col_id,
                    company_id=comp_id,
                    doc_name="doc1.pdf",
                    form_type="10-K",
                    source="financebench",
                    source_format="pdf",
                    file_sha256=sha.upper(),
                    storage_uri="data/raw/aa/doc1.pdf",
                )
            )
            session.commit()

        with session_factory() as session:
            repo = DocumentRepository(session)
            with pytest.raises(IntegrityError):
                repo.create(
                    Document(
                        id=doc2_id,
                        collection_id=col_id,
                        company_id=comp_id,
                        doc_name="doc2.pdf",
                        form_type="10-K",
                        source="financebench",
                        source_format="pdf",
                        file_sha256=sha,
                        storage_uri="data/raw/aa/doc2.pdf",
                    )
                )
            session.rollback()
    finally:
        with session_factory() as session:
            session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": doc1_id})
            session.execute(text("DELETE FROM companies WHERE id = :id"), {"id": comp_id})
            session.execute(text("DELETE FROM collections WHERE id = :id"), {"id": col_id})
            session.commit()


@pytest.mark.integration
def test_check_constraints_reject_bad_enums(session_factory: sessionmaker[Session]) -> None:
    col_id = _uid()
    comp_id = _uid()

    with session_factory() as session:
        session.add(Collection(id=col_id, name=f"col-{col_id}"))
        session.add(Company(id=comp_id, cik=col_id[:10], name="Enum Corp"))
        session.commit()

    try:
        with session_factory() as session:
            session.add(User(id=_uid(), email=f"bad-{_uid()}@example.com", role="hacker"))
            with pytest.raises((IntegrityError, OperationalError)) as exc_user:
                session.commit()
            assert "3819" in str(exc_user.value)
            session.rollback()

        with session_factory() as session:
            session.add(
                Document(
                    id=_uid(),
                    collection_id=col_id,
                    company_id=comp_id,
                    doc_name="bad_form.pdf",
                    form_type="INVALID",
                    source="upload",
                    source_format="pdf",
                    file_sha256="b" * 64,
                    storage_uri="data/raw/bb/bad.pdf",
                )
            )
            with pytest.raises((IntegrityError, OperationalError)) as exc_doc:
                session.commit()
            assert "3819" in str(exc_doc.value)
            session.rollback()

        with session_factory() as session:
            session.add(
                QueryLog(
                    id=_uid(),
                    question="What was revenue?",
                    answer_status="maybe",
                )
            )
            with pytest.raises((IntegrityError, OperationalError)) as exc_qlog:
                session.commit()
            assert "3819" in str(exc_qlog.value)
            session.rollback()
    finally:
        with session_factory() as session:
            session.execute(text("DELETE FROM companies WHERE id = :id"), {"id": comp_id})
            session.execute(text("DELETE FROM collections WHERE id = :id"), {"id": col_id})
            session.commit()


@pytest.mark.integration
def test_foreign_key_violation_rejected(session_factory: sessionmaker[Session]) -> None:
    with session_factory() as session:
        session.add(
            Document(
                id=_uid(),
                collection_id=_uid(),
                company_id=_uid(),
                doc_name="orphan.pdf",
                form_type="10-K",
                source="upload",
                source_format="pdf",
                file_sha256="c" * 64,
                storage_uri="data/raw/cc/orphan.pdf",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()


@pytest.mark.integration
def test_cascade_delete_document_and_eval_dataset(
    session_factory: sessionmaker[Session],
) -> None:
    col_id = _uid()
    comp_id = _uid()
    doc_id = _uid()
    elem_id = _uid()
    chunk_id = _uid()
    run_id = _uid()
    ds_id = _uid()
    q_id = _uid()

    with session_factory() as session:
        session.add(Collection(id=col_id, name=f"col-{col_id}"))
        session.add(Company(id=comp_id, cik=col_id[:10], name="Cascade Corp"))
        session.add(
            Document(
                id=doc_id,
                collection_id=col_id,
                company_id=comp_id,
                doc_name="cascade.pdf",
                form_type="10-K",
                source="financebench",
                source_format="pdf",
                file_sha256="d" * 64,
                storage_uri="data/raw/dd/cascade.pdf",
            )
        )
        session.flush()
        session.add(
            DocumentElement(
                id=elem_id,
                document_id=doc_id,
                ordinal=0,
                element_type="paragraph",
                page_no=1,
                text="Sample paragraph",
            )
        )
        session.add(
            Chunk(
                id=chunk_id,
                document_id=doc_id,
                index_version="idx_v1",
                chunk_index=0,
                chunk_type="text",
                text="Sample chunk",
                embed_text="Cascade Corp | Sample chunk",
                content_hash="e" * 64,
                dense_model="BAAI/bge-base-en-v1.5",
            )
        )
        session.add(IngestionRun(id=run_id, document_id=doc_id))
        session.add(EvalDataset(id=ds_id, name=f"ds-{ds_id}", version="v1"))
        session.flush()
        session.add(
            EvalQuestion(
                id=q_id,
                dataset_id=ds_id,
                external_id="q-1",
                split="dev",
                question="What was net sales?",
                answer_type="numeric",
                answerable=True,
            )
        )
        session.commit()

    try:
        with session_factory() as session:
            doc = session.get(Document, doc_id)
            assert doc is not None
            session.delete(doc)

            ds = session.get(EvalDataset, ds_id)
            assert ds is not None
            session.delete(ds)
            session.commit()

        with session_factory() as session:
            assert session.get(DocumentElement, elem_id) is None
            assert session.get(Chunk, chunk_id) is None
            assert session.get(IngestionRun, run_id) is None
            assert session.get(EvalQuestion, q_id) is None
    finally:
        with session_factory() as session:
            session.execute(text("DELETE FROM eval_datasets WHERE id = :id"), {"id": ds_id})
            session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": doc_id})
            session.execute(text("DELETE FROM companies WHERE id = :id"), {"id": comp_id})
            session.execute(text("DELETE FROM collections WHERE id = :id"), {"id": col_id})
            session.commit()


@pytest.mark.integration
def test_json_expression_defaults_from_raw_sql(db_engine: Engine) -> None:
    col_id = _uid()
    comp_id = _uid()
    doc_id = _uid()
    chunk_id = _uid()
    run_id = _uid()

    with db_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO `collections` (`id`, `name`) VALUES (:id, :name)"),
            {"id": col_id, "name": f"col-{col_id}"},
        )
        conn.execute(
            text("INSERT INTO `companies` (`id`, `cik`, `name`) VALUES (:id, :cik, :name)"),
            {"id": comp_id, "cik": col_id[:10], "name": "Default Corp"},
        )
        conn.execute(
            text(
                "INSERT INTO `documents` (`id`, `collection_id`, `company_id`, `doc_name`, "
                "`form_type`, `source`, `source_format`, `file_sha256`, `storage_uri`) "
                "VALUES (:id, :col, :comp, :name, '10-K', 'financebench', 'pdf', :sha, :uri)"
            ),
            {
                "id": doc_id,
                "col": col_id,
                "comp": comp_id,
                "name": "defaults.pdf",
                "sha": "f" * 64,
                "uri": "data/raw/ff/defaults.pdf",
            },
        )
        conn.execute(
            text(
                "INSERT INTO `chunks` (`id`, `document_id`, `index_version`, `chunk_index`, "
                "`chunk_type`, `text`, `embed_text`, `content_hash`, `dense_model`) "
                "VALUES (:id, :doc, 'idx_v1', 0, 'text', 't', 'et', :hash, 'bge')"
            ),
            {"id": chunk_id, "doc": doc_id, "hash": "1" * 64},
        )
        conn.execute(
            text("INSERT INTO `ingestion_runs` (`id`, `document_id`) VALUES (:id, :doc)"),
            {"id": run_id, "doc": doc_id},
        )

    try:
        with db_engine.connect() as conn:
            aliases_raw = conn.execute(
                text("SELECT `aliases` FROM `companies` WHERE `id` = :id"), {"id": comp_id}
            ).scalar_one()
            element_ids_raw = conn.execute(
                text("SELECT `element_ids` FROM `chunks` WHERE `id` = :id"), {"id": chunk_id}
            ).scalar_one()
            stats_raw = conn.execute(
                text("SELECT `stats` FROM `ingestion_runs` WHERE `id` = :id"), {"id": run_id}
            ).scalar_one()

            assert json.loads(aliases_raw) == []
            assert json.loads(element_ids_raw) == []
            assert json.loads(stats_raw) == {}
    finally:
        with db_engine.begin() as conn:
            conn.execute(text("DELETE FROM `documents` WHERE `id` = :id"), {"id": doc_id})
            conn.execute(text("DELETE FROM `companies` WHERE `id` = :id"), {"id": comp_id})
            conn.execute(text("DELETE FROM `collections` WHERE `id` = :id"), {"id": col_id})


@pytest.mark.integration
def test_repositories_crud_roundtrip(session_factory: sessionmaker[Session]) -> None:
    col_id = _uid()
    comp_id = _uid()
    doc_id = _uid()
    cfg_id = _uid()
    qlog_id = _uid()
    c1_id = _uid()
    c2_id = _uid()
    sha = "AbCd" + "0" * 60

    with session_factory() as session:
        session.add(Collection(id=col_id, name=f"col-{col_id}"))
        session.add(Company(id=comp_id, cik=col_id[:10], ticker="TEST", name="Repo Corp"))
        session.add(
            PipelineConfig(
                id=cfg_id,
                name="b0_test",
                config={"k": 5},
                config_hash="2" * 64,
            )
        )
        session.commit()

    try:
        with session_factory() as session:
            doc_repo = DocumentRepository(session)
            chunk_repo = ChunkRepository(session)
            qlog_repo = QueryLogRepository(session)

            doc = doc_repo.create(
                Document(
                    id=doc_id,
                    collection_id=col_id,
                    company_id=comp_id,
                    doc_name="repo_10k.pdf",
                    form_type="10-K",
                    fiscal_year=2023,
                    fiscal_period="FY",
                    source="financebench",
                    source_format="pdf",
                    file_sha256=sha,
                    storage_uri="data/raw/ab/repo_10k.pdf",
                )
            )
            assert doc.file_sha256 == sha.lower()
            assert doc_repo.get_by_sha256(col_id, sha.upper()) is not None

            doc_repo.update_status(
                doc_id, "indexed", indexed_at=datetime.now(UTC).replace(tzinfo=None)
            )
            doc_repo.replace_elements(
                doc_id,
                [
                    DocumentElement(
                        id=_uid(),
                        document_id=doc_id,
                        ordinal=0,
                        element_type="paragraph",
                        page_no=1,
                        text="Revenue was 100.",
                    )
                ],
            )
            assert len(doc_repo.list_elements(doc_id)) == 1

            chunk_repo.replace_for_document(
                doc_id,
                "idx_b0",
                [
                    Chunk(
                        id=c1_id,
                        document_id=doc_id,
                        index_version="idx_b0",
                        chunk_index=0,
                        chunk_type="text",
                        text="Chunk 0",
                        embed_text="Repo Corp | Chunk 0",
                        content_hash="3" * 64,
                        dense_model="BAAI/bge-base-en-v1.5",
                    ),
                    Chunk(
                        id=c2_id,
                        document_id=doc_id,
                        index_version="idx_b0",
                        chunk_index=1,
                        chunk_type="text",
                        text="Chunk 1",
                        embed_text="Repo Corp | Chunk 1",
                        content_hash="4" * 64,
                        dense_model="BAAI/bge-base-en-v1.5",
                    ),
                ],
            )
            ordered = chunk_repo.get_many_by_ids([c2_id, c1_id])
            assert [c.id for c in ordered] == [c2_id, c1_id]
            assert chunk_repo.count_by_index_version("idx_b0") >= 2

            qlog = qlog_repo.create(
                QueryLog(
                    id=qlog_id,
                    source="cli",
                    question="What was revenue?",
                    answer_status="answered",
                    answer_text="100 [1]",
                    token_usage={"input_tokens": 10, "output_tokens": 5},
                    cost_usd=Decimal("0.000123"),
                    pipeline_config_id=cfg_id,
                )
            )
            fetched_log = qlog_repo.get_by_id(qlog.id)
            assert fetched_log is not None
            assert fetched_log.token_usage == {"input_tokens": 10, "output_tokens": 5}
            assert any(item.id == qlog_id for item in qlog_repo.list_recent(limit=10))

            doc_repo.mark_superseded(doc_id)
            assert doc_repo.list_by_collection(col_id, include_superseded=False) == []
            assert len(doc_repo.list_by_collection(col_id, include_superseded=True)) == 1
            session.commit()
    finally:
        with session_factory() as session:
            session.execute(text("DELETE FROM query_logs WHERE id = :id"), {"id": qlog_id})
            session.execute(text("DELETE FROM pipeline_configs WHERE id = :id"), {"id": cfg_id})
            session.execute(text("DELETE FROM documents WHERE id = :id"), {"id": doc_id})
            session.execute(text("DELETE FROM companies WHERE id = :id"), {"id": comp_id})
            session.execute(text("DELETE FROM collections WHERE id = :id"), {"id": col_id})
            session.commit()
