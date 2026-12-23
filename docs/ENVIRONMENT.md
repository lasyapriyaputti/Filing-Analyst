# Windows Environment Verification

Recorded from running `.\scripts\check_env.ps1` on **2026-12-15** in `C:\Users\sama\OneDrive\Desktop\Analyst` (Windows PowerShell `5.1.26100.9711`).

## Observed Check Results (Host Run)

| Check | Status | Observed | Expected | Fix / Notes |
|---|---|---|---|---|
| `uv` | FAIL | Not found (`PATH`, `%USERPROFILE%\.local\bin`, `%USERPROFILE%\.cargo\bin`) | `uv` installed | Install via `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 \| iex"` (or `winget install astral-sh.uv`), then open a new shell (or prepend `%USERPROFILE%\.local\bin` to `PATH`). |
| Python | FAIL | `3.13.5` (`C:\Users\sama\AppData\Local\Programs\Python\Python313\python.exe`); `py --list` found no registered Pythons | `3.12` | After installing `uv`, run `uv python install 3.12` (or `winget install Python.Python.3.12`). |
| Git | PASS | `git version 2.51.0.windows.1` | `git` installed | — |
| MySQL 8.4 binary | FAIL | Found `8.0.42` (`C:\Program Files\MySQL\MySQL Server 8.0\bin\mysql.exe`, on `PATH`) and `9.5.0` (`C:\Program Files\MySQL\MySQL Server 9.5\bin\mysql.exe`); no `8.4.x` | MySQL `8.4.x` | Install MySQL 8.4 LTS and place its `bin` folder ahead of 8.0/9.5 on `PATH`. |
| MySQL server & login | FAIL | Port `127.0.0.1:3306` is open (`MySQL80=Running`, `MySQL95=Running`); no `FA_DATABASE_URL` or `-MySqlUser` supplied yet | MySQL `8.4.x` listening on `127.0.0.1:3306` & login succeeds | Ensure MySQL 8.4 LTS owns port `3306` (or configure an explicit port), create `fa` DB/user in T-0.4 (`scripts/setup_mysql.sql`), and set `FA_DATABASE_URL`. |
| Qdrant binary | FAIL | Not found at `tools\qdrant\qdrant.exe` or on `PATH` | `>= 1.16.0` | Download `qdrant-x86_64-pc-windows-msvc.zip` (`>= 1.16`) from Qdrant GitHub releases and extract to `tools\qdrant\`. |
| Qdrant port (`6333`) | FAIL | `127.0.0.1:6333` not reachable | Listening & `/healthz` ok | Start Qdrant via `.\scripts\start_qdrant.ps1` (to be added in T-0.4) or `tools\qdrant\qdrant.exe`. |
| Disk space (`C:\`) | PASS | `63.78 GB` free | `>= 15 GB` free | — |
| RAM | WARN | `7.82 GB` total physical RAM | `>= 16 GB` recommended | Recommended hardware target (8 GB machine, non-blocking warning). Mitigate during later phases by closing background apps during Docling/reranker runs and keeping reranker `top_k` / `max_length` conservative. |
| `PYTHONUTF8` | FAIL | `process=1` (shell host), `user=<unset>`, `machine=<unset>` | `1` (process + persistent) | Run `setx PYTHONUTF8 1` (and `$env:PYTHONUTF8 = "1"` in the current session). |
| Long paths (Win + Git) | FAIL | Windows `LongPathsEnabled=0`, Git `core.longpaths=<unset>` | Windows `1` and Git `true` | Elevated PowerShell: `Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem -Name LongPathsEnabled -Value 1`; Git: `git config --global core.longpaths true`. |

Summary on host: **2/11 passed, 1 warning(s), 8 failed**.

## Notes on Section 11 Commands & PowerShell 5.1 Behaviour

1. **Workspace is not yet a Git repository:** `git config core.longpaths true` in Section 11 fails outside a git repo; use `git config --global core.longpaths true` (or run repo-local `git config` after `git init` / `git clone`).
2. **OneDrive path:** The current workspace is under `C:\Users\sama\OneDrive\Desktop\Analyst`. Keep `data\` / Hugging Face caches (`FA_DATA_DIR`, `FA_HF_HOME`) outside OneDrive-synced folders if OneDrive sync contention or path length issues occur.
3. **PowerShell 5.1 diagnostics:**
   - `Test-NetConnection` calls `Write-Progress` and `Invoke-CimMethod`, which throw in non-interactive/restricted console hosts and block for ~15-20s on closed ports; `scripts/check_env.ps1` uses `System.Net.Sockets.TcpClient` with a 1500 ms timeout instead.
   - `Get-PSDrive` reports `0` and `Get-CimInstance` / `Get-Service` fail under restricted sandboxed hosts; `[System.IO.DriveInfo]` and `Microsoft.VisualBasic.Devices.ComputerInfo` work reliably in both environments.
4. **Additional Section 11 env var:** `HF_HUB_DISABLE_SYMLINKS_WARNING` is also currently `<unset>` in User environment; set via `setx HF_HUB_DISABLE_SYMLINKS_WARNING 1` before downloading Hugging Face models.
5. **External LLM Provider (`DEC-14`, Groq-only):** Configure `GROQ_API_KEY` in `.env` (never committed; `₹0` monthly budget uses Groq free tier) before running live generation, judge evaluation, or recording Groq `b0_groq` baseline runs. Offline unit tests and replay mode require no API key.

## T-0.4 Native Service Setup & Observed Blockers (2026-12-15)

### Artifacts Added
- `scripts/setup_mysql.sql`: creates schema `fa` (`utf8mb4`), creates `'fa'@'localhost'` and `'fa'@'127.0.0.1'` with `IDENTIFIED WITH caching_sha2_password`, and grants privileges on `fa.*` only. Replace the placeholder password before executing; never commit real credentials.
- `config/qdrant.yaml` & `scripts/start_qdrant.ps1` (`.\tasks.ps1 qdrant`): enforce `127.0.0.1` binding (never `0.0.0.0`), HTTP `6333` / gRPC `6334`, persistent paths under `data\qdrant\`, and Qdrant version `>= 1.16.0`.
- `tests/integration/test_services_up.py`: verifies MySQL (`SELECT 1`, `SELECT VERSION()` matching `8.4.*`, loopback host) and Qdrant (`>= 1.16.0`, loopback host, temporary collection create/delete).

### Host Check & Integration Test Results (Updated after Host Setup)
- **Qdrant binary (`tools\qdrant\qdrant.exe`):** `qdrant 1.20.4` (`>= 1.16.0`), started via `.\tasks.ps1 qdrant` bound to `127.0.0.1:6333` (HTTP) and `127.0.0.1:6334` (gRPC).
- **Integration test run (`uv run pytest -m integration -k services_up` on host):** **2 passed, 11 deselected** (`test_mysql_services_up` verified loopback MySQL `8.4.x` + `SELECT 1`; `test_qdrant_services_up` verified loopback Qdrant `1.20.4` + temporary collection create/delete).
- **Qdrant restart persistence check:** Created temporary collection `_test_persist_t04`, inserted point `id=1` (`{'check': 'persist'}`), stopped `qdrant`, restarted via `scripts/start_qdrant.ps1`, verified point `id=1` still present with identical payload, and deleted the temporary collection.
