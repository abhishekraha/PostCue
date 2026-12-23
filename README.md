# PostCue

PostCue is a self-hosted, zero-DB-ops Instagram post scheduler MVP built with FastAPI, async SQLite (WAL mode) + Alembic migrations, pluggable storage/publisher interfaces (Instagram Graph API `v27.0` with mock mode enabled by default), and an embedded or standalone polling worker.

All runtime data (database and uploaded media) lives under `./data/`.

## Configuration & `FERNET_KEY`

PostCue encrypts stored access tokens using Fernet and fails fast on startup if `FERNET_KEY` is missing or invalid.

Generate a key:

```bash
python -m app.security generate-key
```

Provide `FERNET_KEY` using any of the following:

- A `.env` file (copy `.env.example` to `.env` and fill in `FERNET_KEY=...`)
- An OS or container environment variable (`FERNET_KEY=...`)
- A secret-retrieval wrapper that injects `FERNET_KEY` into the process environment before startup

By default, `MOCK_PUBLISH=true` and `ENABLE_EMBEDDED_WORKER=true`.

## Running Locally

### Option 1: `uv` (recommended self-contained environment)

```bash
uv venv
uv pip install -r requirements.txt
uv run uvicorn app.main:app --reload
```

### Option 2: Standard Python `venv` & Direct Execution

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Development server with auto-reload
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

## Key URLs

- `/` — Minimal plain HTML/JS test UI
- `/docs` — Interactive OpenAPI / Swagger documentation
- `/api/health` — Health check endpoint

## Roadmap & License

- See [ROADMAP.md](ROADMAP.md) for planned features deferred beyond the MVP.
- Licensed under the Elastic License 2.0 — see [LICENSE](LICENSE).
