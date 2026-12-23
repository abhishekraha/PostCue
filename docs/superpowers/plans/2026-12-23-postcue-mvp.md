# PostCue MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build PostCue, a self-hosted, zero-DB-ops Instagram post scheduler MVP with an async FastAPI REST API, SQLite (WAL) persistence + Alembic migrations, pluggable storage/publisher interfaces (Graph API v27.0 + mock mode), an embedded/standalone polling worker, a minimal HTML/JS test UI, Docker packaging, and `ROADMAP.md`.

**Architecture:** Single Python 3.12+ FastAPI application backed by disk-based SQLite (`./data/postcue.db`) via SQLAlchemy 2.0 async + `aiosqlite`. Local disk media storage sits behind `StorageProvider`, Instagram publishing sits behind `Publisher` (`GraphApiPublisher` with `MOCK_PUBLISH=true` default), and scheduling uses an `asyncio` polling worker with SQLite-safe atomic `UPDATE ... WHERE status IN (...)` claiming and `publish_attempts` audit logging. All runtime state lives under `./data/`.

**Tech Stack:** Python 3.12+, FastAPI, Uvicorn, Pydantic Settings, SQLAlchemy 2.0 (async), `aiosqlite`, Alembic, Pillow, `cryptography` (Fernet), `httpx`, `python-multipart`, `pytest`, `pytest-asyncio`, Docker / Docker Compose.

**Spec:** User prompt in this conversation (PostCue MVP specification, Sections 1–9).

## Global Constraints

- Runs directly on a laptop (`uvicorn app.main:app --reload`) or as a single Docker container (`Dockerfile` + lightweight `docker-compose.yml` mounting `./data:/app/data`).
- No external database server (no Postgres, MySQL, Redis, or Kafka); SQLite at `./data/postcue.db`.
- On every SQLite connection run: `PRAGMA journal_mode=WAL;`, `PRAGMA busy_timeout=5000;`, `PRAGMA foreign_keys=ON;`.
- Media stored under `./data/media/` behind abstract `StorageProvider`.
- Publishing behind abstract `Publisher`; `GraphApiPublisher` targets Instagram Graph API `v27.0` with `MOCK_PUBLISH=true` default in `.env.example`.
- Temporary UI is a single plain HTML + vanilla JS (`fetch()`) file at `app/static/index.html` — no Node, React, Vue, or Tailwind build step.
- No browser automation / Playwright / Chromium in the MVP (deferred to `ROADMAP.md`).
- `FERNET_KEY` fails fast on startup if missing or invalid, with an actionable error message pointing to `python -m app.security generate-key` and instructions for setting it via `.env`, OS/container environment variable, or a custom secret-retrieval provider.
- Support both `uv` (self-contained `.venv`) and standard Python (`venv` / direct `python -m app.main` and `python -m app.worker`) in local dev and `README.md`; keep `Dockerfile` on `python:3.12-slim`.
- Branching guardrail: work on `feature/postcue-mvp`; never commit/push directly to `master` or `main`.
- Commit message guardrail: NO type prefixes (`feat:`, `fix:`, `chore:`, `docs:`). Use a clear descriptive title line (plus optional blank line and bullet details for larger commits).
- Test hygiene: never include real system IPs, usernames, emails, hostnames, or local user paths in test fixtures or assertions.

## Review Focus

1. **Path traversal via uploaded filenames or storage keys** — uploading `../../escape.jpg` must generate a safe UUID storage key, and resolving a key outside `media_dir` must raise `ValueError`.
2. **Corrupt or spoofed non-JPEG bytes sent with `image/jpeg` content type** — `POST /api/media` must reject invalid images with HTTP `400` and leave no orphan file on disk.
3. **Invalid `user_timezone` or timezone-aware `scheduled_at`** — `POST /api/posts` and `PATCH /api/posts/{id}` must reject unknown IANA timezone names with HTTP `422` and handle both naive (interpreted in `user_timezone`) and aware datetimes cleanly into UTC.
4. **Deleting an account that still has scheduled posts** — with `PRAGMA foreign_keys=ON`, `DELETE /api/accounts/{id}` must return HTTP `409` instead of an unhandled `IntegrityError` (`500`).
5. **Caption exceeding 2,200 chars or editing/cancelling in invalid states** — API must return HTTP `422` for captions > 2,200 chars and HTTP `409` when patching outside `DRAFT`/`SCHEDULED` or cancelling outside `SCHEDULED`.

---

