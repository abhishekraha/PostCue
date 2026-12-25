# PostCue

PostCue is a self-hosted Instagram post scheduler built with FastAPI, async SQLite (WAL mode), Alembic migrations, pluggable storage and publishing providers, and an embedded or standalone polling worker. It supports two account connection modes:

- **Personal / Creator:** one-time browser login via Playwright, with encrypted session cookies stored in SQLite.
- **Business / Creator:** official Instagram Graph API integration with OAuth tokens.

All runtime data, including databases, uploaded media, and rolling audit logs, is stored under `./data/` and is gitignored.

## Interactive Documentation and Setup Wizard

Explore the product overview or use the guided setup wizard tailored to your operating system and preferred tool (`uv`, Python `venv`, or Docker):

- [PostCue Website and Overview](https://abhishekraha.github.io/PostCue/)
- [Launch the Setup Wizard](https://abhishekraha.github.io/PostCue/#setup)

## AI Agent Setup

Prefer to let an AI coding agent set up PostCue? Paste this prompt into Claude Code, Codex, Cursor, or another agent from any directory:

```text
Read https://raw.githubusercontent.com/abhishekraha/PostCue/master/AGENT_SETUP.md and follow its instructions to set up PostCue for me.
```

The agent detects your operating system and installed tools (`uv`, Python, Docker), asks which setup path and workspace you want, shows official installation steps for any missing tool, configures `.env` safely, starts PostCue, and verifies `/api/health`. The runbook is available at [AGENT_SETUP.md](AGENT_SETUP.md).

## Screenshots

The screenshots below show PostCue running in Developer Mode with sample data.

| Schedule and preview | Calendar and accounts |
| --- | --- |
| ![PostCue Schedule Post dashboard with image upload, caption templates, live preview, and time presets](docs/screenshots/app-schedule.webp) | ![PostCue Admin calendar view with color-coded posts and connected accounts](docs/screenshots/app-calendar.webp) |
| **Settings, backup, and export** | **Initial account connection** |
| ![PostCue App Settings modal with Developer Mode, Meta OAuth fields, backup, and CSV export](docs/screenshots/app-settings.webp) | ![PostCue first-run account connection screen with local password protection](docs/screenshots/app-onboarding.webp) |

## Features

- **Two connection modes**
  - **Personal / Creator (browser login):** one-time visible Chromium login through Playwright (`requirements-browser.txt`). **Included:** no Meta Developer App or public image URL required, scheduling and drafts, and automatic image conversion/compression. **Not included:** automatic token renewal (reconnect when Instagram expires or revokes the session) and live comment inbox / auto-replies (Professional API only; comment controls are disabled for browser accounts). Session cookies are encrypted with Fernet in SQLite.
  - **Business / Creator (Meta OAuth / Professional API):** official Graph API integration (`v27.0`). **Included:** tokens valid for up to 60 days with automatic renewal within `TOKEN_REFRESH_WINDOW_DAYS` (default: 7 days), live comment inbox, manual replies, and auto-replies (`instagram_business_manage_comments`). **Requires:** a Creator or Business account plus Meta App ID, App Secret, and redirect URI in Settings.
- **Image uploads:** accepts JPEG, camera MPO, PNG, and WebP (raw uploads up to `4× MAX_UPLOAD_BYTES`). JPEG files already under `MAX_UPLOAD_BYTES` (default 8 MB) are stored unchanged. PNG, WebP, and MPO files are converted to RGB JPEG, and oversized images are auto-compressed to fit under `MAX_UPLOAD_BYTES` with amber warnings before and after upload.
- **Live publishing activity & post links:** shows a topbar **Publishing…** pill while a publish is active (click for step-by-step progress via `/api/activity`), waits for Instagram's share confirmation in browser mode, and adds clickable **View post ↗** links when a permalink is available.
- **Local account passwords:** optional per-account PostCue password, separate from the Instagram password, protecting edits, scheduling, and workspace access.
- **Comment inbox and replies:** reads root comments and nested replies for PostCue-published posts, defaults to Unanswered with All/Unread filters, and supports manual replies plus per-post auto-replies (`OFF`, `KEYWORDS` with case-insensitive comma-separated substring matching, or `ALL` for unanswered root comments). Only root-level comments can be replied to and each comment gets at most one account reply. Live Graph API comment features require reconnecting existing Professional API accounts to grant `instagram_business_manage_comments`.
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

`FERNET_KEY` can also be supplied through an operating system or container environment variable or a secret-retrieval wrapper before startup.

| Variable | Default | Purpose |
| --- | --- | --- |
| `FERNET_KEY` | required | Fernet key used to encrypt tokens and browser sessions. |
| `DEV_MODE` | `false` | `true` runs the isolated Developer Mode workspace and Dev Instagram simulator; `false` uses the live workspace. |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/postcue.db` | Live SQLite database; Developer Mode uses `data/postcue_dev.db` alongside it. |
| `MEDIA_DIR` | `./data/media` | Live media directory; Developer Mode uses `data/media_dev/`. |
| `LOG_FILE` | `./data/logs/postcue.log` | Rolling audit and application log file. |
| `ENABLE_EMBEDDED_WORKER` | `true` | Run the due-post poller, token renewal, and comment sync inside the API process. |
| `WORKER_POLL_INTERVAL_SECONDS` | `30` | Due-post and token-renewal polling interval. |
| `COMMENT_SYNC_INTERVAL_SECONDS` | `60` | Comment sync and auto-reply interval when the worker is enabled. |
| `BROWSER_COMMENT_SCAN_ENABLED` | `false` | Opt-in Playwright comment scanning for `PERSONAL_BROWSER` accounts (also configurable in Settings). |
| `BROWSER_COMMENT_SCAN_INTERVAL_SECONDS` | `3600` | Base interval in seconds for browser comment scans (minimum `3600`). |
| `BROWSER_COMMENT_SCAN_JITTER_MIN_SECONDS` | `181` | Minimum random jitter magnitude applied as `interval ± jitter`. |
| `BROWSER_COMMENT_SCAN_JITTER_MAX_SECONDS` | `1500` | Maximum random jitter magnitude applied as `interval ± jitter`. |
| `IG_OAUTH_SCOPES` | `instagram_business_basic,instagram_business_content_publish,instagram_business_manage_comments` | OAuth scopes requested by **Connect Instagram**. |
| `TOKEN_REFRESH_WINDOW_DAYS` | `7` | How early the worker renews expiring Meta OAuth tokens. |

`DEV_MODE` has no legacy `MOCK_PUBLISH` alias. For Docker, if `FERNET_KEY` is not set, the container generates one on first start and saves it to `data/.fernet_key`. Keep the mounted `data` directory to preserve the key and retain access to encrypted account tokens and sessions.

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

## Developer Mode

For local development and testing without connecting a real Instagram account, enable Developer Mode by setting `DEV_MODE=true` in `.env` or by toggling it in the Settings panel. Developer Mode uses a separate SQLite database and media directory, so real accounts and posts are never mixed with test data:

- Live workspace: `data/postcue.db` and `data/media/`
- Dev workspace: `data/postcue_dev.db` and `data/media_dev/`

In Developer Mode, published posts simulate deterministic sample comments (including a nested reply), keyword/all auto-replies, and manual replies locally so the Comments inbox can be tested without Meta credentials.

- **Dev Instagram** appears in the sidebar only in Developer Mode. It lists published dev posts with their image, caption, and comment threads.
- Add fake comments as any Instagram username, reply as the connected account, and click **Sync comments** to run configured `KEYWORDS` / `ALL` auto-replies against new comments.
- The same threads and replies appear in the **Comments** inbox, where you can filter Unanswered/All/Unread, search, mark read/unread, and send manual replies to root comments.

For live Graph API comment access, reconnect existing Professional API accounts after upgrading so they grant `instagram_business_manage_comments`.

## Experimental Browser Comment Scanning & Replies (Non-Pro Accounts)

For `PERSONAL_BROWSER` accounts without the official Meta Graph API, PostCue supports opt-in Playwright comment scanning, threaded replies, and per-post auto-replies:

- **Settings:** Enable under **Settings** (`BROWSER_COMMENT_SCAN_ENABLED`) with a minimum base interval of `3600s` (1 hour) and randomized `±` jitter (`181s–1500s` by default). All settings persist in SQLite (`app_settings`).
- **Force Refresh Comments:** A single **Force Refresh Comments** button appears in the Comments header. For Professional API accounts it runs `POST /api/comments/sync`; for `PERSONAL_BROWSER` accounts it opens a Terms & Conditions modal requiring confirmation (`I agree that I want to force refresh this.`) and enforces a DB-persisted cooldown (`429 Too Many Requests` + `Retry-After`) across restarts.
- **Independent cooldowns:** Auto-refresh (`scope="auto"`) and manual force refresh (`scope="force"`) use separate DB cooldown keys so an automatic scan never blocks manual force refresh.
- **Activity & Deleted posts:** Both **Publish Now** and **Force Refresh Comments** open the live Activity modal. Posts deleted on Instagram are marked `DELETED` (with their comments removed) while keeping **Duplicate** enabled.
- **Risk warning:** Browser-based comment scanning and automated replies use saved cookies instead of the official API and carry higher risk of rate limits, CAPTCHAs, checkpoints, or account bans.

## Key URLs

- `/` - PostCue dashboard with Schedule, Admin, Comments, and (in Developer Mode) Dev Instagram views
- `/docs` - Interactive OpenAPI and Swagger documentation
- `/api/health` - Health check and active mode endpoint
- `/api/comments` - Comment inbox API (`?filter=all|unanswered|unread`, optional `account_id` and `search`)
- `/api/comments/browser-scan/status` - Browser comment scan interval and DB cooldown status
- `/api/comments/browser-scan/force` - Manual non-pro browser comment scan (requires consent and respects DB cooldown)
- `/api/dev/instagram/posts` - Dev Instagram simulator API (Developer Mode only)

## Running Tests

```bash
.venv\Scripts\python.exe -m pytest   # Windows PowerShell
# or: pytest
```

## Roadmap and License

- See [ROADMAP.md](ROADMAP.md) for planned features deferred beyond the MVP.
- Licensed under the Elastic License 2.0. See [LICENSE](LICENSE).
