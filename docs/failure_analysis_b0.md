# Baseline B0 Failure Analysis (`T-3.6`)

> [!IMPORTANT]
> **Measurement Provenance & Blocker Disclosure:** All **dense retrieval** (`BAAI/bge-base-en-v1.5` over `6,010` Qdrant chunks in `filings_chunks_idx_pymupdf_c0_bgebase_v1`) and **retrieval latency** measurements below were executed live on the local corpus across 3 `dev` runs and 1 `test` run per dataset. **LLM generation, refusal outcomes, numeric/judge correctness, citation precision/recall, and live API USD cost could not be measured** because `ANTHROPIC_API_KEY` is blank in `.env` and the project operates under a `₹0` monthly paid-API budget (`ReplayCacheMissError` captured honestly on all generation calls; `cost_usd = $0.000000`).

---

## 1. Frozen B0 Run Inventory

- **Pipeline Config:** [`configs/pipelines/b0_baseline.yaml`](../configs/pipelines/b0_baseline.yaml) (`name=b0_baseline`, `config_hash=7c983c95bbe55ee129ff120d4b701e182915dd0190ee90d5d8811177336e0ea8`)
- **Index Version:** `idx_pymupdf_c0_bgebase_v1` (`pymupdf_baseline`, C0 fixed `512`-token chunks with `64`-token overlap, `BAAI/bge-base-en-v1.5`, `top_k=5`, `dense_only`, `use_filters=false`, `rerank=false`)
- **Promoted Baseline Manifest:** [`eval/baselines/main.json`](../eval/baselines/main.json)

| Dataset / Split | Run Role | Run ID | Usable Qs | Status (`eval_runs`) |
|---|---|---|---|---|
| `financebench_open@v1` / `dev` | Noise floor 1/3 | `178fa8e5-996e-4a18-9847-fd7c03d9012b` | 24 | `failed` (retrieval OK; 24 `ReplayCacheMissError`) |
| `financebench_open@v1` / `dev` | Noise floor 2/3 | `329c71ce-d88c-4cce-9fdc-8c59fbef27cd` | 24 | `failed` (retrieval OK; 24 `ReplayCacheMissError`) |
| `financebench_open@v1` / `dev` | Noise floor 3/3 | `78e83a8f-b68f-4468-b035-83aca4ac2d95` | 24 | `failed` (retrieval OK; 24 `ReplayCacheMissError`) |
| `financebench_open@v1` / `test` | Frozen single run | `0fccdfb0-6220-4ddd-8ac6-c73da81143a8` | 43 | `failed` (retrieval OK; 43 `ReplayCacheMissError`) |
| `custom_unanswerable@v1` / `dev` | Noise floor 1/3 | `6276e6cf-46b8-4531-93e1-0f8dbdc6490e` | 14 | `failed` (retrieval OK; 14 `ReplayCacheMissError`) |
| `custom_unanswerable@v1` / `dev` | Noise floor 2/3 | `d1d85273-f17e-4be1-a8e1-af0871f0d7fb` | 14 | `failed` (retrieval OK; 14 `ReplayCacheMissError`) |
| `custom_unanswerable@v1` / `dev` | Noise floor 3/3 | `38fae378-614a-4760-971d-c8c04d28364a` | 14 | `failed` (retrieval OK; 14 `ReplayCacheMissError`) |
| `custom_unanswerable@v1` / `test` | Frozen single run | `77099efe-18a4-4a4c-bbec-f2a9c96084cf` | 28 | `failed` (retrieval OK; 28 `ReplayCacheMissError`) |

---

## 2. Measured Baseline Retrieval Metrics & Noise Floor

### 2.1 `financebench_open@v1` Development Split (`n = 24`, 3 Runs)

| Metric | Run 1 | Run 2 | Run 3 | 95% CI | Noise Floor ($\sigma$) |
|---|---:|---:|---:|---|---:|
| Doc Recall@5 | 95.8% | 95.8% | 95.8% | [87.5%, 100.0%] | `0.000` |
| Page Hit@5 | 37.5% (9/24) | 37.5% (9/24) | 37.5% (9/24) | [21.2%, 57.3%] | `0.000` |
| Page Recall@5 | 37.5% | 37.5% | 37.5% | [16.7%, 58.3%] | `0.000` |
| MRR | 0.122 | 0.122 | 0.122 | [0.054, 0.197] | `0.000` |
| Retrieval Latency p50 (ms) | 50.5 | 36.0 | 40.0 | — | `7.49 ms` |
| Retrieval Latency p95 (ms) | 65.0 | 58.7 | 53.7 | — | `5.66 ms` |

