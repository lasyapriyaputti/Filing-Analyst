# Filing Analyst Status Ledger

Allowed task statuses: `PLANNED`, `IN PROGRESS`, `IMPLEMENTED (UNVERIFIED)`, `IMPLEMENTED AND VERIFIED`, `BLOCKED`, `DROPPED`.

## Tasks

| Task | Phase | Title | Status | Notes |
|---|---|---|---|---|
| T-0.1 | P0 | Verify the Windows environment | IMPLEMENTED AND VERIFIED | `scripts/check_env.ps1` ran on host and output matches `docs/ENVIRONMENT.md` (`2/11` passed, `1` warning on RAM `< 16 GB`, `8` failed: `uv`, Python 3.12, MySQL 8.4.x, Qdrant `>= 1.16`, `PYTHONUTF8`, and long paths have documented fixes). |
| T-0.2 | P0 | Repository scaffold and tooling | IMPLEMENTED AND VERIFIED | `uv.lock` generated (`uv 0.13.15`, CPython `3.12.16`, 243 resolved / 223 installed packages); `.\tasks.ps1 setup`, `.\tasks.ps1 lint` (`ruff check`, `ruff format --check`, `mypy`), and `.\tasks.ps1 test` (`1 passed`) all passed. |
| T-0.3 | P0 | Settings, logging, timing | IMPLEMENTED AND VERIFIED | `settings.py` (`pydantic-settings` for all 18 Section 10 env vars), `logging.py` (`structlog` JSON + `request_id` context + `*_KEY`/`Authorization`/secret redaction), `timing.py` (`stage_timer`), `.env.example`, and unit tests (`8 passed` for `-k "settings or logging"`, `11 passed` total, `.\tasks.ps1 lint` clean). |
| T-0.4 | P0 | Native service scripts for MySQL and Qdrant | IMPLEMENTED AND VERIFIED | Added `scripts/setup_mysql.sql`, `config/qdrant.yaml`, `scripts/start_qdrant.ps1`, `tests/integration/test_services_up.py`, and `tasks.ps1 qdrant`. Verified on host: `qdrant 1.20.4` bound to `127.0.0.1:6333/6334`, `uv run pytest -m integration -k services_up` (`2 passed`), Qdrant restart persistence verified (`_test_persist_t04` point survived restart and was cleaned up), and `.\tasks.ps1 lint` / `.\tasks.ps1 test` clean. |
| T-0.5 | P0 | Schema and migrations on MySQL 8.4 | IMPLEMENTED AND VERIFIED | Added SQLAlchemy MVP models (14 tables), `db/session.py`, `DocumentRepository`, `ChunkRepository`, `QueryLogRepository`, `alembic.ini`, `migrations/env.py`, `0001_core.py` (with `utf8mb4_bin` on SHA-256 hash columns, resolving `U-15`), and `tests/integration/test_schema.py`. Verified on MySQL `8.4.13`: `alembic upgrade head -> downgrade base -> upgrade head`, `pytest tests/integration/test_schema.py` (`7 passed`), `.\tasks.ps1 lint` (`11` source files), and `.\tasks.ps1 test` (`11 passed`). |
| T-0.6 | P0 | LLM client with cache, usage and cost | IMPLEMENTED (UNVERIFIED) | Added `llm/` (`client.py`, `anthropic_provider.py`, `cache.py`, `pricing.py`), `db/repositories/llm_cache.py`, `config/pricing.yaml`, `tests/unit/test_llm_client.py`, and `tests/integration/test_llm_cache_db.py`. Verified: `.\tasks.ps1 lint` (`17` source files, `25` formatted), `.\tasks.ps1 test` (`21 passed`, incl. fake-provider cache/replay/missing-price/backoff/repair/log-redaction and `AnthropicProvider` error mapping), and MySQL `8.4.13` `llm_cache` + schema integration (`10 passed` across `test_llm_cache_db.py` + `test_schema.py`, verifying `hit_count`, usage, `cost_usd`, `None` for unlisted model, `temperature > 0` bypass, replay miss, and error non-caching). **Unverified:** recording and replaying one live Anthropic API call (`ANTHROPIC_API_KEY` not set in `.env`). |
| T-1.1 | P1 | FinanceBench loader | IMPLEMENTED AND VERIFIED | Added `ingest/financebench.py`, `db/repositories/eval.py`, `cli/app.py` (`fa data fetch-financebench`), `0002_widen_reasoning_type.py`, and `tests/unit/test_financebench_loader.py`. Verified on host: `32` unit tests passed (incl. 3 hand-checked PDFs proving 0-based `evidence_page_num` -> 1-based conversion), `.\tasks.ps1 lint` clean (`22` source files), `10` DB integration tests passed, and `uv run fa data fetch-financebench` loaded `150` questions (`35` multi-evidence, `368` PDFs, `license=CC-BY-NC-4.0`) idempotently into MySQL `8.4.13`. |
| T-1.2 | P1 | Corpus selection and manifest | PLANNED | |
| T-1.3 | P1 | Freeze dev/test splits | PLANNED | |
| T-1.4 | P1 | EDGAR client | PLANNED | |
| T-2.1 | P2 | Baseline parser and fixed chunker | PLANNED | |
| T-2.2 | P2 | Dense embeddings and Qdrant index | PLANNED | |
| T-2.3 | P2 | Baseline retrieval, answerer, CLI | PLANNED | |
| T-3.1 | P3 | Retrieval metrics | PLANNED | |
| T-3.2 | P3 | Correctness grading and judge | PLANNED | |
| T-3.3 | P3 | Faithfulness and citation metrics | PLANNED | |
| T-3.4 | P3 | Refusal metrics and unanswerable set | PLANNED | |
| T-3.5 | P3 | Runner, statistics, reports, compare, gate | PLANNED | |
| T-3.6 | P3 | Run and freeze baseline B0 | PLANNED | |
| T-4.1 | P4 | Docling parsing and parser comparison | PLANNED | |
| T-4.2 | P4 | Sections, Items, statement types, units, numbers | PLANNED | |
| T-4.3 | P4 | Structure-aware chunkers and context header | PLANNED | |
| T-4.4 | P4 | Evaluate R1 (+Docling) and R2 (+structure) | PLANNED | |
| T-5.1 | P5 | Spike: sparse BM25 and filtered hybrid on native Qdrant | PLANNED | |
| T-5.2 | P5 | Sparse index, hybrid retrieval, filters, access control | PLANNED | |
| T-5.3 | P5 | Rewrite and synonyms | PLANNED | |
| T-5.4 | P5 | Reranker and diversity | PLANNED | |
| T-6.1 | P6 | Planner and decomposition | PLANNED | |
| T-6.2 | P6 | Calculator | PLANNED | |
| T-6.3 | P6 | Structured generation and composition | PLANNED | |
| T-6.4 | P6 | Verifier and repair | PLANNED | |
| T-6.5 | P6 | Sufficiency gate and refusal | PLANNED | |
| T-6.6 | P6 | Conflict detection | PLANNED | |
| T-6.7 | P6 | Multi-hop set, full ladder, MVP release | PLANNED | |
| T-7.1 | P7 | FastAPI skeleton, auth, errors, rate limits | PLANNED | |
| T-7.2 | P7 | Query/retrieve endpoints with ACL | PLANNED | |
| T-7.3 | P7 | Jobs table, worker, ingestion handlers | PLANNED | |
| T-7.4 | P7 | Incremental update and supersession | PLANNED | |
| T-7.5 | P7 | Evaluation and admin endpoints | PLANNED | |
| T-7.6 | P7 | Conversations and feedback | PLANNED | |
| T-8.1 | P8 | Streamlit shell and Ask page | PLANNED | |
| T-8.2 | P8 | Source Viewer with highlights | PLANNED | |
| T-8.3 | P8 | Corpus and Evaluation pages | PLANNED | |
| T-9.1 | P9 | Security suite | PLANNED | |
| T-9.2 | P9 | Observability and cost guard | PLANNED | |
| T-9.3 | P9 | CI, run scripts, backups | PLANNED | |
| T-9.4 | P9 | README, failure analysis, demo | PLANNED | |
| T-10.1 | P10 | XBRL facts tool | PLANNED | |
| T-10.2 | P10 | Agent mode (LangGraph) | PLANNED | |
| T-10.3 | P10 | Multi-user extras | PLANNED | |

