"""SQLAlchemy 2.x ORM models for Filing Analyst MVP tables (MySQL 8.4)."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    column,
    desc,
)
from sqlalchemy import (
    text as sa_text,
)
from sqlalchemy.dialects.mysql import CHAR, DATETIME, MEDIUMTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _new_uuid() -> str:
    return str(uuid4())


def _utc_now() -> datetime:
    """Return a timezone-naive UTC datetime for MySQL DATETIME(6) columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def _uuid_pk() -> Mapped[str]:
    return mapped_column(
        CHAR(36),
        primary_key=True,
        default=_new_uuid,
        server_default=sa_text("(UUID())"),
    )


def _utc_created_at() -> Mapped[datetime]:
    return mapped_column(
        DATETIME(fsp=6),
        nullable=False,
        default=_utc_now,
        server_default=sa_text("(UTC_TIMESTAMP(6))"),
    )


_BIN_HASH = CHAR(64, collation="utf8mb4_bin")


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('viewer','analyst','admin')", name="ck_users_role"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="analyst", server_default=sa_text("'analyst'")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=sa_text("1")
    )
    created_at: Mapped[datetime] = _utc_created_at()


class Collection(Base):
    __tablename__ = "collections"
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[str] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    is_public: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("0")
    )
    created_at: Mapped[datetime] = _utc_created_at()


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (
        Index("idx_companies_ticker", "ticker"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    cik: Mapped[str] = mapped_column(CHAR(10), nullable=False, unique=True)
    ticker: Mapped[str | None] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=sa_text("(JSON_ARRAY())")
    )
    sector_gics: Mapped[str | None] = mapped_column(String(100))
    fiscal_year_end_mmdd: Mapped[str | None] = mapped_column(CHAR(4))
    created_at: Mapped[datetime] = _utc_created_at()


class PipelineConfig(Base):
    __tablename__ = "pipeline_configs"
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    id: Mapped[str] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    config_hash: Mapped[str] = mapped_column(_BIN_HASH, nullable=False, unique=True)
    git_sha: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = _utc_created_at()


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("collection_id", "file_sha256", name="uq_documents_collection_sha256"),
        UniqueConstraint("collection_id", "doc_name", name="uq_documents_collection_doc_name"),
        CheckConstraint(
            "form_type IN ('10-K','10-Q','8-K','10-K/A','10-Q/A','EARNINGS_CALL','OTHER')",
            name="ck_documents_form_type",
        ),
        CheckConstraint(
            "fiscal_period IN ('FY','Q1','Q2','Q3','Q4')",
            name="ck_documents_fiscal_period",
        ),
        CheckConstraint(
            "source IN ('edgar','upload','financebench')",
            name="ck_documents_source",
        ),
        CheckConstraint(
            "source_format IN ('pdf','html')",
            name="ck_documents_source_format",
        ),
        CheckConstraint(
            "status IN ('pending','fetching','parsing','chunking','embedding',"
            "'indexed','failed','superseded','deleting')",
            name="ck_documents_status",
        ),
        ForeignKeyConstraint(
            ["collection_id"], ["collections.id"], name="fk_documents_collection_id"
        ),
        ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_documents_company_id"),
        ForeignKeyConstraint(
            ["supersedes_document_id"],
            ["documents.id"],
            name="fk_documents_supersedes_document_id",
        ),
        ForeignKeyConstraint(["uploaded_by"], ["users.id"], name="fk_documents_uploaded_by"),
        Index("idx_documents_lookup", "company_id", "form_type", "fiscal_year", "fiscal_period"),
        Index("idx_documents_status", "status"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    collection_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    company_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    doc_name: Mapped[str] = mapped_column(String(255), nullable=False)
    accession_no: Mapped[str | None] = mapped_column(String(30), unique=True)
    form_type: Mapped[str] = mapped_column(String(20), nullable=False)
    fiscal_year: Mapped[int | None] = mapped_column(Integer)
    fiscal_period: Mapped[str | None] = mapped_column(String(4))
    period_end_date: Mapped[date | None] = mapped_column(Date)
    filed_date: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text)
    source_format: Mapped[str] = mapped_column(String(8), nullable=False)
    file_sha256: Mapped[str] = mapped_column(_BIN_HASH, nullable=False)
    storage_uri: Mapped[str] = mapped_column(Text, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)
    parser_name: Mapped[str | None] = mapped_column(String(40))
    parser_version: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default=sa_text("'pending'")
    )
    status_detail: Mapped[str | None] = mapped_column(Text)
    supersedes_document_id: Mapped[str | None] = mapped_column(CHAR(36))
    is_superseded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("0")
    )
    uploaded_by: Mapped[str | None] = mapped_column(CHAR(36))
    created_at: Mapped[datetime] = _utc_created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
        server_default=sa_text("(UTC_TIMESTAMP(6))"),
    )
    indexed_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))

    elements: Mapped[list["DocumentElement"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )
    chunks: Mapped[list["Chunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )
    ingestion_runs: Mapped[list["IngestionRun"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running','succeeded','failed')", name="ck_ingestion_runs_status"
        ),
        ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_ingestion_runs_document_id",
        ),
        ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_ingestion_runs_pipeline_config_id",
        ),
        Index("idx_ingestion_runs_doc", "document_id", desc(column("started_at"))),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    document_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    pipeline_config_id: Mapped[str | None] = mapped_column(CHAR(36))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running", server_default=sa_text("'running'")
    )
    started_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        nullable=False,
        default=_utc_now,
        server_default=sa_text("(UTC_TIMESTAMP(6))"),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    stats: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=sa_text("(JSON_OBJECT())")
    )
    error: Mapped[str | None] = mapped_column(Text)

    document: Mapped["Document"] = relationship(back_populates="ingestion_runs")


