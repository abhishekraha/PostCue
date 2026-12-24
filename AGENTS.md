# PostCue Agent Instructions

Global guardrails live in `$HOME/.agents/AGENTS.md` — read and follow that file too.

## Repository Overview
- **Stack:** FastAPI + SQLAlchemy (async SQLite) + Alembic + vanilla single-file UI (`app/static/index.html`).
- **Entry point:** `app/main.py` (`create_app`).
- **Background worker:** `app/worker.py` (embedded in API lifespan when `ENABLE_EMBEDDED_WORKER=true`, or runnable standalone).
- **Publishers:**
  - `app/publishers/graph_api.py` — Official Meta Graph API.
  - `app/publishers/browser.py` — Optional local Playwright publisher for personal/creator accounts (`playwright install chromium` required for live browser mode).
- **Logging:** Log4j-style rolling file logger in `app/logging_config.py` (`RollingLogHandler`) writing to `data/logs/postcue.log` (override with `LOG_FILE`), rotating on startup, midnight, and 5 MB size limit (keeps 14 backups).

## Commands (Windows PowerShell)
- **Run tests:** `.venv\Scripts\python.exe -m pytest`
- **Run API server:** `.venv\Scripts\uvicorn.exe app.main:app --reload`
- **Install/update Playwright Chromium:** `.venv\Scripts\playwright.exe install chromium`

## Conventions & Gotchas
- **Branching:** Work on the current `feature/postcue-mvp` branch unless the user explicitly asks to create a new branch. Never commit or push without explicit user approval.
- **UI polling:** `app/static/index.html` runs `setInterval(refreshAll, 5000)`. Never re-append active form containers, overwrite inputs while a modal is open, or rebuild `<select>` / chip DOM nodes unless data actually changed.
- **Error handling:** Wrap Playwright / external errors in `TerminalPublishError` (or `TransientPublishError`) and log unexpected exceptions with `logger.exception(...)` so errors are visible in `data/logs/postcue.log` and the UI gets actionable messages instead of bare HTTP 500s.
- **Runtime data:** `data/` (DB, uploaded media, logs) is gitignored. Never commit secrets, `.env`, or runtime artifacts.
- **Tests:** Keep tests isolated using `tmp_path` and synthetic placeholders; never include real credentials, tokens, or machine details.