### Task 1: Project Scaffolding, Config, Security & Storage

**Files:**
- Create: `requirements.txt`
- Create: `.gitignore`
- Create: `.env.example`
- Create: `app/__init__.py`
- Create: `app/config.py`
- Create: `app/security.py`
- Create: `app/storage.py`
- Test: `tests/test_config_security_storage.py`

**Interfaces:**
- Produces:
  - `Settings` (in `app/config.py`) with fields: `database_url: str = "sqlite+aiosqlite:///./data/postcue.db"`, `data_dir: Path = Path("./data")`, `media_dir: Path = Path("./data/media")`, `max_upload_bytes: int = 8 * 1024 * 1024`, `mock_publish: bool = True`, `enable_embedded_worker: bool = True`, `worker_poll_interval_seconds: int = 30`, `worker_max_retries: int = 3`, `worker_base_backoff_seconds: int = 30`, `fernet_key: str = ""`, `ig_graph_api_version: str = "v27.0"`, `ig_graph_api_base_url: str = "https://graph.instagram.com"`, `cors_origins: list[str] = ["*"]`, `public_base_url: str = "http://localhost:8000"`.
  - `get_settings() -> Settings` and `ensure_data_dirs(settings: Settings) -> None`.
  - `TokenCipher` (in `app/security.py`) with `encrypt(plaintext: str | None) -> str | None` and `decrypt(ciphertext: str | None) -> str | None`, plus `validate_fernet_key(key: str) -> TokenCipher` raising a clear `ValueError` with setup instructions pointing to `python -m app.security generate-key` (covering `.env`, OS/container env vars, and a custom secret-provider hook).
  - `if __name__ == "__main__":` CLI in `app/security.py` supporting `python -m app.security generate-key`.
  - `StorageProvider(ABC)` (in `app/storage.py`) with `# TODO` pointing to `ROADMAP.md` (Phase 3 cloud object storage): `async def save(self, data: bytes, extension: str) -> str`, `def get_path(self, storage_key: str) -> Path`, `async def delete(self, storage_key: str) -> None`.
  - `LocalStorage(StorageProvider)` storing files under `media_dir` with UUID4 filenames and containment checks.

- [ ] **Step 1: Write the failing test**

```python
from pathlib import Path
import pytest
from cryptography.fernet import Fernet
from app.config import Settings, ensure_data_dirs
from app.security import TokenCipher
from app.storage import LocalStorage

def test_ensure_data_dirs_creates_directories(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data", media_dir=tmp_path / "data" / "media")
    ensure_data_dirs(settings)
    assert settings.data_dir.is_dir()
    assert settings.media_dir.is_dir()

def test_token_cipher_round_trip_and_none():
    key = Fernet.generate_key().decode()
    cipher = TokenCipher(key)
    assert cipher.encrypt(None) is None
    assert cipher.decrypt(None) is None
    token = "example-access-token"
    encrypted = cipher.encrypt(token)
    assert encrypted != token
    assert cipher.decrypt(encrypted) == token

def test_token_cipher_requires_valid_key():
    with pytest.raises(ValueError, match="python -m app.security generate-key"):
        TokenCipher("")
    with pytest.raises(ValueError, match="FERNET_KEY"):
        TokenCipher("not-a-valid-key")

@pytest.mark.asyncio
async def test_local_storage_save_read_delete_and_blocks_traversal(tmp_path: Path):
    storage = LocalStorage(tmp_path / "media")
    key = await storage.save(b"jpeg-bytes", ".jpg")
    path = storage.get_path(key)
    assert path.exists()
    assert path.read_bytes() == b"jpeg-bytes"
    assert key.endswith(".jpg")
    with pytest.raises(ValueError, match="Invalid storage key"):
        storage.get_path("../../escape.jpg")
    await storage.delete(key)
    assert not path.exists()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_config_security_storage.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app'`

- [ ] **Step 3: Create scaffolding and implement `config.py`, `security.py`, `storage.py`**

