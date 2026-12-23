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
| DEC-14 | **Groq API (`groq` SDK, `GROQ_API_KEY`) is the sole external LLM provider** behind `LLMProvider` (`openai/gpt-oss-120b` initial generation/judge). Anthropic (`anthropic` SDK, `ANTHROPIC_API_KEY`) has been removed completely; earlier Anthropic B0 records are retained strictly as historical material. |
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
| U-07 | Selected **10 companies / 25 SEC `10-K`/`10-Q` documents** (`data/manifests/corpus_v1.yaml`), yielding **67 usable answerable questions** (`83` excluded) out of `150` FinanceBench open-source questions. See quantitative rationale and breakdown below. | T-1.2 |

### U-07 Corpus Selection Rationale & Question Breakdown

- **Why 10 companies / 25 documents instead of 5 companies alone:** FinanceBench's 150 open-source questions span 32 companies (at most 11 total questions, or 8 `10-K`/`10-Q` questions, for any single company). The top 5 multi-year/multi-form `10-K`/`10-Q` companies (`3M`, `Best Buy`, `Boeing`, `AMD`, `Amcor`) yield **14 documents and 38 usable questions** — below the T-1.2 floor of `>= ~60` usable answerable questions. Following T-1.2 ("if < ~60 usable answerable, add documents"), 11 high-yield `10-K`/`10-Q` documents from 5 additional companies (`PepsiCo`, `Pfizer`, `American Express`, `Verizon`, `Adobe`) were added to reach **25 documents and 67 usable answerable questions** while keeping the corpus strictly within `10-K`/`10-Q` filings (`DEC-01`; `8-K`/earnings releases remain `[ADVANCED]` per Section 15).
- **Selected Companies & Documents (`data/manifests/corpus_v1.yaml`, collection `financebench_mvp_v1`):**
  - Core 5 (`14` docs, `38` Qs): `3M` (`MMM`, 3 docs: `10-K`+`10-Q`, 8 Qs), `Best Buy` (`BBY`, 4 docs: `10-K`+`10-Q`, 8 Qs), `Boeing` (`BA`, 2 docs: `10-K`, 8 Qs), `AMD` (`AMD`, 2 docs: `10-K`, 8 Qs), `Amcor` (`AMCR`, 3 docs: `10-K`+`10-Q`, 6 Qs).
  - Added for `>= 60` coverage (`11` docs, `29` Qs): `PepsiCo` (`PEP`, 2 docs: `10-K`, 6 Qs), `Pfizer` (`PFE`, 2 docs: `10-K`+`10-Q`, 6 Qs), `American Express` (`AXP`, 1 doc: `10-K`, 7 Qs), `Verizon` (`VZ`, 2 docs: `10-K`, 5 Qs), `Adobe` (`ADBE`, 4 docs: `10-K`, 5 Qs).

| Metric | Category | Count |
|---|---|---|
| Total FinanceBench open questions | `financebench_open@v1` | **150** |
| Usable answerable questions | `10-K` (57) + `10-Q` (10) | **67** |
| Excluded questions | `company_not_in_corpus` (75) + `non_10k_10q_in_selected_company` (8: 3 Amcor + 5 PepsiCo `8-K`/Earnings) | **83** |
| Usable by `question_type` | `domain-relevant` (32) · `novel-generated` (22) · `metrics-generated` (13) | **67** |
| Usable by `answer_type` | `text` (53) · `numeric` (14) | **67** |
| Usable by deterministic `split` | `dev` (24) · `test` (43) | **67** |

## Frozen Split Manifest (`T-1.3`)

- **Manifest:** `eval/splits/financebench_open_v1.json` (`financebench_open@v1`, `frozen: true`).
- **Rule:** `dev` if `int(sha256(external_id), 16) % 10 < 4` else `test` (Section 9.1).
- **Counts:** `150` total (`62` `dev` [41.33%], `88` `test` [58.67%]); `corpus_v1` usable subset: `67` total (`24` `dev`, `43` `test`).
- **Checksum (`manifest_sha256`):** `c444ba334128208d301e1afdaf856a6e6670dcfd2f0f08e1807e20b503faabe1` (verified by `tests/unit/test_splits.py` and `python -m filing_analyst.evaluate.splits --verify-only`).
- **Immutability:** Never edit `eval/splits/financebench_open_v1.json`; any future dataset changes require a new version.

## Open Decisions (`U-01` .. `U-16`)

Tracked in [STATUS.md](STATUS.md); only `U-07` and `U-15` are resolved. `U-01`..`U-06`, `U-08`..`U-14`, and `U-16` remain **OPEN** (Section 14.3 requires resolving each decision by its stated empirical task rather than guessing).

### Phase Gate Ruling: P3 → P4 (`T-3.6` Dependency Review)

- **Decision:** **Phase P4 is BLOCKED** (`T-4.1` cannot start under the current specification).
- **Supporting Spec Clauses (`Filing_Analyst_Build_Spec.md`):**
  1. **Section 12 Rules (line 1352):** *"do tasks in order; do not start a phase before the previous phase's exit criterion; ... freeze B0 after P3"*.
  2. **T-3.6 (line 1515):** Designated as **`exit criterion for v0.1`**, requiring dev × 3 + test × 1 B0 evaluation, `FC-1..11` failure classification, `eval/baselines/main.json` promotion, replay verification reproducing numbers, and resolution of `U-06` **from measured cost**.
  3. **Section 12 Graph & T-4.1 (lines 1340, 1530):** `p3 -->|"needs eval"| p4`; `T-4.1` explicitly sets `Depends on: T-3.6`; `T-4.4` requires `fa eval compare B0 R1`.
  4. **Section 14.7 Rules 1, 2 & 8 (lines 1897–1904):** *"nothing is built unless STATUS says `IMPLEMENTED AND VERIFIED`"*, *"Respect dependencies. If a prerequisite task is unfinished, stop and say so"*, and *"Do not change without a recorded decision: ... B0 definition"*.
