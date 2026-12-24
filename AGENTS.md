# PostCue Agent Instructions

Global guardrails live in `$HOME/.agents/AGENTS.md` — read and follow it too.

## Architecture & Entry Points
- FastAPI + async SQLAlchemy/SQLite (WAL) + Alembic; UI is a single vanilla file, `app/static/index.html`, served at `/`. No frontend build step.
- `app/main.py` (`create_app`) owns the app factory and all API routes. `app/worker.py` runs embedded in the API lifespan when `ENABLE_EMBEDDED_WORKER=true`, or standalone via `python -m app.worker`.
- Publishers: `app/publishers/graph_api.py` (Meta Graph API) and optional `app/publishers/browser.py` (Playwright). Browser mode requires `requirements-browser.txt` + Chromium; on Windows it runs Playwright in a thread with `ProactorEventLoop`.
- `FERNET_KEY` is required at startup (fail-fast). `python -m app.main --auto-setup` creates `.env` with a new key; `python -m app.security generate-key` prints one.
- Startup migrates both workspaces and opens both live (`data/postcue.db`, `data/media/`) and mock (`data/postcue_mock.db`, `data/media_mock/`), then selects one using persisted `data/workspace_mode.json` (which overrides `MOCK_PUBLISH`). Schema changes require a new Alembic revision under `migrations/versions/`.
- API mutations on accounts/posts must enforce an account's local password via the `X-Account-Password` header when set. Never expose tokens, encrypted tokens, or secrets in API responses or logs.
- Audit logging uses logger `postcue.audit`; rolling file logs go to `data/logs/postcue.log` (override with `LOG_FILE`) via `app/logging_config.py`.

## Commands (Windows PowerShell)
- **Run tests:** `.venv\Scripts\python.exe -m pytest`
- **Focus one test:** `.venv\Scripts\python.exe -m pytest tests\test_ui.py -q`
- **Run API server:** `.venv\Scripts\uvicorn.exe app.main:app --reload`
- **Install optional Chromium:** `.venv\Scripts\playwright.exe install chromium`
- Tests require no external services/network; async tests use `pytest-asyncio` and build isolated apps with `Settings(..., data_dir=tmp_path/..., fernet_key=generate_fernet_key(), enable_embedded_worker=False)`.

## Conventions & Gotchas
- **Branching:** Follow global branching rules; work on the current topic branch unless the user explicitly asks to create a new branch. Never commit or push without explicit user approval.
- **UI polling:** `app/static/index.html` calls `setInterval(refreshAll, 5000)`. Never re-append active form containers, overwrite inputs while a modal is open, rebuild `<select>`/chip options unless data changed, or close open modals during refresh. Admin defaults to the Calendar view; post-day and edit/history modals must stay stacked above it.
- **Error handling:** Wrap Playwright/external failures in `TerminalPublishError` or `TransientPublishError`, and log unexpected exceptions with `logger.exception(...)` so errors reach `data/logs/postcue.log` and the UI gets actionable messages instead of bare HTTP 500s.
- **Runtime data:** `data/` (DBs, media, logs, workspace mode) is gitignored. Never commit `.env`, secrets, or runtime artifacts. Use Mock Mode and isolated temp data for demos/screenshots.
- **Tests:** Keep tests isolated with `tmp_path` and synthetic placeholders; never include real credentials, tokens, or machine details. `tests/test_ui.py` asserts static UI invariants and polling guards.
- **Docs/screenshots:** `docs/` is the static GitHub Pages site; `docs/screenshots/` assets are referenced by both `README.md` and `docs/index.html`.