- Create `requirements.txt` pinning compatible ranges for `fastapi`, `uvicorn[standard]`, `pydantic-settings`, `sqlalchemy[asyncio]>=2.0`, `aiosqlite`, `alembic`, `pillow`, `cryptography`, `httpx`, `python-multipart`, `tzdata`, `pytest`, `pytest-asyncio`.
- Create `.gitignore` ignoring `data/`, `.env`, `__pycache__/`, `*.pyc`, `.pytest_cache/`, `.venv/`, `venv/`.
- Create `.env.example` with `MOCK_PUBLISH=true`, `ENABLE_EMBEDDED_WORKER=true`, `WORKER_POLL_INTERVAL_SECONDS=30`, `DATABASE_URL=sqlite+aiosqlite:///./data/postcue.db`, `MEDIA_DIR=./data/media`, `FERNET_KEY=`, `PUBLIC_BASE_URL=http://localhost:8000`, `IG_GRAPH_API_VERSION=v27.0`, `IG_GRAPH_API_BASE_URL=https://graph.instagram.com`.
- Implement `app/__init__.py`, `app/config.py`, `app/security.py`, and `app/storage.py` matching the Interfaces block.
  - `Settings` uses `SettingsConfigDict(env_file=".env", extra="ignore")`.
  - `LocalStorage.save` writes under `self.media_dir` using `f"{uuid4().hex}{ext}"` (normalizing leading `.`).
  - `LocalStorage.get_path` resolves target and verifies `target.is_relative_to(self.media_dir.resolve())`, raising `ValueError("Invalid storage key")` otherwise.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_config_security_storage.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add requirements.txt .gitignore .env.example app/__init__.py app/config.py app/security.py app/storage.py tests/test_config_security_storage.py
git commit -m "Add project scaffolding, config, token encryption, and local storage"
```

---

### Task 2: Async SQLite Database, ORM Models & Alembic Migrations

**Files:**
- Create: `alembic.ini`
- Create: `migrations/env.py`
- Create: `migrations/script.py.mako`
- Create: `migrations/versions/0001_initial_schema.py`
- Create: `app/db.py`
- Create: `app/models.py`
- Test: `tests/test_db_and_migrations.py`

**Interfaces:**
- Consumes: `Settings` from `app/config.py`.
- Produces:
  - `Base(DeclarativeBase)` in `app/models.py`.
  - String enums: `AccountType(PROFESSIONAL_API)`, `PostStatus(DRAFT, SCHEDULED, PROCESSING_CONTAINER, CONTAINER_READY, PUBLISHING, PUBLISHED, CANCELLED, FAILED_RETRYABLE, FAILED_TERMINAL)`.
  - ORM models in `app/models.py`: `SocialAccount`, `MediaAsset`, `ScheduledPost`, `PublishAttempt` with all columns specified in Section 4 of the spec. Use `DateTime(timezone=True)` for all UTC timestamp columns and UUID string PKs (`default=lambda: str(uuid4())`).
  - `create_db_engine(database_url: str) -> AsyncEngine` (attaches SQLite `connect` listener running `PRAGMA journal_mode=WAL;`, `PRAGMA busy_timeout=5000;`, `PRAGMA foreign_keys=ON;`).
  - `create_session_maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]`.
  - `run_migrations(database_url: str) -> None` (executes Alembic `upgrade head` against `database_url`, ensuring parent directory exists for SQLite file paths).
  - `check_db_health(session: AsyncSession) -> bool`.

- [ ] **Step 1: Write the failing test**

```python
from pathlib import Path
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from app.db import create_db_engine, create_session_maker, run_migrations
from app.models import MediaAsset, PostStatus, ScheduledPost, SocialAccount

