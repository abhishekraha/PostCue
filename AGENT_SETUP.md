# PostCue Agent Setup

This file is an executable runbook for AI coding agents setting up PostCue for a user. Follow it dynamically: detect what is installed, ask the user only for choices that require a decision, guide missing-tool installation using official methods, then continue setup and verify the running app.

## Agent contract

- Work inside the PostCue repository root (the directory containing `app/main.py`, `requirements.txt`, and `.env.example`).
- Detect the operating system and shell before choosing commands:
  - Windows PowerShell: use PowerShell syntax or `.venv\Scripts\...` paths.
  - macOS/Linux shells: use POSIX syntax or `.venv/bin/...` paths.
- Prefer direct non-activating paths such as `.venv\Scripts\python.exe` or `.venv/bin/python`.
- Never print, echo, commit, or paste secrets (`FERNET_KEY`, Meta app secrets, OAuth tokens, browser session data, or local passwords). `data/` and `.env` are gitignored; never add them to Git.
- Preserve existing user data: do not delete or overwrite `.env`, `data/`, or an existing `.venv` without explicit user approval.
- Never substitute one setup path for another silently. If the user chooses a tool that is missing, show the official installation method, wait for installation, re-detect the tool, then continue the chosen path.
- Do not run install scripts automatically or use third-party installers. Use only the official installation methods and links listed below; show the command to the user and get explicit approval before executing it or running system-level commands that require administrator/root access.
- Verify the final result with the health endpoint instead of assuming startup succeeded.

## 1. Preflight checks

1. Confirm the repository is present. If the current directory does not contain the PostCue files, ask where to install it, check for Git, then clone and enter the repository:

   ```text
   git clone https://github.com/abhishekraha/PostCue.git
   cd PostCue
   ```

   If Git is missing, tell the user the official download page: <https://git-scm.com/downloads>.

2. Detect the platform and shell (for example `$PSVersionTable` / `$env:OS` on PowerShell, or `uname -s` and `$SHELL` on Unix-like systems).

3. Inspect existing state without changing it:
   - Does `.env` exist? Does it contain a non-empty `FERNET_KEY`? If it contains the legacy `MOCK_PUBLISH` key, note that it is ignored and `DEV_MODE` should be used instead.
   - Does `data/` exist? Does `data/workspace_mode.json` exist? This file stores `{"dev_mode": true|false}` and overrides `DEV_MODE` at startup. If it conflicts with the user's chosen workspace, ask before changing it.
   - Is port `8000` already serving PostCue? Check `http://localhost:8000/api/health` before starting another process. Do not kill existing processes without asking.

4. If `.env` already exists, preserve all unrelated settings and never print its secret values.

## 2. Detect available tools

Run these checks before presenting setup choices. Treat missing tools as unavailable; do not assume a command exists because a similar one does.

| Tool | Check | Requirement / notes |
| --- | --- | --- |
| `uv` | `uv --version` | Preferred Python workflow when installed. |
| Python | Try `python --version`, `python3 --version`, and on Windows `py -3 --version`; use the first real Python 3.11+ interpreter | Needs `venv` and `pip` (`<python> -m venv --help` and `<python> -m pip --version`). Recommended: Python 3.12. |
| Docker | `docker --version` | Also check the daemon is running with `docker info`. |
| Docker Compose | `docker compose version` | Requires Docker Compose v2 plugin. If only `docker-compose` exists, recommend installing the Compose plugin. |
| Git | `git --version` | Only required if cloning PostCue. |

On PowerShell, use:

```powershell
Get-Command uv -ErrorAction SilentlyContinue
uv --version
Get-Command python, python3, py -ErrorAction SilentlyContinue
python --version
py -3 --version
docker --version
docker compose version
docker info
```

On macOS/Linux shells, use:

```sh
command -v uv && uv --version
command -v python3 && python3 --version
command -v python && python --version
docker --version
docker compose version
docker info
```

### Available setup modes

Present the modes dynamically, marking what was detected. Recommended order:

1. **uv + local run** (`uv` available) — fast, self-contained, supports local Playwright browser login.
2. **Python venv + local run** (Python 3.11+ available) — standard `venv` + `pip`; supports local Playwright browser login.
3. **Docker Compose** (Docker + Compose v2 + running daemon available) — isolated container; best for servers/homelabs.
4. **Plain Docker run** (Docker + running daemon available) — single container without Compose.

Do not ask the user to choose a mode that is available without saying why it is recommended. If a preferred mode is missing, still allow the user to select it; see section 4 for official installation instructions.

## 3. Ask the user for required choices

### A. Setup mode