class DocumentElement(Base):
    __tablename__ = "document_elements"
    __table_args__ = (
        UniqueConstraint("document_id", "ordinal", name="uq_document_elements_doc_ordinal"),
        CheckConstraint(
            "element_type IN ('heading','paragraph','list_item','table','footnote',"
            "'caption','figure','page_header','page_footer','other')",
            name="ck_document_elements_type",
        ),
        CheckConstraint(
            "statement_type IN ('income_statement','balance_sheet','cash_flow','equity',"
            "'segment','notes_table','other_table','toc')",
            name="ck_document_elements_statement_type",
        ),
        ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_document_elements_document_id",
        ),
        Index("idx_elements_doc_page", "document_id", "page_no"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    document_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    element_type: Mapped[str] = mapped_column(String(20), nullable=False)
    page_no: Mapped[int | None] = mapped_column(Integer)
    section_path: Mapped[str | None] = mapped_column(Text)
    item_code: Mapped[str | None] = mapped_column(String(8))
    statement_type: Mapped[str | None] = mapped_column(String(20))
    text: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    table_markdown: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    table_json: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON)
    bbox: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(JSON)
    parser_ref: Mapped[str | None] = mapped_column(Text)

    document: Mapped["Document"] = relationship(back_populates="elements")


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "index_version", "chunk_index", name="uq_chunks_doc_ver_idx"
        ),
        CheckConstraint("chunk_type IN ('text','table','table_part')", name="ck_chunks_chunk_type"),
        ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_chunks_document_id",
        ),
        Index("idx_chunks_doc", "document_id"),
        Index("idx_chunks_hash", "content_hash"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    document_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    index_version: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_type: Mapped[str] = mapped_column(String(12), nullable=False)
    text: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)
    embed_text: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)
    token_count: Mapped[int | None] = mapped_column(Integer)
    page_start: Mapped[int | None] = mapped_column(Integer)
    page_end: Mapped[int | None] = mapped_column(Integer)
    section_path: Mapped[str | None] = mapped_column(Text)
    item_code: Mapped[str | None] = mapped_column(String(8))
    statement_type: Mapped[str | None] = mapped_column(String(20))
    element_ids: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=sa_text("(JSON_ARRAY())")
    )
    content_hash: Mapped[str] = mapped_column(_BIN_HASH, nullable=False)
    dense_model: Mapped[str] = mapped_column(String(100), nullable=False)
    sparse_model: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = _utc_created_at()

    document: Mapped["Document"] = relationship(back_populates="chunks")