@pytest.mark.asyncio
async def test_migrations_create_tables_and_pragmas_enabled(tmp_path: Path):
    db_file = tmp_path / "data" / "test.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    run_migrations(url)
    run_migrations(url)  # idempotent
    engine = create_db_engine(url)
    try:
        async with engine.connect() as conn:
            journal = (await conn.execute(text("PRAGMA journal_mode;"))).scalar_one()
            busy = (await conn.execute(text("PRAGMA busy_timeout;"))).scalar_one()
            fks = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar_one()
            tables = set((await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table';"))).scalars().all())
        assert journal.lower() == "wal"
        assert busy == 5000
        assert fks == 1
        assert {"social_accounts", "media_assets", "scheduled_posts", "publish_attempts"}.issubset(tables)
    finally:
        await engine.dispose()

@pytest.mark.asyncio
async def test_foreign_keys_are_enforced(tmp_path: Path):
    db_file = tmp_path / "data" / "fk.db"
    url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    run_migrations(url)
    engine = create_db_engine(url)
    session_maker = create_session_maker(engine)
    try:
        async with session_maker() as session:
            post = ScheduledPost(
                account_id="missing-account",
                media_asset_id="missing-media",
                caption="hello",
                scheduled_at=None,
                user_timezone="UTC",
                status=PostStatus.SCHEDULED.value,
            )
            session.add(post)
            with pytest.raises(IntegrityError):
                await session.commit()
    finally:
        await engine.dispose()
```

Note: adjust `scheduled_at` in the FK test to a real UTC `datetime` so `NOT NULL` isn't what triggers `IntegrityError` (use `datetime.now(timezone.utc)`).

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_db_and_migrations.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.db'`

- [ ] **Step 3: Implement `app/models.py`, `app/db.py`, `alembic.ini`, and `migrations/`**

- `app/models.py`: define `Base`, `AccountType`, `PostStatus`, `SocialAccount`, `MediaAsset`, `ScheduledPost`, `PublishAttempt` with exact column names from Section 4, FK constraints, and relationship `ScheduledPost.attempts`.
- `app/db.py`: attach SQLAlchemy `event.listen(engine.sync_engine, "connect", ...)` for the three SQLite pragmas; implement `run_migrations` converting `sqlite+aiosqlite:///` to `sqlite:///` for synchronous Alembic `command.upgrade(cfg, "head")`.
- `migrations/env.py` and `migrations/versions/0001_initial_schema.py`: create all four tables cleanly.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_db_and_migrations.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git add alembic.ini migrations app/db.py app/models.py tests/test_db_and_migrations.py
git commit -m "Add async SQLite engine, ORM models, and initial Alembic migration"
```

---

### Task 3: Publisher Interface & Instagram Graph API v27.0 Publisher (with Mock Mode)

**Files:**
- Create: `app/publishers/__init__.py`
- Create: `app/publishers/base.py`
- Create: `app/publishers/graph_api.py`
- Test: `tests/test_publisher.py`

**Interfaces:**
- Produces:
  - In `app/publishers/base.py` (with `# TODO` referencing `ROADMAP.md` for Phase 3 formats & Phase 4 browser worker):
    - `ContainerResult(container_id: str, raw_payload: dict)`
    - `ContainerStatus(status_code: str, raw_payload: dict)`
    - `PublishResult(media_id: str, raw_payload: dict)`
    - `TransientPublishError(Exception)` (stores `payload: dict | None = None`)
    - `TerminalPublishError(Exception)` (stores `payload: dict | None = None`)
    - `Publisher(ABC)` with `publisher_type: str` and async methods:
      - `create_container(self, *, ig_user_id: str, access_token: str | None, image_url: str, caption: str) -> ContainerResult`
      - `check_container_status(self, *, container_id: str, access_token: str | None) -> ContainerStatus`
      - `publish_container(self, *, ig_user_id: str, access_token: str | None, creation_id: str) -> PublishResult`
  - In `app/publishers/graph_api.py`:
    - `GraphApiPublisher(Publisher)` taking `mock_publish: bool = True`, `api_version: str = "v27.0"`, `base_url: str = "https://graph.instagram.com"`, `http_client: httpx.AsyncClient | None = None`.

- [ ] **Step 1: Write the failing test**

```python
import httpx
import pytest
from app.publishers.base import TerminalPublishError, TransientPublishError
from app.publishers.graph_api import GraphApiPublisher

@pytest.mark.asyncio
async def test_mock_publisher_full_flow():
    publisher = GraphApiPublisher(mock_publish=True)
    container = await publisher.create_container(
        ig_user_id="12345", access_token=None, image_url="https://example.com/a.jpg", caption="hi"
    )
    assert container.container_id.startswith("mock_container_")
    status = await publisher.check_container_status(container_id=container.container_id, access_token=None)
    assert status.status_code == "FINISHED"
    published = await publisher.publish_container(
        ig_user_id="12345", access_token=None, creation_id=container.container_id
    )
    assert published.media_id.startswith("mock_media_")

@pytest.mark.asyncio
async def test_live_publisher_calls_v27_endpoints():
    calls = []
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "c_1"})
        if request.url.path.endswith("/c_1"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.url.path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m_1"})
        return httpx.Response(404, json={"error": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        publisher = GraphApiPublisher(mock_publish=False, api_version="v27.0", http_client=client)
        container = await publisher.create_container(
            ig_user_id="1784", access_token="tok", image_url="https://example.com/img.jpg", caption="cap"
        )
        status = await publisher.check_container_status(container_id=container.container_id, access_token="tok")
        published = await publisher.publish_container(
            ig_user_id="1784", access_token="tok", creation_id=container.container_id
        )
    assert container.container_id == "c_1"
    assert status.status_code == "FINISHED"
    assert published.media_id == "m_1"
    assert calls[0] == ("POST", "https://graph.instagram.com/v27.0/1784/media")
    assert calls[1][0] == "GET" and "/v27.0/c_1?fields=status_code" in calls[1][1]
    assert calls[2] == ("POST", "https://graph.instagram.com/v27.0/1784/media_publish")

@pytest.mark.asyncio
async def test_live_publisher_error_classification():
    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "temporary"}})
    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "invalid token"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_500)) as c500:
        pub = GraphApiPublisher(mock_publish=False, http_client=c500)
        with pytest.raises(TransientPublishError):
            await pub.create_container(ig_user_id="1", access_token="t", image_url="https://example.com/1.jpg", caption="c")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_400)) as c400:
        pub = GraphApiPublisher(mock_publish=False, http_client=c400)
        with pytest.raises(TerminalPublishError):
            await pub.create_container(ig_user_id="1", access_token="t", image_url="https://example.com/1.jpg", caption="c")
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_publisher.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.publishers'`

- [ ] **Step 3: Implement `app/publishers/__init__.py`, `base.py`, and `graph_api.py`**

- Map HTTP `429`, `5xx`, and `httpx.RequestError` to `TransientPublishError`.
- Map other HTTP `4xx` responses (and container `status_code` in `{"ERROR", "EXPIRED"}`) to `TerminalPublishError`.
- In mock mode, return `mock_container_<hex>` / `FINISHED` / `mock_media_<hex>` with `mock: True` in `raw_payload`.
- `publisher_type` is `"graph_api_mock"` when `mock_publish=True` else `"graph_api"`.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_publisher.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git add app/publishers tests/test_publisher.py
git commit -m "Add Publisher interface and Instagram Graph API v27.0 publisher with mock mode"
```

---

### Task 4: Scheduler Worker & Atomic SQLite Job Claiming

**Files:**
- Create: `app/worker.py`
- Test: `tests/test_worker.py`

**Interfaces:**
- Consumes: `Settings` (`app/config.py`), `TokenCipher` (`app/security.py`), `Publisher`, `TransientPublishError`, `TerminalPublishError` (`app/publishers/base.py`), ORM models (`app/models.py`).
- Produces:
  - `claim_due_post_ids(session_maker, now: datetime) -> list[str]` (uses `UPDATE scheduled_posts SET status = 'PROCESSING_CONTAINER', updated_at = :now WHERE id = :id AND status IN ('SCHEDULED', 'FAILED_RETRYABLE')` and checks `result.rowcount == 1`).
  - `try_claim_post(session_maker, post_id: str, now: datetime) -> bool`.
  - `process_claimed_post(session_maker, post_id: str, *, publisher: Publisher, cipher: TokenCipher, settings: Settings, now: datetime | None = None, container_poll_delay: float = 0.0) -> None`.
  - `run_once(session_maker, *, publisher: Publisher, cipher: TokenCipher, settings: Settings, now: datetime | None = None) -> int` (returns count of claimed posts processed).
  - `run_worker_loop(session_maker, *, publisher: Publisher, cipher: TokenCipher, settings: Settings, stop_event: asyncio.Event) -> None`.
  - `if __name__ == "__main__":` standalone CLI entrypoint (`python -m app.worker`).

- [ ] **Step 1: Write the failing test**

```python
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from sqlalchemy import select
from app.config import Settings
from app.db import create_db_engine, create_session_maker, run_migrations
from app.models import MediaAsset, PostStatus, PublishAttempt, ScheduledPost, SocialAccount
from app.publishers.base import ContainerResult, ContainerStatus, PublishResult, Publisher, TerminalPublishError, TransientPublishError
from app.publishers.graph_api import GraphApiPublisher
from app.security import TokenCipher
from app.worker import run_once, try_claim_post
```

Include these assertions in `tests/test_worker.py`:
1. `test_atomic_claim_prevents_double_claim`: two concurrent `asyncio.gather(try_claim_post(...), try_claim_post(...))` calls on the same due `SCHEDULED` post return exactly `[True, False]` (one `True`, one `False`).
2. `test_worker_publishes_mock_post_and_records_attempts`: due `SCHEDULED` post ends in `PUBLISHED` with `ig_container_id` starting with `mock_container_`, `ig_media_id` starting with `mock_media_`, and at least 1 `PublishAttempt` row with `status == "PUBLISHED"`.
3. `test_worker_idempotency_reuses_existing_container_id`: post already having `ig_container_id="existing_c"` skips `create_container` (`create_calls == 0`) and proceeds straight to status check + publish.
4. `test_transient_errors_backoff_and_become_terminal_after_3_attempts`: fake publisher always raises `TransientPublishError`:
   - After attempt 1: `status == FAILED_RETRYABLE`, `retry_count == 1`, `next_retry_at > now`.
   - After attempt 2: `status == FAILED_RETRYABLE`, `retry_count == 2`, backoff > attempt 1 backoff.
   - After attempt 3: `status == FAILED_TERMINAL`, `retry_count == 3`.
5. `test_terminal_error_immediately_marks_failed_terminal`: fake publisher raises `TerminalPublishError` -> `status == FAILED_TERMINAL`, `retry_count == 1`.
6. `test_cancelled_post_is_never_claimed_or_published`: `CANCELLED` due post returns `0` from `run_once` and remains `CANCELLED`.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_worker.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.worker'`

- [ ] **Step 3: Implement `app/worker.py`**

- Exponential backoff: `settings.worker_base_backoff_seconds * (2 ** (retry_count - 1))`.
- Persist `ig_container_id` immediately after `create_container`, transition `PROCESSING_CONTAINER` -> `CONTAINER_READY` when `status_code == "FINISHED"`, then `PUBLISHING`, then persist `ig_media_id` and mark `PUBLISHED`.
- If `status_code == "IN_PROGRESS"`, poll up to 5 times with `container_poll_delay`; if still `IN_PROGRESS`, raise `TransientPublishError`.
- Record a `PublishAttempt` row on every outcome (`PUBLISHED`, `FAILED_RETRYABLE`, `FAILED_TERMINAL`) with JSON-serialized `response_payload`.
- In `python -m app.worker`, load `get_settings()`, run `ensure_data_dirs` + `run_migrations`, and run `run_worker_loop` until interrupted.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_worker.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add app/worker.py tests/test_worker.py
git commit -m "Add polling scheduler worker with atomic SQLite claiming, retries, and idempotency"
```

---

### Task 5: Pydantic Schemas, Timezone Conversion & FastAPI REST API

**Files:**
- Create: `app/schemas.py`
- Create: `app/main.py`
- Test: `tests/test_timezone.py`
- Test: `tests/test_api.py`

**Interfaces:**
- Consumes: `Settings`, `ensure_data_dirs` (`app/config.py`), `create_db_engine`, `create_session_maker`, `run_migrations`, `check_db_health` (`app/db.py`), `TokenCipher` (`app/security.py`), `LocalStorage`, `StorageProvider` (`app/storage.py`), `GraphApiPublisher` (`app/publishers/graph_api.py`), `run_worker_loop` (`app/worker.py`).
- Produces:
  - `local_to_utc(dt: datetime, user_timezone: str) -> datetime` in `app/schemas.py`.
  - Pydantic schemas in `app/schemas.py`: `HealthResponse`, `AccountCreate`, `AccountResponse`, `MediaAssetResponse`, `PostCreate`, `PostUpdate`, `PublishAttemptResponse`, `PostResponse`, `PostDetailResponse`.
  - `create_app(settings: Settings | None = None) -> FastAPI` and module-level `app = create_app()` in `app/main.py`.
  - All REST endpoints from Section 5 of the spec:
    - `GET /api/health`
    - `GET /api/accounts`, `POST /api/accounts`, `DELETE /api/accounts/{id}`
    - `POST /api/media`, `GET /api/media/{id}/file`
    - `GET /api/posts?status=`, `GET /api/posts/{id}`, `POST /api/posts`, `PATCH /api/posts/{id}`, `POST /api/posts/{id}/cancel`

- [ ] **Step 1: Write the failing tests**

In `tests/test_timezone.py`:
- `test_local_to_utc_asia_kolkata`: `datetime(2026, 12, 23, 18, 30)` in `"Asia/Kolkata"` -> `datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc)`.
- `test_local_to_utc_aware_datetime_converts_cleanly`: aware `-05:00` datetime converts to exact UTC.
- `test_local_to_utc_invalid_timezone_raises`: `"Mars/Olympus"` raises `ValueError`.

In `tests/test_api.py` (using `httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")` with temp `data_dir`, `media_dir`, `database_url`, `enable_embedded_worker=False`, `fernet_key=Fernet.generate_key().decode()`):
- `test_health_endpoint`: returns `200`, `status == "ok"`, `db_ok is True`, `mock_publish is True`.
- `test_account_crud_never_leaks_token`: `POST /api/accounts` with `access_token="secret-tok"` -> response JSON contains neither `"access_token"` nor `"encrypted_access_token"` nor `"secret-tok"`; `GET /api/accounts` lists it without tokens; `DELETE /api/accounts/{id}` returns `204`.
- `test_delete_account_with_posts_returns_409`: after scheduling a post on the account, `DELETE /api/accounts/{id}` returns `409`.
- `test_media_upload_validates_jpeg_and_serves_file`: upload valid 100x80 JPEG generated in-memory via Pillow -> `201`, returns `width == 100`, `height == 80`, `preview_url`; `GET /api/media/{id}/file` returns `200` `image/jpeg`.
- `test_media_upload_rejects_non_jpeg_and_corrupt_bytes`: PNG mime -> `400`; corrupt bytes with `image/jpeg` -> `400` and `media_dir` remains empty; oversize payload -> `413`.
- `test_post_schedule_list_patch_cancel_lifecycle`:
  - `POST /api/posts` with `Asia/Kolkata` time stores UTC `scheduled_at` and returns `SCHEDULED`.
  - Caption > 2,200 chars -> `422`.
  - Invalid timezone -> `422`.
  - `GET /api/posts?status=SCHEDULED` filters properly ordered by `scheduled_at`.
  - `PATCH /api/posts/{id}` updates caption and rescheduled time while `SCHEDULED`.
  - `POST /api/posts/{id}/cancel` sets status to `CANCELLED`; second cancel returns `409`; patching a `CANCELLED` post returns `409`.
  - `GET /api/posts/{id}` returns `publish_attempts` list.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_timezone.py tests/test_api.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.schemas'`

- [ ] **Step 3: Implement `app/schemas.py` and `app/main.py`**

- `PostCreate.caption`: `Field(..., max_length=2200)`.
- Validate `user_timezone` via `ZoneInfo` in Pydantic validator so invalid timezones return `422`.
- `POST /api/media`: check content type is `image/jpeg`, read up to `max_upload_bytes + 1` (return `413` if exceeded), open with `PIL.Image.open(BytesIO(data))`, verify `img.format == "JPEG"` (return `400` on failure before writing to disk), save via `StorageProvider`, persist `MediaAsset` with `public_url = optional_override or f"{settings.public_base_url.rstrip('/')}/api/media/{asset_id}/file"`.
- Handle `IntegrityError` on `DELETE /api/accounts/{id}` by returning HTTP `409`.
- Return HTTP `409` on `PATCH /api/posts/{id}` when status not in `{DRAFT, SCHEDULED}` and on `POST /api/posts/{id}/cancel` when status != `SCHEDULED`.
- Wire lifespan to validate `FERNET_KEY` via `TokenCipher(settings.fernet_key)` (fail fast with actionable error if missing/invalid), run `ensure_data_dirs`, `run_migrations`, create engine/session_maker, and optionally launch `run_worker_loop` as an `asyncio.Task` when `settings.enable_embedded_worker` is `True` (cancelling cleanly on shutdown).
- Add `if __name__ == "__main__":` running `uvicorn.run("app.main:app", host="0.0.0.0", port=8000)` for direct Python execution (`python -m app.main`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_timezone.py tests/test_api.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/schemas.py app/main.py tests/test_timezone.py tests/test_api.py
git commit -m "Add Pydantic schemas, timezone conversion, and FastAPI REST API"
```

---

### Task 6: Minimal HTML/JS Test UI (`app/static/index.html`)

**Files:**
- Create: `app/static/index.html`
- Modify: `app/main.py` (serve `app/static/index.html` at `GET /` via `FileResponse`)
- Test: `tests/test_ui.py`

**Interfaces:**
- Consumes: REST API endpoints from Task 5 (`/api/accounts`, `/api/media`, `/api/posts`, `/api/posts/{id}/cancel`).
- Produces: `GET /` returning `app/static/index.html`.

- [ ] **Step 1: Write the failing test**

```python
import pytest
from httpx import ASGITransport, AsyncClient
from app.config import Settings
from app.main import create_app

@pytest.mark.asyncio
async def test_root_serves_minimal_html_ui(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        media_dir=tmp_path / "data" / "media",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'ui.db').as_posix()}",
        enable_embedded_worker=False,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    body = res.text
    assert "/api/accounts" in body
    assert "/api/media" in body
    assert "/api/posts" in body
    assert "Intl.DateTimeFormat().resolvedOptions().timeZone" in body
    assert "Cancel" in body
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_ui.py -v`
Expected: FAIL with `404` on `GET /`

- [ ] **Step 3: Create `app/static/index.html` and mount `GET /` in `app/main.py`**

- Bare-bones plain HTML + vanilla JS (`fetch()`), zero build step or external CDN dependencies.
- Sections:
  1. Add Account form (`handle`, optional `ig_user_id`).
  2. Schedule Post form (account `<select>`, JPEG `<input type="file" accept="image/jpeg">`, caption `<textarea maxlength="2200">`, `<input type="datetime-local">`, auto-detected timezone display via `Intl.DateTimeFormat().resolvedOptions().timeZone`).
  3. Posts table showing status, scheduled time, `ig_media_id`, last error, and a **Cancel** button shown only when `status === "SCHEDULED"`.
  4. Manual **Refresh** button plus `setInterval(refreshAll, 5000)`.
- Serve `app/static/index.html` at `GET /` in `app/main.py`.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_ui.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/static/index.html app/main.py tests/test_ui.py
git commit -m "Add minimal plain HTML/JS test UI served at root"
```

---

### Task 7: Docker Packaging, `ROADMAP.md` & `README.md`

**Files:**
- Create: `Dockerfile`
- Create: `docker-compose.yml`
- Create: `ROADMAP.md`
- Modify: `README.md`

**Interfaces:**
- Consumes: `app/main.py` (`uvicorn app.main:app --host 0.0.0.0 --port 8000`), `GET /api/health`, `requirements.txt`.
- Produces: runnable container definition, `ROADMAP.md` covering Phases 2–5, and concise `README.md`.

- [ ] **Step 1: Create `Dockerfile`, `docker-compose.yml`, `ROADMAP.md`, and update `README.md`**

- `Dockerfile`: `FROM python:3.12-slim`, `WORKDIR /app`, copy & install `requirements.txt`, copy `alembic.ini`, `migrations/`, `app/`, create `/app/data/media`, `EXPOSE 8000`, `CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]`.
- `docker-compose.yml`: single service `postcue`, `build: .`, `ports: ["8000:8000"]`, `env_file: [{path: .env, required: false}]`, default env `MOCK_PUBLISH=true`, `ENABLE_EMBEDDED_WORKER=true`, `volumes: ["./data:/app/data"]`, `restart: unless-stopped`, `healthcheck` using Python `urllib.request` hitting `http://localhost:8000/api/health`.
- `ROADMAP.md`: document all deferred items from Section 8 (Phases 2–5).
- `README.md`: project overview + concise run instructions for (1) `uv` self-contained environment, (2) standard Python venv (`uvicorn app.main:app --reload`) and direct `python -m app.main`, (3) plain `docker run`, (4) `docker compose up --build`, plus `FERNET_KEY` generation (`python -m app.security generate-key`), `/docs` and `/` URLs, and standalone worker command (`python -m app.worker`).

- [ ] **Step 2: Run full test suite and packaging checks**

Run: `pytest -v`
Expected: All tests pass.

Run: `if (Get-Command docker -ErrorAction SilentlyContinue) { docker compose config -q } else { Write-Output "Docker not installed in this environment" }`
Expected: `docker compose config -q` exits `0` (or clear note if Docker is absent).

- [ ] **Step 3: Commit**

```bash
git add Dockerfile docker-compose.yml ROADMAP.md README.md
git commit -m "Add Docker packaging, ROADMAP.md, and run instructions in README"
```

---

## Verification Checklist (Post-Implementation)

- [ ] `pytest -v` passes with zero errors.
- [ ] `./data/` and `./data/media/` are created automatically and Alembic migrations run on startup.
- [ ] `GET /docs` exposes the OpenAPI schema for all `/api/*` endpoints.
- [ ] `GET /` serves the minimal HTML/JS test UI.
- [ ] With `MOCK_PUBLISH=true`, scheduling a post transitions `SCHEDULED` -> `PROCESSING_CONTAINER` -> `CONTAINER_READY` -> `PUBLISHING` -> `PUBLISHED`, and cancelling a `SCHEDULED` post prevents publishing.
- [ ] `ROADMAP.md` exists and is referenced by `# TODO:` comments in `app/publishers/base.py` and `app/storage.py`.
