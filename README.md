# PostCue

PostCue is a self-hosted Instagram post scheduler built with FastAPI, async SQLite (WAL mode), Alembic migrations, pluggable storage and publishing providers, and an embedded or standalone polling worker. It supports two account connection modes:

- **Personal / Creator:** one-time browser login via Playwright, with encrypted session cookies stored in SQLite.
- **Business / Creator:** official Instagram Graph API integration with OAuth tokens.

All runtime data, including databases, uploaded media, and rolling audit logs, is stored under `./data/` and is gitignored.

## Interactive Documentation and Setup Wizard

Explore the product overview or use the guided setup wizard tailored to your operating system and preferred tool (`uv`, Python `venv`, or Docker):

- [PostCue Website and Overview](https://abhishekraha.github.io/PostCue/)
- [Launch the Setup Wizard](https://abhishekraha.github.io/PostCue/#setup)

## Screenshots

The screenshots below show PostCue running in Mock Mode with sample data.

| Schedule and preview | Calendar and accounts |
| --- | --- |
| ![PostCue Schedule Post dashboard with image upload, caption templates, live preview, and time presets](docs/screenshots/app-schedule.webp) | ![PostCue Admin calendar view with color-coded posts and connected accounts](docs/screenshots/app-calendar.webp) |
| **Settings, backup, and export** | **Initial account connection** |
| ![PostCue App Settings modal with Mock Mode, Meta OAuth fields, backup, and CSV export](docs/screenshots/app-settings.webp) | ![PostCue first-run account connection screen with local password protection](docs/screenshots/app-onboarding.webp) |

## Features

- **Two connection modes**
  - **Personal / Creator (browser login):** one-time visible Chromium login through Playwright (`requirements-browser.txt`). No Meta Developer App or public image URL is required. Session cookies are encrypted with Fernet in SQLite. Sessions do not renew automatically and must be reconnected if Instagram expires or revokes them.
  - **Business / Creator (Meta OAuth):** official Graph API integration with tokens valid for up to 60 days and automatic renewal within `TOKEN_REFRESH_WINDOW_DAYS` (default: 7 days).
- **Image uploads:** accepts JPEG, PNG, and WebP. JPEG files are stored unchanged. PNG and WebP files are converted to RGB JPEG (`quality=95`, `subsampling=0`), with transparency flattened onto a white background, and a warning is shown before and after upload.
- **Local account passwords:** optional per-account PostCue password, separate from the Instagram password, protecting edits, scheduling, and workspace access.
- **Creator workflow:** Schedule and Draft modes, quick time presets, reusable caption and hashtag templates, List and Calendar views, publish attempt history, CSV export, and JSON backup download.
- **Audit logging and rotation:** structured audit logs are written to `data/logs/postcue.log` (configurable with `LOG_FILE`). Logs rotate on startup, at midnight, and at 5 MB, retaining 14 archives. Logs record HTTP requests, unlock and authentication failures, account changes, media uploads and conversions, drafts and schedules, publish attempts, and workspace switches. Passwords, tokens, and secrets are never logged.

## Configuration

PostCue encrypts stored tokens and browser sessions using Fernet and fails fast on startup if `FERNET_KEY` is missing or invalid.

For first-time local setup, run:

```bash
python -m app.main --auto-setup
```

This creates `.env` with a fresh `FERNET_KEY` and default settings if the file does not exist.

To generate a key manually, run:

```bash
python -m app.security generate-key
```

`FERNET_KEY` can also be supplied through an operating system or container environment variable or a secret-retrieval wrapper before startup. By default, `ENABLE_EMBEDDED_WORKER=true`.

For Docker, if `FERNET_KEY` is not set, the container generates one on first start and saves it to `data/.fernet_key`. Keep the mounted `data` directory to preserve the key and retain access to encrypted account tokens and sessions.

## Running Locally

### uv

```bash
uv venv
uv pip install -r requirements.txt

# Optional: required for Personal / Creator browser login
uv pip install -r requirements-browser.txt
uv run playwright install chromium

uv run uvicorn app.main:app --reload
```

### Python venv

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1

pip install -r requirements.txt

# Optional: required for Personal / Creator browser login
pip install -r requirements-browser.txt
playwright install chromium

# Development server with auto-reload
# Windows Playwright runs through a ProactorEventLoop thread
uvicorn app.main:app --reload

# Direct execution
python -m app.main
```

### Standalone Worker

If the API runs with `ENABLE_EMBEDDED_WORKER=false`, run the scheduler worker separately:

```bash
python -m app.worker
```

## Running with Docker

### docker run

```bash
docker build -t postcue .
docker run --rm -p 8000:8000 \
  -v "${PWD}/data:/app/data" \
  postcue
```

`FERNET_KEY` is optional here. If it is not provided, the container generates one on first start and saves it to `data/.fernet_key`.

### Docker Compose

```bash
docker compose up --build
```

Compose loads settings from `.env` when present. If `FERNET_KEY` is not configured, the container generates one and saves it to `data/.fernet_key`.

> **Note:** In headless Docker containers, use **Import Saved Session** under **Advanced connection options** for browser-based accounts, or use official Meta OAuth.

## Mock Mode

For local development and testing without connecting a real Instagram account, enable Mock Mode by setting `MOCK_PUBLISH=true` in `.env` or by toggling it in the Settings panel. Mock Mode uses a separate SQLite database and media directory, so real accounts and posts are never mixed with test data:

- Live workspace: `data/postcue.db` and `data/media/`
- Mock workspace: `data/postcue_mock.db` and `data/media_mock/`

## Key URLs

- `/` - PostCue dashboard with Schedule and Admin views
- `/docs` - Interactive OpenAPI and Swagger documentation
- `/api/health` - Health check and active mode endpoint

## Running Tests

```bash
.venv\Scripts\python.exe -m pytest   # Windows PowerShell
# or: pytest
```

## Roadmap and License

- See [ROADMAP.md](ROADMAP.md) for planned features deferred beyond the MVP.
- Licensed under the Elastic License 2.0. See [LICENSE](LICENSE).