Ask: "Which setup mode would you like: uv, Python venv, Docker Compose, or plain Docker run?"

- If the chosen tool is installed, continue to section 5.
- If the chosen tool is missing, show the matching official installation instructions from section 4, tell the user to install it, wait for confirmation, then re-run the tool check.
- If the tool is still unavailable after installation, explain the likely cause (for example a new shell is needed for `PATH`, Docker Desktop/daemon is not running, or the Python `venv` package is missing) and ask the user to fix it before continuing. Do not silently switch modes.
- If the user has not chosen a mode and one is available, you may recommend the first available mode in the table above.

### B. Workspace and Instagram connection mode

Ask how they want to use PostCue now. Keep the default recommendation **Developer Mode** for first-time/local testing.

- **Developer Mode (recommended for testing):** set `DEV_MODE=true`. Uses isolated workspace files `data/postcue_dev.db` and `data/media_dev/`, simulates publishing, and adds **Dev Instagram** for testing comments and replies without Meta credentials.
- **Live workspace:** set `DEV_MODE=false`. Uses `data/postcue.db` and `data/media/`. Then choose an account connection method:
  - **Personal / Creator browser login:** local Playwright Chromium login window. Requires optional Playwright dependencies. Not usable in a headless Docker container; use saved-session import or Meta OAuth there.
  - **Business / Creator Meta OAuth:** requires Meta app credentials and a reachable `PUBLIC_BASE_URL`; may require HTTPS/public callback reachability depending on Meta's requirements.
  - **Import Saved Session:** can be completed later in the UI; useful when the browser login window cannot be opened on the current machine.

If the user chooses **Docker** plus **browser login**, warn that a visible Chromium login window cannot open inside a headless container. Offer to switch to **Import Saved Session** or **Meta OAuth** before continuing.

## 4. Official installation guidance when a tool is missing

After showing the relevant instructions, wait for the user to install the tool, then re-check availability and continue the original setup path.

### Install uv

Official documentation: <https://docs.astral.sh/uv/getting-started/installation/>

- macOS/Linux:

  ```sh
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```

- Windows PowerShell:

  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```

- Windows alternative via winget:

  ```powershell
  winget install --id=astral-sh.uv -e
  ```

Open a new terminal if `uv` is not immediately found, then verify with `uv --version`.

### Install Python 3.11+

Official downloads: <https://www.python.org/downloads/>

- **Windows:** install the latest Python 3.11+ release from python.org and enable **Add python.exe to PATH** during installation. Verify with `python --version` or `py -3 --version`.
- **macOS:** use the official python.org installer. Verify with `python3 --version`.
- **Linux:** install Python 3.11+ and the `venv`/`pip` packages from your distribution's official repositories. Examples:
  - Debian/Ubuntu: `sudo apt update && sudo apt install -y python3 python3-venv python3-pip`
  - Fedora: `sudo dnf install -y python3 python3-pip`

Verify that the interpreter supports virtual environments: `<python> -m venv --help` and `<python> -m pip --version`.

### Install Docker (and Compose)

Official Docker installation docs:

- Docker Desktop / Docker Engine: <https://docs.docker.com/get-docker/>
- Linux Docker Engine per distribution: <https://docs.docker.com/engine/install/>
- Docker Compose plugin: <https://docs.docker.com/compose/install/>

Install Docker Desktop on Windows/macOS or Docker Engine plus the Compose plugin on Linux. Start Docker Desktop or the Docker daemon, then verify:

```text
docker --version
docker compose version
docker info
```

On Linux, if permission is denied accessing the Docker socket, tell the user to follow Docker's post-install steps (for example adding their user to the `docker` group and re-logging in) or run with appropriate privileges.

### Install Git (only if cloning)

Official downloads: <https://git-scm.com/downloads>. Verify with `git --version`.

## 5. Configure `.env` and workspace settings

### General rules

- Never print secret values. When summarizing configuration, mask values as `<set>` or `<empty>`.
- Preserve existing settings and comments in `.env`.
- For direct Python/uv paths, ensure dependencies are installed before importing `app.security` to generate or repair a key. For Docker paths, the container entrypoint can generate a key automatically.
- Keep `data/` and `.env` out of Git. If an `.env.backup.*` file is created, keep it private and do not stage or commit it.

### Create/repair `.env` for direct Python/uv paths

If `.env` does not exist yet, create it from `.env.example` with a generated Fernet key using the built-in helper after dependencies are installed (this does not print the key):

```text
<python> -c "from app.security import ensure_env_fernet_key; _, message = ensure_env_fernet_key(fail_if_configured=False); print(message)"
```

Where `<python>` is `.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on macOS/Linux, or `uv run python` for uv.