## Unresolved Decisions (`U-01` .. `U-16`)

| ID | Question | Decided by | Status |
|---|---|---|---|
| U-01 | Final generator model | dev comparison after P6 | OPEN |
| U-02 | Embedding model | ablation T-5.4 | OPEN |
| U-03 | Parser | study T-4.1 | OPEN |
| U-04 | Judge model/rubric | calibration T-3.2 | OPEN |
| U-05 | HTML/inline-XBRL ingestion | spike T-7.4 | OPEN |
| U-06 | Budget caps | measured cost T-3.6 | OPEN |
| U-07 | Which 3-5 companies | coverage analysis T-1.2 | OPEN |
| U-08 | Repo licence | owner, before publishing | OPEN |
| U-09 | Project name | owner | OPEN |
| U-10 | BM25 implementation | spike T-5.1 | OPEN |
| U-11 | Public demo hosting | owner, P9 | OPEN |
| U-12 | GPU availability | reranker latency T-5.4 | OPEN |
| U-13 | LLM support-check in verification | ablation T-6.4 | OPEN |
| U-14 | Table serialisation (Markdown vs row sentences) | ablation T-4.3 | OPEN |
| U-15 | Hash-column collation (`utf8mb4_bin`) | T-0.5 | RESOLVED (`COLLATE utf8mb4_bin` on `documents.file_sha256`, `chunks.content_hash`, `pipeline_configs.config_hash`, `llm_cache.cache_key` in `0001_core`, plus lowercase normalization in repositories) |
| U-16 | Worker isolation level (`READ COMMITTED`) | T-7.3 | OPEN |