class QueryLog(Base):
    __tablename__ = "query_logs"
    __table_args__ = (
        CheckConstraint("source IN ('api','cli','eval')", name="ck_query_logs_source"),
        CheckConstraint(
            "answer_status IN ('answered','partial','refused','error')",
            name="ck_query_logs_answer_status",
        ),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="SET NULL", name="fk_query_logs_user_id"
        ),
        ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_query_logs_pipeline_config_id",
        ),
        Index("idx_query_logs_created", desc(column("created_at"))),
        Index("idx_query_logs_user", "user_id", desc(column("created_at"))),
        Index("idx_query_logs_status", "answer_status"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    user_id: Mapped[str | None] = mapped_column(CHAR(36))
    # FK to conversations(id) is added in migration 0005_conversations (T-7.6).
    conversation_id: Mapped[str | None] = mapped_column(CHAR(36))
    request_id: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="api", server_default=sa_text("'api'")
    )
    question: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)
    standalone_question: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    filters: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    retrieval_trace: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    sufficiency: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    answer_status: Mapped[str] = mapped_column(String(12), nullable=False)
    refusal_code: Mapped[str | None] = mapped_column(String(40))
    answer_text: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    citations: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    computations: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    verification: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    latency_ms: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    token_usage: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    model_ids: Mapped[dict[str, Any] | list[str] | None] = mapped_column(JSON)
    prompt_versions: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    pipeline_config_id: Mapped[str | None] = mapped_column(CHAR(36))
    created_at: Mapped[datetime] = _utc_created_at()