If `.env` already exists with a non-empty `FERNET_KEY`, keep it and do not run `--auto-setup`. If `.env` exists without a key, the helper backs up the file and adds a key.

For a simple first launch with default settings, `python -m app.main --auto-setup` can also create `.env` and start the server. Do not use `--auto-setup` when `.env` already has a configured `FERNET_KEY`; it will fail by design.

### Create `.env` for Docker paths

- Docker Compose loads `.env` if present (`env_file` is optional). If `.env` is absent and Developer Mode / default settings are acceptable, no `.env` is required.
- If `.env` is needed, copy `.env.example` to `.env` and edit settings. Leave `FERNET_KEY` blank to let the container generate and persist a key at `data/.fernet_key`, or set a valid key explicitly.
- Plain `docker run` does not read `.env` automatically; pass `--env-file .env` or `-e` variables explicitly, or omit the env file and let the container generate `data/.fernet_key`.

### Settings to set for the chosen mode

Set these keys in `.env` (or pass them as container/env variables):

| Key | Value to use |
| --- | --- |
| `DEV_MODE` | `true` for Developer Mode, `false` for live workspace. |
| `PUBLIC_BASE_URL` | Usually `http://localhost:8000`; for Meta OAuth, the externally reachable base URL. |
| `ENABLE_EMBEDDED_WORKER` | Keep `true` unless the user wants to run `python -m app.worker` separately. |
| `IG_OAUTH_SCOPES` | Keep the default including `instagram_business_manage_comments` so the comment inbox works. |
| `META_APP_ID`, `META_APP_SECRET` | Only for live Meta OAuth; prompt the user securely and never print or commit them. |
| `META_OAUTH_REDIRECT_URI` | Optional; defaults to `${PUBLIC_BASE_URL}/api/accounts/oauth/callback`. |
| `FERNET_KEY` | Required for direct runs; generated automatically in Docker if omitted. |

If `data/workspace_mode.json` exists, it overrides `DEV_MODE` at startup. If it conflicts with the chosen workspace, tell the user and ask whether to switch the workspace through the PostCue UI/Settings or update that file after backing it up. Do not silently overwrite it.

## 6. Install dependencies and start PostCue

### Path A: uv

Use the installed `uv`:

```sh
uv venv
uv pip install -r requirements.txt
```

If no suitable Python is available, let `uv` install a managed Python and recreate the environment, for example `uv python install 3.12` and `uv venv --python 3.12`.

Only if the user chose live **Personal / Creator browser login** on a local desktop:

```sh
uv pip install -r requirements-browser.txt
uv run playwright install chromium
```

On Linux, Chromium may also need system dependencies; if launch fails, run `uv run playwright install --with-deps chromium` only with user consent for system-level privileges.

Prepare `.env` using the helper in section 5, then start PostCue in a terminal/background process that can stay alive:

```sh
uv run python -m app.main
```

For development with auto-reload, `uv run uvicorn app.main:app --reload` is also supported.

### Path B: Python venv

Use the detected Python 3.11+ interpreter (`python3` on macOS/Linux, `python` or `py -3` on Windows):

```text
<python> -m venv .venv
```

Then install dependencies using the venv Python without requiring activation:

- Windows PowerShell:

  ```powershell
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  ```

- macOS/Linux:

  ```sh
  .venv/bin/python -m pip install -r requirements.txt
  ```

Only if the user chose live **Personal / Creator browser login** on a local desktop:

- Windows PowerShell:

  ```powershell
  .venv\Scripts\pip.exe install -r requirements-browser.txt
  .venv\Scripts\playwright.exe install chromium
  ```

- macOS/Linux:

  ```sh
  .venv/bin/pip install -r requirements-browser.txt
  .venv/bin/playwright install chromium
  ```

Prepare `.env` using the helper in section 5, then start PostCue in a terminal/background process:

- Windows PowerShell:

  ```powershell
  .venv\Scripts\python.exe -m app.main
  ```

- macOS/Linux:

  ```sh
  .venv/bin/python -m app.main
  ```

If the user wants the standalone worker, set `ENABLE_EMBEDDED_WORKER=false` in `.env` and run `<venv-python> -m app.worker` in a second process.

### Path C: Docker Compose

From the repository root:

```sh
docker compose up --build -d
```

Use foreground `docker compose up --build` instead of `-d` if the user prefers seeing logs in the terminal. Confirm the container is running and inspect startup failures with:

```sh
docker compose ps
docker compose logs postcue
```

