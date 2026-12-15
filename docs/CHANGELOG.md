# Changelog

## [Unreleased]

### Added
- **T-0.1:** Added `scripts/check_env.ps1` and `docs/ENVIRONMENT.md` with host verification results; created `docs/STATUS.md` and updated Section 11 notes in `Filing_Analyst_Build_Spec.md`.
- **T-0.2:** Added repository scaffold and tooling configuration (`pyproject.toml`, `uv.lock`, `tasks.ps1`, `.pre-commit-config.yaml`, `.gitignore`, `.gitattributes`, `README.md`, `src/filing_analyst/__init__.py`, `tests/unit/test_smoke.py`, `docs/DECISIONS.md`, `docs/CHANGELOG.md`); verified with `.\tasks.ps1 setup`, `.\tasks.ps1 lint`, and `.\tasks.ps1 test`.
- **T-0.3:** Added `src/filing_analyst/settings.py`, `src/filing_analyst/logging.py`, `src/filing_analyst/timing.py`, `.env.example`, and unit tests (`tests/unit/test_settings.py`, `tests/unit/test_logging.py`, `tests/unit/test_timing.py`); verified with `uv run pytest tests/unit -k "settings or logging"`, `.\tasks.ps1 lint`, and `.\tasks.ps1 test`.
