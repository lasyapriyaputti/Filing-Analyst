# Architecture and Engineering Decisions

Decisions are seeded from [Filing_Analyst_Build_Spec.md](../Filing_Analyst_Build_Spec.md) Section 14.

## Confirmed Decisions (`[CONFIRMED]`)

| ID | Decision |
|---|---|
| DEC-01 | SEC 10-K/10-Q domain. |
| DEC-02 | FinanceBench + custom unanswerable/multi-hop evaluation sets. |
| DEC-03 | Fixed MVP corpus of 3-5 companies. |
| DEC-04 | Refuse questions outside the indexed corpus. |
| DEC-05 | Eval-first development with frozen baseline B0 and single-change ablations. |
| DEC-06 | Page-level citations, deterministic calculator arithmetic, explicit refusals. |
| DEC-07 | Incremental corpus update via manual command. |
| DEC-08 | Agent mode only if it beats the fixed pipeline on measured benchmarks. |
| DEC-09 | PDF upload is an optional extra (admin-only). |
| DEC-27 | MySQL 8.4 LTS replaces PostgreSQL as the source-of-truth database. |
| DEC-28 | Native Windows processes (no Docker). |
| DEC-29 | Functional scope and complexity unchanged by DEC-27/DEC-28. |

## Recommended Decisions (`[RECOMMENDED]`)

| ID | Decision |
|---|---|
| DEC-10 | Modular monolith (`filing_analyst` core imported by API, worker, CLI). |
| DEC-11 | MySQL as source of truth; Qdrant as rebuildable vector/keyword index. |
| DEC-12 | Docling main parser; PyMuPDF baseline parser and page renderer. |
| DEC-13 | `BAAI/bge-base-en-v1.5` + `BAAI/bge-reranker-v2-m3` starting point. |
| DEC-14 | Anthropic API behind a provider protocol. |
| DEC-15 | Plain Python pipeline (no LangChain); LangGraph only in `[ADVANCED]` agent mode. |
| DEC-16 | Streamlit multi-page UI talking only to the FastAPI backend. |
| DEC-17 | MySQL-backed job queue (`FOR UPDATE SKIP LOCKED`). |
| DEC-18 | Hashed 256-bit API keys, role hierarchy, collection-level ACL. |
| DEC-20 | Hash-based 40/60 dev/test split, frozen before tuning. |
| DEC-21 | Structured JSON claims verified deterministically in code. |
| DEC-22 | `Decimal`-only whitelisted calculator (no `eval`/`exec`). |
| DEC-23 | MVP corpus built from FinanceBench PDFs. |
| DEC-24 | Nullable citation page (HTML EDGAR sources cite section paths). |
| DEC-25 | Temperature `0`, cached LLM calls, hashed experiment configs. |
| DEC-26 | Behavioural parameters live only in experiment configs, never env vars. |
| DEC-30 | PowerShell scripts (`tasks.ps1`, `scripts/*.ps1`) replace Makefile. |
| DEC-31 | Untrusted PDF parsing runs in an isolated subprocess (documented Windows limitation vs containers). |

## Resolved Decisions (`U-*`)

| ID | Resolution | Task |
|---|---|---|
| U-15 | Apply `COLLATE utf8mb4_bin` to `documents.file_sha256`, `chunks.content_hash`, `pipeline_configs.config_hash`, and `llm_cache.cache_key` in `0001_core.py` and `db/models.py`; Python repositories normalize SHA-256 hex strings to lowercase. | T-0.5 |

## Open Decisions (`U-01` .. `U-16`)

Tracked in [STATUS.md](STATUS.md); remaining `U-01`..`U-14` and `U-16` are open as of T-0.5.