- **Paired Run Comparison (`Run 1 -> Run 2` & `Run 1 -> Run 3`):** Zero discordant retrieval pairs (`b=0, c=0`, McNemar `p=1.0`, bootstrap CI `[0.0, 0.0]`). Deterministic Qdrant dense ranking has a **zero retrieval noise floor**.
- **Run 1 Warmup Latency Note:** Run 1 (`mean=48.8 ms`) includes initial local CPU model/pool warmup vs steady Runs 2–3 (`36.8 ms`, `38.5 ms`). Generation latency is not included (`0.0 ms` in replay miss).

### 2.2 `financebench_open@v1` Frozen Test Split (`n = 43`, Single Run)

| Metric | Estimate [95% CI] |
|---|---|
| Doc Recall@5 | 93.0% [83.7%, 100.0%] |
| Page Hit@5 (`top_k=5`) | 20.9% (9/43) [11.4%, 35.2%] |
| Page Recall@5 | 20.9% [9.3%, 32.6%] |
| MRR | 0.126 [0.048, 0.215] |
| Retrieval Latency (ms) | p50=37.0 · p95=60.8 · mean=38.2 |

- Notice the core bottleneck exposed by B0: B0 reaches the right **document** `95.8%` on `dev` (`93.0%` on `test`), yet hits the right **page** in top-5 only `37.5%` on `dev` (`20.9%` on `test`).

### 2.3 `custom_unanswerable@v1` (`dev n = 14` × 3, `test n = 28` × 1)

- Retrieval-only latency: `dev` p50 `40.0–47.5 ms` (`p95 61.7–66.8 ms`); `test` p50 `44.5 ms` (`p95 68.7 ms`).
- Correct refusal rate, over-refusal rate, hallucinated-answer rate, and refusal code accuracy are **pending live Anthropic API execution** (`n/a`).

---

## 3. Development Failure Taxonomy (`FC-1` .. `FC-11`, `n = 24`)

Every `financebench_open@v1` `dev` miss (`15 / 24` questions with `page_hit_at_5 = 0.0`) was inspected against gold evidence pages in MySQL (`document_elements`) and the top-5 Qdrant hits (`fc` categories persisted to `eval_results.failure_category` across all 3 dev runs):

| Code | Category | Dev Count | Share of Misses | Root Cause Summary |
|---|---|---:|---:|---|
| `FC-1` | Parse error | 0 | 0% | All 29 gold pages in dev extracted `1,237–6,374` chars cleanly via PyMuPDF. |
| `FC-2` | Table structure lost | (secondary) | — | Financial statement tables are flattened into linear whitespace streams in C0 chunks, hurting precision on `00215`, `00563`, `00807`, `02608`, `03882`. |
| `FC-3` | Wrong filter / period / company | **9** | **60%** | With `use_filters: false`, dense retrieval pulls wrong fiscal years/forms (e.g. `2018`/`2021`/`2023Q2` instead of `2022` on `01226`, `doc_recall=0.0`; `3M_2022_10K` for an Adobe question on `04735`). |
| `FC-4` | Retrieval miss | **6** | **40%** | Right filing appears in top-5, but dense cosine scores narrative MD&A / summary tables above the exact Balance Sheet, Earnings, or Footnote page (`00460`, `00563`, `00757`, `00807`, `01290`, `02608`). |
| `FC-5..11` | Rerank / Gate / Generation / Grader | **Unverified** | — | Blocked on offline replay misses (`ANTHROPIC_API_KEY` blank under `₹0` budget) and pending `U-04` human calibration. |

### Per-Question Dev Miss Ledger (`page_hit_at_5 = 0.0`, `n = 15`)

