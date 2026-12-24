# PostCue

PostCue is a self-hosted, zero-DB-ops Instagram post scheduler built with FastAPI, async SQLite (WAL mode) + Alembic migrations, pluggable storage/publisher interfaces (Playwright browser login for personal/creator accounts **or** official Instagram Graph API `v27.0`), and an embedded or standalone polling worker.

All runtime data (databases, uploaded media, and rolling audit logs) lives under `./data/` (gitignored).

## Interactive Documentation & "Set Me Up" Wizard (GitHub Pages)

> **Skip the wall of text — get set up in 2 minutes.**
>
> Explore the visual product overview or launch the guided step-by-step setup wizard tailored to your OS and preferred tool (`uv`, Python `venv`, or Docker):
>
> - **[PostCue Website & Overview](https://abhishekraha.github.io/PostCue/)**
> - **[Launch the "Set Me Up" Wizard →](https://abhishekraha.github.io/PostCue/#setup)**

To publish updates on GitHub Pages: **Settings → Pages → Build and deployment → Deploy from a branch**, select your branch and `/docs` folder, then save.

## Screenshots

A quick look at PostCue running in Mock Mode with sample data.

| Schedule & preview | Calendar & accounts |
| --- | --- |
| ![PostCue Schedule Post dashboard with image upload, caption templates, live preview, and time presets](docs/screenshots/app-schedule.webp) | ![PostCue Admin calendar view with color-coded posts and connected accounts](docs/screenshots/app-calendar.webp) |
| **Settings, backup & export** | **One-time account connection** |
| ![PostCue App Settings modal with Mock Mode, Meta OAuth fields, backup, and CSV export](docs/screenshots/app-settings.webp) | ![PostCue first-run account connection screen with local password protection](docs/screenshots/app-onboarding.webp) |

## Key Features

- **Two Connection Modes:**
  - **Personal / Creator (Browser Login):** one-time visible Chromium login via Playwright (`requirements-browser.txt`). No Meta Developer App or public image URL required. Session cookies are Fernet-encrypted in SQLite. (Does not auto-renew; reconnect when Instagram expires or revokes the session.)
  - **Business / Creator (Meta OAuth):** official Graph API with tokens valid up to 60 days and automatic renewal inside `TOKEN_REFRESH_WINDOW_DAYS` (default 7 days).
- **Smart Image Uploads:** accepts JPEG, PNG, and WebP. True JPEGs are stored byte-for-byte untouched; PNG and WebP auto-convert to RGB JPEG (`quality=95, subsampling=0`, flattening transparency onto a white background) and show a warning before and after upload.
- **Local Password Lock Screen:** optional per-account local PostCue password (independent of your Instagram password) protecting edits, scheduling, and workspace access.
- **Creator Workflow:** Schedule & Draft modes, quick time presets, reusable caption/hashtag templates, List & Calendar views, Publish Attempt History, CSV export, and JSON backup download.
- **Audit Logging & Log Rotation:** structured audit logs write to `data/logs/postcue.log` (configurable via `LOG_FILE`), rotating automatically on startup, at midnight, and at 5 MB (retaining 14 archives). Records HTTP requests, unlocks/auth denials, account changes, media uploads/conversions, drafts/schedules, publish attempts, and workspace switches — never passwords, tokens, or secrets.

## Configuration & `FERNET_KEY`

PostCue encrypts stored tokens and browser sessions using Fernet and fails fast on startup if `FERNET_KEY` is missing or invalid.

- **First-time local setup:** pass `--auto-setup` to automatically create `.env` with a fresh `FERNET_KEY` and all default settings (if missing) before starting:

```bash
python -m app.main --auto-setup
```

- **Manual key generation:** generate a key anytime with:

```bash
python -m app.security generate-key
```

You can also provide `FERNET_KEY` via an OS/container environment variable (`FERNET_KEY=...`) or a secret-retrieval wrapper before startup.

By default, `ENABLE_EMBEDDED_WORKER=true`.

## Running Locally

### Option 1: `uv`

```bash
uv venv
uv pip install -r requirements.txt
# Optional, for Personal / Creator browser login:
uv pip install -r requirements-browser.txt
uv run playwright install chromium

uv run uvicorn app.main:app --reload
```

### Option 2: Standard Python `venv` & Direct Execution

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Optional, for Personal / Creator browser login:
pip install -r requirements-browser.txt
playwright install chromium

# Development server with auto-reload (Windows Playwright works via ProactorEventLoop thread)
uvicorn app.main:app --reload

# Direct execution
python -m app.main
```

### Standalone Worker

If you run the API with `ENABLE_EMBEDDED_WORKER=false`, run the scheduler worker separately:

```bash
python -m app.worker
```

## Running with Docker

### Plain `docker run`

```bash
docker build -t postcue .
docker run --rm -p 8000:8000 \
  -e FERNET_KEY="your-generated-fernet-key" \
  -v "${PWD}/data:/app/data" \
  postcue
```

### Docker Compose

Ensure `FERNET_KEY` is set in `.env` (or your shell environment), then run:

```bash
docker compose up --build
```

> **Note:** Inside headless Docker containers, use **Import Saved Session** (under *Advanced connection options*) for browser-based accounts, or use official Meta OAuth.

## Key URLs

- `/` — PostCue Dashboard (Schedule & Admin views)
- `/docs` — Interactive OpenAPI / Swagger documentation
- `/api/health` — Health check & active mode endpoint

## Mock Mode (For Developers & Testing)

For local development or testing without connecting a real Instagram account, enable **Mock Mode** (`MOCK_PUBLISH=true` in `.env` or toggled inside **Settings**). Mock Mode uses a completely separate SQLite database and media directory so real accounts and posts never appear in your test workspace:

- Live: `data/postcue.db` + `data/media/`
- Mock: `data/postcue_mock.db` + `data/media_mock/`

## Running Tests

```bash
.venv\Scripts\python.exe -m pytest   # Windows PowerShell
# or: pytest
```

## Roadmap & License

- See [ROADMAP.md](ROADMAP.md) for planned features deferred beyond the MVP.
- Licensed under the Elastic License 2.0 — see [LICENSE](LICENSE).
