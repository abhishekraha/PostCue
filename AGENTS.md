# PostCue Agent Instructions

Global guardrails live in `$HOME/.agents/AGENTS.md` — read and follow it too.

## Architecture & Entry Points
- FastAPI + async SQLAlchemy/SQLite (WAL) + Alembic; UI is a single vanilla file, `app/static/index.html`, served at `/`. No frontend build step.
- `app/main.py` (`create_app`) owns the app factory and all API routes. `app/worker.py` runs embedded in the API lifespan when `ENABLE_EMBEDDED_WORKER=true`, or standalone via `python -m app.worker`.
- `app/comments.py` owns comment sync/upsert, keyword matching, auto-reply processing, and reply delivery. `ig_comments` and `comment_replies` are created by `migrations/versions/0006_comments.py`; post auto-reply fields (`auto_reply_mode`, `auto_reply_keywords`, `auto_reply_message`) live on `scheduled_posts`.
- Publishers: `app/publishers/graph_api.py` (Meta Graph API) and optional `app/publishers/browser.py` (Playwright). Browser mode requires `requirements-browser.txt` + Chromium; on Windows it runs Playwright in a thread with `ProactorEventLoop`. `GraphApiPublisher` supports both live Graph API and Developer Mode simulation; `BrowserPublisher` supports headless publishing, `list_comments`, `reply_to_comment`, and `PostDeletedError` detection.
- `FERNET_KEY` is required at startup (fail-fast). `python -m app.main --auto-setup` creates `.env` with a new key; `python -m app.security generate-key` prints one.
- `DEV_MODE` (`Settings.dev_mode`) selects Developer Mode; there is no legacy `MOCK_PUBLISH` alias. Startup migrates both workspaces and opens both live (`data/postcue.db`, `data/media/`) and dev (`data/postcue_dev.db`, `data/media_dev/`), then selects one using persisted `data/workspace_mode.json` (`{"dev_mode": true|false}`, which overrides `DEV_MODE`). In Developer Mode, the worker assigns the dev workspace and Graph API calls simulate publishing, comments, and replies. Schema changes require a new Alembic revision under `migrations/versions/`.
- Comment API: `GET /api/comments` (defaults to `filter=unanswered`; supports `all`, `unread`, `account_id`, and `search`), `GET /api/comments/counts`, `POST /api/comments/sync`, `POST /api/comments/{id}/reply`, `PATCH /api/comments/{id}`, `GET /api/comments/browser-scan/status`, and `POST /api/comments/browser-scan/force` (consent-gated with independent DB cooldown keys for `auto` and `force` scopes). Only root-level comments (`parent_ig_comment_id is null`) can be replied to; only unanswered comments are eligible and each comment gets at most one account reply. Comments on `PostStatus.DELETED` posts are cleared and excluded.
- Dev Instagram simulator endpoints are `/api/dev/instagram/posts` and `/api/dev/instagram/posts/{post_id}/comments`; they return `409` unless Developer Mode is active.
- API mutations on accounts/posts/comments must enforce an account's local password via the `X-Account-Password` header when set, including post auto-reply changes, comment replies, read state, and account-scoped comment sync. Never expose tokens, encrypted tokens, or secrets in API responses or logs.
- Live comment features require the `instagram_business_manage_comments` OAuth scope; existing Professional API accounts must reconnect to grant it.
- Audit logging uses logger `postcue.audit`; rolling file logs go to `data/logs/postcue.log` (override with `LOG_FILE`) via `app/logging_config.py`.

## Commands (Windows PowerShell)
- **Run tests:** `.venv\Scripts\python.exe -m pytest`
- **Focus one test:** `.venv\Scripts\python.exe -m pytest tests\test_ui.py -q`
- **Focus comment tests:** `.venv\Scripts\python.exe -m pytest tests\test_comments.py -q`
- **Run API server:** `.venv\Scripts\uvicorn.exe app.main:app --reload`
- **Install optional Chromium:** `.venv\Scripts\playwright.exe install chromium`
- Tests require no external services/network; async tests use `pytest-asyncio` and build isolated apps with `Settings(..., data_dir=tmp_path/..., fernet_key=generate_fernet_key(), enable_embedded_worker=False)`. Use `dev_mode=True/False` for workspace tests.

## Conventions & Gotchas
- **Branching:** Follow global branching rules; work on the current topic branch unless the user explicitly asks to create a new branch. Never commit or push without explicit user approval.
- **UI polling:** `app/static/index.html` calls `setInterval(refreshAll, 5000)`. Never re-append active form containers, overwrite inputs while a modal is open, rebuild `<select>`/chip options unless data changed, or close open modals during refresh. `#comments-list` and `#dev-ig-list` must preserve drafts and skip re-render while a reply/comment input is focused. Admin defaults to the Calendar view; post-day and edit/history modals must stay stacked above it.
- **Auto-reply rules:** `KEYWORDS` matches comma-separated keywords case-insensitively as substrings; `ALL` replies to unanswered root comments only; `OFF` disables auto-replies. Auto-replies run after comment sync, immediately after publish, on worker cycles (`COMMENT_SYNC_INTERVAL_SECONDS`), and when auto-reply settings change on a published post. Never create a second reply for an already-answered comment.
- **Error handling:** Wrap Playwright/external failures in `TerminalPublishError` or `TransientPublishError`, map Graph permission failures to the reconnect/`instagram_business_manage_comments` message, and log unexpected exceptions with `logger.exception(...)` so errors reach `data/logs/postcue.log` and the UI gets actionable messages instead of bare HTTP 500s.
- **Runtime data:** `data/` (DBs, media, logs, workspace mode) is gitignored. Never commit `.env`, secrets, or runtime artifacts. Use Developer Mode and isolated temp data for demos/screenshots.
- **Tests:** Keep tests isolated with `tmp_path` and synthetic placeholders; never include real credentials, tokens, or machine details. `tests/test_ui.py` asserts static UI invariants and polling guards; `tests/test_comments.py` covers comment sync, root-only/one-reply invariants, auto-replies, password checks, Dev Instagram, and publisher endpoints.
- **Docs/screenshots:** `docs/` is the static GitHub Pages site; `docs/screenshots/` assets are referenced by both `README.md` and `docs/index.html`. Update both docs when changing setup, env vars, or features.