| External ID | FC | Gold Evidence | Top-5 Diagnostic Evidence |
|---|---|---|---|
| `financebench_id_00215` | `FC-3` | `VERIZON_2022_10K` pp. 23, 56 | Top-5 pulled 3 chunks from wrong year `VERIZON_2021_10K` plus wrong pages of `2022_10K` (pp. 20–21, 38–39). |
| `financebench_id_00460` | `FC-4` | `BESTBUY_2024Q2_10Q` p. 17 | Rank 1 hit adjacent p. 18 (`BESTBUY_2024Q2_10Q`) and older `2017_10K` p. 26 `"Number of stores"`; missed p. 17. |
| `financebench_id_00563` | `FC-4` | `AMD_2022_10K` p. 48 | Ranks 1–3 retrieved `AMD_2022_10K` narrative MD&A (pp. 43–44, 4–5) and `2015_10K` instead of p. 48 segment table. |
| `financebench_id_00685` | `FC-3` | `BESTBUY_2023_10K` p. 40 | 4/5 top-5 chunks came from wrong filings (`2017`, `2019` ×2, `2024Q2`), only 1 chunk from `2023_10K` (p. 32). |
| `financebench_id_00757` | `FC-4` | `AMD_2022_10K` p. 12 | Ranks 1–3 matched `AMD_2022_10K` (pp. 4–5, 20, 60) but dense-only missed `"One customer accounted for 16%"` phrasing. |
| `financebench_id_00807` | `FC-4` | `3M_2023Q2_10Q` p. 5 | Dense query matched MD&A `"FINANCIAL CONDITION AND LIQUIDITY"` (p. 69–70) & `3M_2022_10K` above p. 5 Balance Sheet. |
| `financebench_id_01079` | `FC-3` | `AMCOR_2023_10K` p. 64 | 4/5 top-5 chunks came from wrong filings (`AMCOR_2020_10K` ×3, `2023Q2_10Q` ×1); only cover p. 2–4 from `2023_10K`. |
| `financebench_id_01226` | `FC-3` | `3M_2022_10K` p. 27 | `doc_recall_at_5 = 0.0`; all 5 chunks came from `3M_2018_10K` (×3) and `3M_2023Q2_10Q` (×2). |
| `financebench_id_01290` | `FC-4` | `BOEING_2022_10K` pp. 8, 10, 14 | Dense matched p. 83 `"customer financing portfolio"` & MD&A over Item 1/1A revenue concentration pages. |
| `financebench_id_01328` | `FC-3` | `PEPSICO_2022_10K` p. 78 | 4/5 top-5 chunks came from wrong-year `PEPSICO_2021_10K`; only p. 67–68 from `2022_10K`. |
| `financebench_id_02024` | `FC-3` | `VERIZON_2021_10K` pp. 63, 94 | 4/5 top-5 chunks came from wrong-year `VERIZON_2022_10K`; rank 1 hit `2021_10K` p. 89–90 (5 pages short of p. 94 table). |
| `financebench_id_02608` | `FC-4` | `BESTBUY_2017_10K` p. 56 | Rank 1 hit `2017_10K` p. 26 summary financial table instead of p. 56 primary Consolidated Statements of Earnings. |
| `financebench_id_03882` | `FC-3` | `AMCOR_2020_10K` p. 50 | 4/5 top-5 chunks came from `AMCOR_2023*`; `"net AR"` also mismatched `"Trade receivables, net"` (`FC-4` secondary). |
| `financebench_id_04481` | `FC-3` | `PEPSICO_2022_10K` pp. 62, 64 | 4/5 top-5 chunks came from wrong-year `PEPSICO_2021_10K`; missed `2022_10K` income & cash flow statements. |
| `financebench_id_04735` | `FC-3` | `ADOBE_2015_10K` pp. 59, 63 | 3/5 wrong Adobe years (`2022` ×2, `2017` ×1) plus rank 5 cross-company leak (`3M_2022_10K`!). |

---

## 4. Prioritized Improvement Priorities (P4–P5)

1. **Metadata filtering & query planning (T-5.3 / `FC-3`, targets 9/15 dev misses):** Extracting company (`ticker`/`company_id`) and fiscal period (`fiscal_year`/`form_type`) directly eliminates cross-company and cross-year pollution before ranking.
2. **Structure-aware parsing, table chunking, and context headers (T-4.1 – T-4.3 / `FC-2`, `FC-4`):** Injecting `[Company | Form FY | Item | Section | Statement]` into `embed_text` and keeping Markdown tables intact distinguishes Balance Sheet / Income Statement pages from narrative MD&A prose.
3. **BM25 hybrid search + BGE cross-encoder reranker (T-5.1, T-5.2, T-5.4 / `FC-4`):** Combining sparse lexical matching (`"Trade receivables, net"`, `"16%"`, `"Upjohn"`) with higher candidate recall (`top_k >= 20–50`) and reranking directly targets the remaining lexical/table ranking misses.
4. **Live generation & U-04 human calibration (when budget/API key permits):** Populate `llm_cache` via `--mode record`, complete `>= 30` human labels (`U-04`), and measure B0 end-to-end correctness, refusal, and USD cost before optimizing prompts.