Data persists in `./data` via the bind mount. If `FERNET_KEY` is not set, the container generates it once and stores it at `data/.fernet_key`.

### Path D: Plain Docker run

Build once:

```sh
docker build -t postcue .
```

Run with an `.env` file if one exists (otherwise omit `--env-file .env` and let the container generate `data/.fernet_key`):

- macOS/Linux:

  ```sh
  docker run --rm -d --name postcue -p 8000:8000 --env-file .env -v "${PWD}/data:/app/data" postcue
  ```

- Windows PowerShell:

  ```powershell
  docker run --rm -d --name postcue -p 8000:8000 --env-file .env -v "${PWD}/data:/app/data" postcue
  ```

For live Meta OAuth without an env file, add the required variables as explicit `-e` flags or create `.env` first. Stop with `docker stop postcue`; use `docker logs postcue` to diagnose failures.

## 7. Verify startup

Wait for the app to become ready, then check the health endpoint:

- PowerShell:

  ```powershell
  Invoke-RestMethod http://localhost:8000/api/health
  ```

- macOS/Linux:

  ```sh
  curl -fsS http://localhost:8000/api/health
  ```

Expected response shape:

```json
{"status":"ok","db_ok":true,"dev_mode":true}
```

`dev_mode` must match the user's chosen workspace. Also verify the UI responds at `http://localhost:8000/`. If the health check fails:

1. Read the process output and `data/logs/postcue.log` (or the configured `LOG_FILE`).
2. Check that port `8000` is not occupied by another service.
3. For Docker, check `docker compose ps`, `docker compose logs postcue`, and that the Docker daemon is running.
4. Fix the specific failure and re-verify; do not report success until `/api/health` returns healthy.

## 8. Post-setup onboarding

Tell the user to open `http://localhost:8000`.

- **Developer Mode:** open **Advanced connection options -> Add Dev Account (Testing)**, enter a handle, and click **Add Dev Account**. Publish a test post to seed sample comments, then try the **Comments** inbox and **Dev Instagram** simulator in the sidebar.
- **Live Personal / Creator browser login:** use **Add Instagram Account** from a local desktop with Playwright installed, or **Advanced connection options -> Import Saved Session** when the login window cannot be opened (for example in Docker).
- **Live Business / Creator Meta OAuth:** configure `META_APP_ID`, `META_APP_SECRET`, and `PUBLIC_BASE_URL` (and optional `META_OAUTH_REDIRECT_URI`), ensure the redirect URI is configured in the Meta app, restart the app, then use **Connect Instagram**. Existing Professional API accounts must reconnect to grant `instagram_business_manage_comments` for comment features.

If the server was started in the background, tell the user how to stop it (`Ctrl+C` for foreground runs, `docker compose down` for Compose, `docker stop postcue` for plain Docker).

## 9. Troubleshooting quick reference

- **`FERNET_KEY` missing/invalid:** generate/repair it with `python -m app.security generate-key` or the `ensure_env_fernet_key` helper; never use a real secret in a committed file.
- **`MOCK_PUBLISH` found in `.env`:** it is ignored. Replace it with `DEV_MODE=true` or `DEV_MODE=false`.
- **Mode does not match `DEV_MODE`:** check `data/workspace_mode.json`; its saved `dev_mode` value overrides `.env` at startup.
- **Python command not found or too old:** install Python 3.11+ using the official source, reopen the terminal, and re-check `python`, `python3`, or `py -3`.
- **`venv` creation fails on Linux:** install the distribution's `python3-venv` package, then retry.
- **Docker command fails:** confirm Docker Desktop/daemon is running, the user has socket permissions, and `docker compose version` works.
- **Playwright browser launch fails:** confirm `requirements-browser.txt` and Chromium were installed for the chosen environment; on Linux, system libraries may be required via the Playwright `--with-deps` option.
- **OAuth fails:** confirm `META_APP_ID`, `META_APP_SECRET`, `PUBLIC_BASE_URL`, redirect URI, and the `instagram_business_manage_comments` scope; check logs without exposing secrets.

## 10. Final report to the user

Summarize:

- Setup path chosen (`uv`, Python venv, Docker Compose, or plain Docker).
- Workspace mode (`Developer Mode` or `Live`) and health-check result.
- URL to open: `http://localhost:8000`.
- Where data and logs are stored (`data/`, `data/logs/postcue.log`).
- Whether Playwright was installed.
- Any files created (`.env`, `.venv`, `data/`) and whether the server is currently running.
- Exact command to stop/restart the server.
- Required next step for their chosen connection method, including reconnecting existing Meta accounts for comment permissions.
