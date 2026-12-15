# Filing Analyst

Citation-first RAG system over SEC 10-K/10-Q filings, benchmarked on FinanceBench, that refuses when it cannot prove an answer.

## Architecture Overview

- **Target platform:** Native Windows (no Docker) + MySQL 8.4 LTS (source of truth) + Qdrant native Windows binary (dense + BM25 hybrid index).
- **Core package:** `src/filing_analyst/` (modular monolith shared by CLI, FastAPI service, worker, and evaluation harness).
- **Status:** Early Phase P0 scaffolding. See [docs/STATUS.md](docs/STATUS.md) and [Filing_Analyst_Build_Spec.md](Filing_Analyst_Build_Spec.md).

## Windows Quickstart (PowerShell)

1. Check environment prerequisites:

```powershell
.\scripts\check_env.ps1
```

2. Sync Python 3.12 environment and run checks:

```powershell
.\tasks.ps1 setup
.\tasks.ps1 lint
.\tasks.ps1 test
```

See [docs/ENVIRONMENT.md](docs/ENVIRONMENT.md) for current host verification results and setup fixes.

## Results Ledger

No evaluation runs have been executed yet. Measured results will be added from stored `eval_runs` only.
