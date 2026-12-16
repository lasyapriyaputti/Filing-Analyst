"""Core MVP schema for MySQL 8.4 (14 tables).

Revision ID: 0001_core
Revises:
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "0001_core"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BIN_HASH = mysql.CHAR(64, collation="utf8mb4_bin")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("role", sa.String(20), server_default=sa.text("'analyst'"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.CheckConstraint("role IN ('viewer','analyst','admin')", name="ck_users_role"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )

    op.create_table(
        "collections",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_public", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_collections_name"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )

    op.create_table(
        "companies",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("cik", mysql.CHAR(10), nullable=False),
        sa.Column("ticker", sa.String(20), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("aliases", sa.JSON(), server_default=sa.text("(JSON_ARRAY())"), nullable=False),
        sa.Column("sector_gics", sa.String(100), nullable=True),
        sa.Column("fiscal_year_end_mmdd", mysql.CHAR(4), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("cik", name="uq_companies_cik"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_companies_ticker", "companies", ["ticker"])

    op.create_table(
        "pipeline_configs",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("config_hash", _BIN_HASH, nullable=False),
        sa.Column("git_sha", sa.String(40), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("config_hash", name="uq_pipeline_configs_hash"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )

    op.create_table(
        "documents",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("collection_id", mysql.CHAR(36), nullable=False),
        sa.Column("company_id", mysql.CHAR(36), nullable=False),
        sa.Column("doc_name", sa.String(255), nullable=False),
        sa.Column("accession_no", sa.String(30), nullable=True),
        sa.Column("form_type", sa.String(20), nullable=False),
        sa.Column("fiscal_year", sa.Integer(), nullable=True),
        sa.Column("fiscal_period", sa.String(4), nullable=True),
        sa.Column("period_end_date", sa.Date(), nullable=True),
        sa.Column("filed_date", sa.Date(), nullable=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("source_format", sa.String(8), nullable=False),
        sa.Column("file_sha256", _BIN_HASH, nullable=False),
        sa.Column("storage_uri", sa.Text(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("parser_name", sa.String(40), nullable=True),
        sa.Column("parser_version", sa.String(40), nullable=True),
        sa.Column("status", sa.String(20), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("status_detail", sa.Text(), nullable=True),
        sa.Column("supersedes_document_id", mysql.CHAR(36), nullable=True),
        sa.Column("is_superseded", sa.Boolean(), server_default=sa.text("0"), nullable=False),
        sa.Column("uploaded_by", mysql.CHAR(36), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.Column("indexed_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("accession_no", name="uq_documents_accession_no"),
        sa.UniqueConstraint("collection_id", "file_sha256", name="uq_documents_collection_sha256"),
        sa.UniqueConstraint("collection_id", "doc_name", name="uq_documents_collection_doc_name"),
        sa.CheckConstraint(
            "form_type IN ('10-K','10-Q','8-K','10-K/A','10-Q/A','EARNINGS_CALL','OTHER')",
            name="ck_documents_form_type",
        ),
        sa.CheckConstraint(
            "fiscal_period IN ('FY','Q1','Q2','Q3','Q4')",
            name="ck_documents_fiscal_period",
        ),
        sa.CheckConstraint(
            "source IN ('edgar','upload','financebench')",
            name="ck_documents_source",
        ),
        sa.CheckConstraint(
            "source_format IN ('pdf','html')",
            name="ck_documents_source_format",
        ),
        sa.CheckConstraint(
            "status IN ('pending','fetching','parsing','chunking','embedding',"
            "'indexed','failed','superseded','deleting')",
            name="ck_documents_status",
        ),
        sa.ForeignKeyConstraint(
            ["collection_id"], ["collections.id"], name="fk_documents_collection_id"
        ),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"], name="fk_documents_company_id"),
        sa.ForeignKeyConstraint(
            ["supersedes_document_id"],
            ["documents.id"],
            name="fk_documents_supersedes_document_id",
        ),
        sa.ForeignKeyConstraint(["uploaded_by"], ["users.id"], name="fk_documents_uploaded_by"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "idx_documents_lookup",
        "documents",
        ["company_id", "form_type", "fiscal_year", "fiscal_period"],
    )
    op.create_index("idx_documents_status", "documents", ["status"])

    op.create_table(
        "ingestion_runs",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("document_id", mysql.CHAR(36), nullable=False),
        sa.Column("pipeline_config_id", mysql.CHAR(36), nullable=True),
        sa.Column("status", sa.String(20), server_default=sa.text("'running'"), nullable=False),
        sa.Column(
            "started_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.Column("finished_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.Column("stats", sa.JSON(), server_default=sa.text("(JSON_OBJECT())"), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed')", name="ck_ingestion_runs_status"
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_ingestion_runs_document_id",
        ),
        sa.ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_ingestion_runs_pipeline_config_id",
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "idx_ingestion_runs_doc",
        "ingestion_runs",
        ["document_id", sa.desc(sa.column("started_at"))],
    )

    op.create_table(
        "document_elements",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("document_id", mysql.CHAR(36), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("element_type", sa.String(20), nullable=False),
        sa.Column("page_no", sa.Integer(), nullable=True),
        sa.Column("section_path", sa.Text(), nullable=True),
        sa.Column("item_code", sa.String(8), nullable=True),
        sa.Column("statement_type", sa.String(20), nullable=True),
        sa.Column("text", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("table_markdown", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("table_json", sa.JSON(), nullable=True),
        sa.Column("bbox", sa.JSON(), nullable=True),
        sa.Column("parser_ref", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "ordinal", name="uq_document_elements_doc_ordinal"),
        sa.CheckConstraint(
            "element_type IN ('heading','paragraph','list_item','table','footnote',"
            "'caption','figure','page_header','page_footer','other')",
            name="ck_document_elements_type",
        ),
        sa.CheckConstraint(
            "statement_type IN ('income_statement','balance_sheet','cash_flow','equity',"
            "'segment','notes_table','other_table','toc')",
            name="ck_document_elements_statement_type",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_document_elements_document_id",
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_elements_doc_page", "document_elements", ["document_id", "page_no"])

    op.create_table(
        "chunks",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("document_id", mysql.CHAR(36), nullable=False),
        sa.Column("index_version", sa.String(64), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("chunk_type", sa.String(12), nullable=False),
        sa.Column("text", mysql.MEDIUMTEXT(), nullable=False),
        sa.Column("embed_text", mysql.MEDIUMTEXT(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=True),
        sa.Column("page_start", sa.Integer(), nullable=True),
        sa.Column("page_end", sa.Integer(), nullable=True),
        sa.Column("section_path", sa.Text(), nullable=True),
        sa.Column("item_code", sa.String(8), nullable=True),
        sa.Column("statement_type", sa.String(20), nullable=True),
        sa.Column(
            "element_ids", sa.JSON(), server_default=sa.text("(JSON_ARRAY())"), nullable=False
        ),
        sa.Column("content_hash", _BIN_HASH, nullable=False),
        sa.Column("dense_model", sa.String(100), nullable=False),
        sa.Column("sparse_model", sa.String(100), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_id", "index_version", "chunk_index", name="uq_chunks_doc_ver_idx"
        ),
        sa.CheckConstraint(
            "chunk_type IN ('text','table','table_part')", name="ck_chunks_chunk_type"
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_chunks_document_id",
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_chunks_doc", "chunks", ["document_id"])
    op.create_index("idx_chunks_hash", "chunks", ["content_hash"])

    op.create_table(
        "query_logs",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("user_id", mysql.CHAR(36), nullable=True),
        sa.Column("conversation_id", mysql.CHAR(36), nullable=True),
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.Column("source", sa.String(20), server_default=sa.text("'api'"), nullable=False),
        sa.Column("question", mysql.MEDIUMTEXT(), nullable=False),
        sa.Column("standalone_question", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("plan", sa.JSON(), nullable=True),
        sa.Column("filters", sa.JSON(), nullable=True),
        sa.Column("retrieval_trace", sa.JSON(), nullable=True),
        sa.Column("sufficiency", sa.JSON(), nullable=True),
        sa.Column("answer_status", sa.String(12), nullable=False),
        sa.Column("refusal_code", sa.String(40), nullable=True),
        sa.Column("answer_text", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("citations", sa.JSON(), nullable=True),
        sa.Column("computations", sa.JSON(), nullable=True),
        sa.Column("verification", sa.JSON(), nullable=True),
        sa.Column("latency_ms", sa.JSON(), nullable=True),
        sa.Column("token_usage", sa.JSON(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("model_ids", sa.JSON(), nullable=True),
        sa.Column("prompt_versions", sa.JSON(), nullable=True),
        sa.Column("pipeline_config_id", mysql.CHAR(36), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("source IN ('api','cli','eval')", name="ck_query_logs_source"),
        sa.CheckConstraint(
            "answer_status IN ('answered','partial','refused','error')",
            name="ck_query_logs_answer_status",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="SET NULL", name="fk_query_logs_user_id"
        ),
        sa.ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_query_logs_pipeline_config_id",
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_query_logs_created", "query_logs", [sa.desc(sa.column("created_at"))])
    op.create_index(
        "idx_query_logs_user", "query_logs", ["user_id", sa.desc(sa.column("created_at"))]
    )
    op.create_index("idx_query_logs_status", "query_logs", ["answer_status"])

    op.create_table(
        "llm_cache",
        sa.Column("cache_key", _BIN_HASH, nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("request_json", sa.JSON(), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("hit_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("cache_key"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )

    op.create_table(
        "eval_datasets",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("version", sa.String(30), nullable=False),
        sa.Column("source", sa.String(20), nullable=True),
        sa.Column("license", sa.String(60), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("n_questions", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", "version", name="uq_eval_datasets_name_version"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )

    op.create_table(
        "eval_questions",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("dataset_id", mysql.CHAR(36), nullable=False),
        sa.Column("external_id", sa.String(100), nullable=False),
        sa.Column("split", sa.String(8), nullable=False),
        sa.Column("question", mysql.MEDIUMTEXT(), nullable=False),
        sa.Column("gold_answer", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("answer_type", sa.String(12), nullable=False),
        sa.Column("gold_numeric", sa.Numeric(30, 10), nullable=True),
        sa.Column("gold_unit", sa.String(40), nullable=True),
        sa.Column("tolerance_rel", sa.Numeric(30, 10), nullable=True),
        sa.Column("answerable", sa.Boolean(), nullable=False),
        sa.Column("expected_refusal_code", sa.String(40), nullable=True),
        sa.Column("question_type", sa.String(60), nullable=True),
        sa.Column("reasoning_type", sa.String(60), nullable=True),
        sa.Column("gold_evidence", sa.JSON(), nullable=True),
        sa.Column("company_id", mysql.CHAR(36), nullable=True),
        sa.Column("tags", sa.JSON(), server_default=sa.text("(JSON_ARRAY())"), nullable=False),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dataset_id", "external_id", name="uq_eval_questions_ds_ext_id"),
        sa.CheckConstraint("split IN ('dev','test')", name="ck_eval_questions_split"),
        sa.CheckConstraint(
            "answer_type IN ('numeric','text','boolean','list','refusal')",
            name="ck_eval_questions_answer_type",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["eval_datasets.id"],
            ondelete="CASCADE",
            name="fk_eval_questions_dataset_id",
        ),
        sa.ForeignKeyConstraint(
            ["company_id"], ["companies.id"], name="fk_eval_questions_company_id"
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_eval_questions_split", "eval_questions", ["dataset_id", "split"])

    op.create_table(
        "eval_runs",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("dataset_id", mysql.CHAR(36), nullable=False),
        sa.Column("split", sa.String(8), nullable=False),
        sa.Column("pipeline_config_id", mysql.CHAR(36), nullable=False),
        sa.Column("git_sha", sa.String(40), nullable=True),
        sa.Column("judge_model", sa.String(100), nullable=True),
        sa.Column("status", sa.String(20), server_default=sa.text("'running'"), nullable=False),
        sa.Column(
            "started_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.Column("finished_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("hardware", sa.JSON(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", mysql.CHAR(36), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("split IN ('dev','test','all')", name="ck_eval_runs_split"),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed','cancelled')",
            name="ck_eval_runs_status",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"], ["eval_datasets.id"], name="fk_eval_runs_dataset_id"
        ),
        sa.ForeignKeyConstraint(
            ["pipeline_config_id"],
            ["pipeline_configs.id"],
            name="fk_eval_runs_pipeline_config_id",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_eval_runs_created_by"),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "idx_eval_runs_dataset", "eval_runs", ["dataset_id", sa.desc(sa.column("started_at"))]
    )

    op.create_table(
        "eval_results",
        sa.Column("id", mysql.CHAR(36), server_default=sa.text("(UUID())"), nullable=False),
        sa.Column("run_id", mysql.CHAR(36), nullable=False),
        sa.Column("question_id", mysql.CHAR(36), nullable=False),
        sa.Column("query_log_id", mysql.CHAR(36), nullable=True),
        sa.Column("predicted_answer", mysql.MEDIUMTEXT(), nullable=True),
        sa.Column("answer_status", sa.String(12), nullable=True),
        sa.Column("correctness", sa.String(12), nullable=True),
        sa.Column("correctness_method", sa.String(12), nullable=True),
        sa.Column("retrieval", sa.JSON(), nullable=True),
        sa.Column("faithfulness_score", sa.Numeric(4, 3), nullable=True),
        sa.Column("citation_precision", sa.Numeric(4, 3), nullable=True),
        sa.Column("citation_recall", sa.Numeric(4, 3), nullable=True),
        sa.Column("refusal_outcome", sa.String(24), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=True),
        sa.Column("failure_category", sa.String(8), nullable=True),
        sa.Column("judge_raw", sa.JSON(), nullable=True),
        sa.Column("human_label", sa.JSON(), nullable=True),
        sa.Column(
            "created_at",
            mysql.DATETIME(fsp=6),
            server_default=sa.text("(UTC_TIMESTAMP(6))"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "question_id", name="uq_eval_results_run_question"),
        sa.CheckConstraint(
            "correctness IN ('correct','incorrect','partial','n/a')",
            name="ck_eval_results_correctness",
        ),
        sa.CheckConstraint(
            "correctness_method IN ('numeric','judge','human')",
            name="ck_eval_results_correctness_method",
        ),
        sa.CheckConstraint(
            "refusal_outcome IN ('true_answer','over_refusal','correct_refusal',"
            "'hallucinated_answer','n/a')",
            name="ck_eval_results_refusal_outcome",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["eval_runs.id"], ondelete="CASCADE", name="fk_eval_results_run_id"
        ),
        sa.ForeignKeyConstraint(
            ["question_id"], ["eval_questions.id"], name="fk_eval_results_question_id"
        ),
        sa.ForeignKeyConstraint(
            ["query_log_id"],
            ["query_logs.id"],
            ondelete="SET NULL",
            name="fk_eval_results_query_log_id",
        ),
        mysql_charset="utf8mb4",
        mysql_engine="InnoDB",
    )
    op.create_index("idx_eval_results_run", "eval_results", ["run_id"])


def downgrade() -> None:
    op.drop_table("eval_results")
    op.drop_table("eval_runs")
    op.drop_table("eval_questions")
    op.drop_table("eval_datasets")
    op.drop_table("llm_cache")
    op.drop_table("query_logs")
    op.drop_table("chunks")
    op.drop_table("document_elements")
    op.drop_table("ingestion_runs")
    op.drop_table("documents")
    op.drop_table("pipeline_configs")
    op.drop_table("companies")
    op.drop_table("collections")
    op.drop_table("users")