- **Unverified / Blocked Requirements:**
  - All 8 stored **historical Anthropic-configured** B0 `eval_runs` (`b0_baseline`, 4 `financebench_open@v1`, 4 `custom_unanswerable@v1`) succeeded only on **dense retrieval** (`Page Hit@5` `37.5%` dev / `20.9%` test, `Doc Recall@5` `95.8%` dev / `93.0%` test, retrieval noise floor $\sigma = 0.000$) and failed end-to-end generation (`status='failed'`, `errors == total`, `ReplayCacheMissError`) because `llm_cache` is empty (`0` rows), no live provider key was configured, and monthly API spend is constrained to `₹0`. These `b0_baseline` rows are **historical records only** and do not satisfy the active Groq baseline (`configs/pipelines/b0_groq.yaml`).
  - Under the Groq-only architecture (`DEC-14`), fresh Groq B0 runs (`b0_groq`, `openai/gpt-oss-120b`) must be executed (`dev` × 3 + `test` × 1) once `GROQ_API_KEY` is configured on Groq's free tier. End-to-end numeric correctness, LLM-judge correctness (also blocked by `U-04` pending $\ge 30$ human labels), faithfulness, citations, refusal confusion matrix, and estimated/measured cost (`cost_per_correct_usd`) remain `n/a` / unverified.
- **Resumption Conditions:** Either (a) configure `GROQ_API_KEY` (Groq free tier, `₹0` spend) to record/replay fresh `b0_groq` runs (`dev` × 3 + `test` × 1), classify failures, capture usage/list-price vs billed-cost telemetry for `U-06`, and collect $\ge 30$ `U-04` human labels, bringing `T-3.6` to `IMPLEMENTED AND VERIFIED`; or (b) record an explicit owner governance override in `DECISIONS.md` / `Filing_Analyst_Build_Spec.md` (Section 14.7 Rule 8) authorizing a retrieval-only P4 deferral.

### U-06 Cost & Budget Sizing Notes (`T-3.6` — Remaining `OPEN`)

- **Why `U-06` Remains `OPEN`:** Section 14.3 requires resolving `U-06` from **measured token/cost telemetry** in `T-3.6`, never by guessing. Only theoretical prompt-footprint projections exist until live Groq API calls are recorded.
- **Measured Offline Spend (`T-3.6`):** `$0.000000` across all 8 offline historical `b0_baseline` runs (no live API key configured; `₹0` monthly budget active). No live Groq calls or billing measurements have been made yet.
- **Measured Prompt Footprint (`b0_baseline`, top-5 C0 chunks):** `mean = 13,395.3 chars` (~`3,350` tokens at `4 chars/token`), `max = 15,684 chars` (~`3,920` tokens) across the 24 `financebench_open@v1` `dev` prompts.
- **List Pricing Estimate vs Free Tier (`config/pricing.yaml`, `openai/gpt-oss-120b` on Groq):** Official Groq list pricing (`https://groq.com/pricing`, checked 2026-12-19) is `$0.33/M` input tokens (`$0.17/M` cached input) and `$0.71/M` output tokens. Assuming ~3,350 uncached input + ~300 output tokens per query (~`$0.00132`/query list-price equivalent), an uncached `dev` sweep (38 Qs) projects to `~$0.05` list-price equivalent and `test` (71 Qs) to `~$0.09`. **Important:** `config/pricing.yaml` tracks list-price equivalent estimates, which must remain distinguished from `$0.00` actual billed cost on Groq's free tier; actual billed invoices are unavailable via completion responses. Recommended provisional guardrails once `GROQ_API_KEY` is configured: `FA_DAILY_BUDGET_USD=5.00` (tracking estimated list spend) and `FA_DAILY_MAX_LLM_CALLS=500`. Final `U-06` resolution remains pending live Groq telemetry.

### U-04 Judge Calibration Status (`T-3.2` — Pending Human Annotation)

- **Workflow Implemented:** Appendix A.6 correctness judge (`prompts/judge/correctness_v1.md`, `evaluate/judge.py`, default `openai/gpt-oss-120b`) grading strictly `SYSTEM ANSWER` against `GOLD` (only those two texts, after deterministic numeric grading runs first in `evaluate/metrics_answer.py`), plus CLI sampling/export (`fa eval calibrate sample`) and import/scoring (`fa eval calibrate score`) enforcing `>= 30` human labels and Cohen's `kappa >= 0.7`.
- **Verification Scope:** Synthetic calibration tests (`tests/unit/test_judge.py`) verified disagreement-prioritized deterministic sampling, `>= 30` item enforcement, confusion matrix, raw agreement, and Cohen's kappa math.
- **Pending Blockers for `U-04` Resolution:**
  1. `>= 30` genuine human-annotated labels (including `>= 10` disagreements) are required before finalizing `U-04` (judge model/rubric) or reporting any judge-based benchmark score.
  2. Live Groq judge evaluation has not yet run because `GROQ_API_KEY` is not yet configured (monthly budget remains `₹0`).