class LlmCache(Base):
    __tablename__ = "llm_cache"
    __table_args__ = {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"}

    cache_key: Mapped[str] = mapped_column(_BIN_HASH, primary_key=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    request_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    hit_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    created_at: Mapped[datetime] = _utc_created_at()


class EvalDataset(Base):
    __tablename__ = "eval_datasets"
    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_eval_datasets_name_version"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[str] = mapped_column(String(30), nullable=False)
    source: Mapped[str | None] = mapped_column(String(20))
    license: Mapped[str | None] = mapped_column(String(60))
    description: Mapped[str | None] = mapped_column(Text)
    n_questions: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _utc_created_at()

    questions: Mapped[list["EvalQuestion"]] = relationship(
        back_populates="dataset", cascade="all, delete-orphan", passive_deletes=True
    )


class EvalQuestion(Base):
    __tablename__ = "eval_questions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "external_id", name="uq_eval_questions_ds_ext_id"),
        CheckConstraint("split IN ('dev','test')", name="ck_eval_questions_split"),
        CheckConstraint(
            "answer_type IN ('numeric','text','boolean','list','refusal')",
            name="ck_eval_questions_answer_type",
        ),
        ForeignKeyConstraint(
            ["dataset_id"],
            ["eval_datasets.id"],
            ondelete="CASCADE",
            name="fk_eval_questions_dataset_id",
        ),
        ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_eval_questions_company_id"),
        Index("idx_eval_questions_split", "dataset_id", "split"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    dataset_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    external_id: Mapped[str] = mapped_column(String(100), nullable=False)
    split: Mapped[str] = mapped_column(String(8), nullable=False)
    question: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False)
    gold_answer: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    answer_type: Mapped[str] = mapped_column(String(12), nullable=False)
    gold_numeric: Mapped[Decimal | None] = mapped_column(Numeric(30, 10))
    gold_unit: Mapped[str | None] = mapped_column(String(40))
    tolerance_rel: Mapped[Decimal | None] = mapped_column(Numeric(30, 10))
    answerable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    expected_refusal_code: Mapped[str | None] = mapped_column(String(40))
    question_type: Mapped[str | None] = mapped_column(String(60))
    reasoning_type: Mapped[str | None] = mapped_column(String(160))
    gold_evidence: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    company_id: Mapped[str | None] = mapped_column(CHAR(36))
    tags: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=sa_text("(JSON_ARRAY())")
    )
    created_at: Mapped[datetime] = _utc_created_at()

    dataset: Mapped["EvalDataset"] = relationship(back_populates="questions")


class EvalRun(Base):
    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint("split IN ('dev','test','all')", name="ck_eval_runs_split"),
        CheckConstraint(
            "status IN ('running','succeeded','failed','cancelled')",
            name="ck_eval_runs_status",
        ),
        ForeignKeyConstraint(["dataset_id"], ["eval_datasets.id"], name="fk_eval_runs_dataset_id"),
        ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_eval_runs_pipeline_config_id",
        ),
        ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_eval_runs_created_by"),
        Index("idx_eval_runs_dataset", "dataset_id", desc(column("started_at"))),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    dataset_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    split: Mapped[str] = mapped_column(String(8), nullable=False)
    pipeline_config_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    git_sha: Mapped[str | None] = mapped_column(String(40))
    judge_model: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running", server_default=sa_text("'running'")
    )
    started_at: Mapped[datetime] = mapped_column(
        DATETIME(fsp=6),
        nullable=False,
        default=_utc_now,
        server_default=sa_text("(UTC_TIMESTAMP(6))"),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DATETIME(fsp=6))
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    hardware: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(CHAR(36))

    results: Mapped[list["EvalResult"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", passive_deletes=True
    )


class EvalResult(Base):
    __tablename__ = "eval_results"
    __table_args__ = (
        UniqueConstraint("run_id", "question_id", name="uq_eval_results_run_question"),
        CheckConstraint(
            "correctness IN ('correct','incorrect','partial','n/a')",
            name="ck_eval_results_correctness",
        ),
        CheckConstraint(
            "correctness_method IN ('numeric','judge','human')",
            name="ck_eval_results_correctness_method",
        ),
        CheckConstraint(
            "refusal_outcome IN ('true_answer','over_refusal','correct_refusal',"
            "'hallucinated_answer','n/a')",
            name="ck_eval_results_refusal_outcome",
        ),
        ForeignKeyConstraint(
            ["run_id"], ["eval_runs.id"], ondelete="CASCADE", name="fk_eval_results_run_id"
        ),
        ForeignKeyConstraint(
            ["question_id"], ["eval_questions.id"], name="fk_eval_results_question_id"
        ),
        ForeignKeyConstraint(
            ["query_log_id"],
            ["query_logs.id"],
            ondelete="SET NULL",
            name="fk_eval_results_query_log_id",
        ),
        Index("idx_eval_results_run", "run_id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = _uuid_pk()
    run_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    question_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    query_log_id: Mapped[str | None] = mapped_column(CHAR(36))
    predicted_answer: Mapped[str | None] = mapped_column(MEDIUMTEXT)
    answer_status: Mapped[str | None] = mapped_column(String(12))
    correctness: Mapped[str | None] = mapped_column(String(12))
    correctness_method: Mapped[str | None] = mapped_column(String(12))
    retrieval: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    faithfulness_score: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    citation_precision: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    citation_recall: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    refusal_outcome: Mapped[str | None] = mapped_column(String(24))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    failure_category: Mapped[str | None] = mapped_column(String(8))
    judge_raw: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    human_label: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = _utc_created_at()

    run: Mapped["EvalRun"] = relationship(back_populates="results")
