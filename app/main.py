from __future__ import annotations

import asyncio
import csv
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import urlencode
from typing import AsyncGenerator

import uvicorn
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import (
    Settings,
    ensure_data_dirs,
    get_log_file,
    get_settings,
    get_workspace_database_url,
    get_workspace_media_dir,
    get_workspace_mode_file,
)
from app.db import check_db_health, create_db_engine, create_session_maker, run_migrations
from app.logging_config import configure_file_logging
from app.models import (
    AccountType,
    AppSetting,
    CaptionTemplate,
    MediaAsset,
    PostStatus,
    ScheduledPost,
    SocialAccount,
    new_uuid,
    utcnow,
)
from app.publishers.base import TerminalPublishError
from app.publishers.browser import (
    BrowserPublisher,
    BrowserPublisherUnavailableError,
    validate_storage_state_json,
)
from app.oauth import (
    InstagramOAuthClient,
    OAuthError,
    compute_token_expiry,
    decode_oauth_state,
    encode_oauth_state,
)
from app.publishers.graph_api import GraphApiPublisher
from app.schemas import (
    AccountCreate,
    AccountResponse,
    AccountUpdate,
    AppSettingsResponse,
    AppSettingsUpdate,
    BrowserLoginRequest,
    BrowserSessionImportRequest,
    CaptionTemplateCreate,
    CaptionTemplateResponse,
    HealthResponse,
    MediaAssetResponse,
    PostCreate,
    PostDetailResponse,
    PostResponse,
    PostUpdate,
    local_to_utc,
)
from app.security import TokenCipher, ensure_env_fernet_key, hash_local_password, verify_local_password
from app.storage import LocalStorage, StorageProvider
from app.worker import process_claimed_post, run_worker_loop, try_claim_post

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("postcue.audit")
_QUIET_POLL_PATHS = {
    "/",
    "/api/health",
    "/api/stats",
    "/api/settings",
    "/api/accounts",
    "/api/posts",
    "/api/media",
    "/api/templates",
}


def _client_ip(request: Request | None) -> str:
    if request is None or request.client is None:
        return "-"
    return request.client.host or "-"


def _preview(text: str | None, limit: int = 80) -> str:
    if not text:
        return ""
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else f"{cleaned[:limit]}…"


async def get_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    session_maker = request.app.state.session_maker
    async with session_maker() as session:
        yield session


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


def get_storage_dep(request: Request) -> StorageProvider:
    return request.app.state.storage


def get_cipher_dep(request: Request) -> TokenCipher:
    return request.app.state.cipher


def get_oauth_client_dep(request: Request) -> InstagramOAuthClient:
    return request.app.state.oauth_client


def get_browser_publisher_dep(request: Request) -> BrowserPublisher:
    return request.app.state.browser_publisher


async def _apply_persisted_settings(
    session_maker,
    cfg: Settings,
    cipher: TokenCipher,
) -> None:
    """Apply any UI-saved overrides from `app_settings` onto `cfg`."""
    async with session_maker() as session:
        rows = (await session.execute(select(AppSetting))).scalars().all()
    for row in rows:
        if row.value is None:
            continue
        raw = cipher.decrypt(row.value) if row.is_secret else row.value
        if raw is None:
            continue
        if row.key == "mock_publish":
            cfg.mock_publish = raw.lower() in {"1", "true", "yes"}
        elif row.key == "meta_app_id":
            cfg.meta_app_id = raw
        elif row.key == "meta_app_secret":
            cfg.meta_app_secret = raw
        elif row.key == "public_base_url":
            cfg.public_base_url = raw
        elif row.key == "meta_oauth_redirect_uri":
            cfg.meta_oauth_redirect_uri = raw


def _serialize_app_settings(cfg: Settings) -> AppSettingsResponse:
    return AppSettingsResponse(
        mock_publish=cfg.mock_publish,
        meta_app_id=cfg.meta_app_id,
        has_meta_app_secret=bool(cfg.meta_app_secret),
        public_base_url=cfg.public_base_url,
        meta_oauth_redirect_uri=cfg.meta_oauth_redirect_uri,
    )


def _serialize_account(account: SocialAccount) -> AccountResponse:
    return AccountResponse(
        id=account.id,
        handle=account.handle,
        account_type=account.account_type,
        ig_user_id=account.ig_user_id,
        token_expires_at=account.token_expires_at,
        token_validity_days=account.token_validity_days,
        auto_renew_token=account.auto_renew_token,
        has_local_password=bool(account.local_password_hash),
        created_at=account.created_at,
    )


def _require_local_password(
    account: SocialAccount,
    provided_password: str | None,
    *,
    client_ip: str = "-",
) -> None:
    if not account.local_password_hash:
        return
    if not provided_password:
        audit_logger.warning(
            "AUTH_DENIED account=%s account_id=%s reason=missing_password ip=%s",
            account.handle,
            account.id,
            client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Local password required for account {account.handle}.",
        )
    if not verify_local_password(provided_password, account.local_password_hash):
        audit_logger.warning(
            "AUTH_DENIED account=%s account_id=%s reason=invalid_password ip=%s",
            account.handle,
            account.id,
            client_ip,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Incorrect local password for account {account.handle}.",
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Fail fast if FERNET_KEY is missing or invalid (prints keygen & setup instructions)
        cipher = TokenCipher(app_settings.fernet_key)
        ensure_data_dirs(app_settings)
        log_path = configure_file_logging(get_log_file(app_settings))
        logger.info("PostCue API starting (log_file=%s)", log_path)

        # Resolve initial workspace mode (persisted mode file takes precedence over env default).
        mode_file = get_workspace_mode_file(app_settings)
        if mode_file.exists():
            try:
                saved_mode = json.loads(mode_file.read_text(encoding="utf-8"))
                if isinstance(saved_mode.get("mock_publish"), bool):
                    app_settings.mock_publish = saved_mode["mock_publish"]
            except (OSError, json.JSONDecodeError):
                logger.warning("Could not read workspace mode file %s; using default", mode_file)

        live_db_url = get_workspace_database_url(app_settings, is_mock=False)
        mock_db_url = get_workspace_database_url(app_settings, is_mock=True)
        run_migrations(live_db_url)
        run_migrations(mock_db_url)

        live_engine = create_db_engine(live_db_url)
        mock_engine = create_db_engine(mock_db_url)
        live_session_maker = create_session_maker(live_engine)
        mock_session_maker = create_session_maker(mock_engine)
        live_storage = LocalStorage(get_workspace_media_dir(app_settings, is_mock=False))
        mock_storage = LocalStorage(get_workspace_media_dir(app_settings, is_mock=True))

        # Apply persisted non-mode settings from the live DB (keeps Meta App credentials shared).
        saved_mock = app_settings.mock_publish
        await _apply_persisted_settings(live_session_maker, app_settings, cipher)
        if mode_file.exists():
            app_settings.mock_publish = saved_mock

        app.state.workspaces = {
            "live": {"engine": live_engine, "session_maker": live_session_maker, "storage": live_storage},
            "mock": {"engine": mock_engine, "session_maker": mock_session_maker, "storage": mock_storage},
        }
        active_key = "mock" if app_settings.mock_publish else "live"
        active_ws = app.state.workspaces[active_key]

        publisher = GraphApiPublisher(
            mock_publish=app_settings.mock_publish,
            api_version=app_settings.ig_graph_api_version,
            base_url=app_settings.ig_graph_api_base_url,
        )
        oauth_client = InstagramOAuthClient(app_settings)
        browser_publisher = BrowserPublisher(mock_publish=app_settings.mock_publish)

        app.state.settings = app_settings
        app.state.cipher = cipher
        app.state.engine = active_ws["engine"]
        app.state.session_maker = active_ws["session_maker"]
        app.state.storage = active_ws["storage"]
        app.state.publisher = publisher
        app.state.oauth_client = oauth_client
        app.state.browser_publisher = browser_publisher
        logger.info("Active workspace=%s db=%s", active_key, mock_db_url if app_settings.mock_publish else live_db_url)

        stop_event = asyncio.Event()
        worker_task: asyncio.Task | None = None
        if app_settings.enable_embedded_worker:
            worker_task = asyncio.create_task(
                run_worker_loop(
                    active_ws["session_maker"],
                    publisher=publisher,
                    cipher=cipher,
                    settings=app_settings,
                    stop_event=stop_event,
                    app_state=app.state,
                )
            )
        try:
            yield
        finally:
            if worker_task is not None:
                stop_event.set()
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass
            await live_engine.dispose()
            await mock_engine.dispose()

    app = FastAPI(
        title="PostCue",
        description="Self-hosted, zero-DB-ops Instagram post scheduler",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def audit_http_requests(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        path = request.url.path
        is_quiet_poll = request.method == "GET" and path in _QUIET_POLL_PATHS and response.status_code < 400
        if not is_quiet_poll and path.startswith("/api/"):
            log_fn = logger.warning if response.status_code >= 400 else logger.info
            log_fn(
                "HTTP %s %s -> %d (%.1fms) ip=%s",
                request.method,
                path,
                response.status_code,
                elapsed_ms,
                _client_ip(request),
            )
        return response

    @app.get("/", include_in_schema=False)
    async def serve_ui():
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="UI not found")
        return FileResponse(
            index_path,
            media_type="text/html",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.get("/api/health", response_model=HealthResponse, tags=["health"])
    async def health(
        session: AsyncSession = Depends(get_session),
        cfg: Settings = Depends(get_settings_dep),
    ) -> HealthResponse:
        db_ok = await check_db_health(session)
        return HealthResponse(status="ok" if db_ok else "error", db_ok=db_ok, mock_publish=cfg.mock_publish)

    @app.get("/api/stats", tags=["health"])
    async def get_stats(session: AsyncSession = Depends(get_session)) -> dict:
        now = utcnow()
        week_ago = now - timedelta(days=7)
        posts = (await session.execute(select(ScheduledPost))).scalars().all()
        accounts_count = len((await session.execute(select(SocialAccount.id))).scalars().all())
        media_count = len((await session.execute(select(MediaAsset.id))).scalars().all())
        templates_count = len((await session.execute(select(CaptionTemplate.id))).scalars().all())

        by_status: dict[str, int] = {}
        published_last_7d = 0
        for p in posts:
            by_status[p.status] = by_status.get(p.status, 0) + 1
            if p.status == PostStatus.PUBLISHED.value and p.updated_at:
                upd = p.updated_at if p.updated_at.tzinfo else p.updated_at.replace(tzinfo=now.tzinfo)
                if upd >= week_ago:
                    published_last_7d += 1

        published = by_status.get(PostStatus.PUBLISHED.value, 0)
        failed = by_status.get(PostStatus.FAILED_RETRYABLE.value, 0) + by_status.get(
            PostStatus.FAILED_TERMINAL.value, 0
        )
        total_terminal = published + failed
        success_rate = round((published / total_terminal) * 100, 1) if total_terminal else 100.0
        return {
            "accounts": accounts_count,
            "media_assets": media_count,
            "templates": templates_count,
            "total_posts": len(posts),
            "scheduled": by_status.get(PostStatus.SCHEDULED.value, 0),
            "drafts": by_status.get(PostStatus.DRAFT.value, 0),
            "published": published,
            "failed": failed,
            "cancelled": by_status.get(PostStatus.CANCELLED.value, 0),
            "published_last_7d": published_last_7d,
            "success_rate_pct": success_rate,
        }

    @app.get("/api/backup.json", tags=["settings"])
    async def export_backup(session: AsyncSession = Depends(get_session)) -> Response:
        accounts = (await session.execute(select(SocialAccount))).scalars().all()
        templates = (await session.execute(select(CaptionTemplate))).scalars().all()
        posts = (await session.execute(select(ScheduledPost))).scalars().all()
        payload = {
            "exported_at": utcnow().isoformat(),
            "accounts": [
                {
                    "id": a.id,
                    "handle": a.handle,
                    "account_type": a.account_type,
                    "ig_user_id": a.ig_user_id,
                    "token_validity_days": a.token_validity_days,
                    "auto_renew_token": a.auto_renew_token,
                    "has_local_password": bool(a.local_password_hash),
                }
                for a in accounts
            ],
            "templates": [
                {"id": t.id, "name": t.name, "content": t.content}
                for t in templates
            ],
            "posts": [
                {
                    "id": p.id,
                    "account_id": p.account_id,
                    "media_asset_id": p.media_asset_id,
                    "caption": p.caption,
                    "scheduled_at": p.scheduled_at.isoformat() if p.scheduled_at else None,
                    "user_timezone": p.user_timezone,
                    "status": p.status,
                    "ig_media_id": p.ig_media_id,
                    "retry_count": p.retry_count,
                }
                for p in posts
            ],
        }
        return Response(
            content=json.dumps(payload, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="postcue-backup.json"'},
        )

    @app.get("/api/settings", response_model=AppSettingsResponse, tags=["settings"])
    async def get_app_settings(
        cfg: Settings = Depends(get_settings_dep),
    ) -> AppSettingsResponse:
        return _serialize_app_settings(cfg)

    @app.patch("/api/settings", response_model=AppSettingsResponse, tags=["settings"])
    async def update_app_settings(
        payload: AppSettingsUpdate,
        request: Request,
        session: AsyncSession = Depends(get_session),
        cfg: Settings = Depends(get_settings_dep),
        cipher: TokenCipher = Depends(get_cipher_dep),
    ) -> AppSettingsResponse:
        updates: dict[str, tuple[str, bool]] = {}
        if payload.mock_publish is not None:
            cfg.mock_publish = payload.mock_publish
            updates["mock_publish"] = ("true" if payload.mock_publish else "false", False)
        if payload.meta_app_id is not None:
            cfg.meta_app_id = payload.meta_app_id.strip()
            updates["meta_app_id"] = (cfg.meta_app_id, False)
        if payload.meta_app_secret is not None and payload.meta_app_secret.strip():
            secret = payload.meta_app_secret.strip()
            cfg.meta_app_secret = secret
            encrypted = cipher.encrypt(secret) or ""
            updates["meta_app_secret"] = (encrypted, True)
        if payload.public_base_url is not None:
            cfg.public_base_url = payload.public_base_url.strip() or "http://localhost:8000"
            updates["public_base_url"] = (cfg.public_base_url, False)
        if payload.meta_oauth_redirect_uri is not None:
            cfg.meta_oauth_redirect_uri = payload.meta_oauth_redirect_uri.strip()
            updates["meta_oauth_redirect_uri"] = (cfg.meta_oauth_redirect_uri, False)

        live_session_maker = request.app.state.workspaces["live"]["session_maker"]
        async with live_session_maker() as settings_session:
            for key, (stored_value, is_secret) in updates.items():
                existing = await settings_session.get(AppSetting, key)
                if existing is not None:
                    existing.value = stored_value
                    existing.is_secret = is_secret
                    existing.updated_at = utcnow()
                else:
                    settings_session.add(AppSetting(key=key, value=stored_value, is_secret=is_secret))
            await settings_session.commit()

        # Hot-reload publisher, OAuth client, and active workspace DB without requiring restart
        request.app.state.publisher.mock_publish = cfg.mock_publish
        request.app.state.publisher.publisher_type = (
            "graph_api_mock" if cfg.mock_publish else "graph_api"
        )
        request.app.state.oauth_client = InstagramOAuthClient(cfg)
        request.app.state.browser_publisher.mock_publish = cfg.mock_publish
        if payload.mock_publish is not None:
            ws_key = "mock" if cfg.mock_publish else "live"
            active_ws = request.app.state.workspaces[ws_key]
            request.app.state.engine = active_ws["engine"]
            request.app.state.session_maker = active_ws["session_maker"]
            request.app.state.storage = active_ws["storage"]
            get_workspace_mode_file(cfg).write_text(
                json.dumps({"mock_publish": cfg.mock_publish}),
                encoding="utf-8",
            )
            audit_logger.info("WORKSPACE_SWITCHED workspace=%s ip=%s", ws_key, _client_ip(request))
        safe_changes = {k: ("UPDATED" if is_secret else v) for k, (v, is_secret) in updates.items()}
        audit_logger.info("SETTINGS_UPDATED changes=%s ip=%s", safe_changes, _client_ip(request))
        return _serialize_app_settings(cfg)

    @app.get("/api/accounts", response_model=list[AccountResponse], tags=["accounts"])
    async def list_accounts(session: AsyncSession = Depends(get_session)) -> list[AccountResponse]:
        result = await session.execute(select(SocialAccount).order_by(SocialAccount.created_at.desc()))
        return [_serialize_account(a) for a in result.scalars().all()]

    @app.post(
        "/api/accounts",
        response_model=AccountResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["accounts"],
    )
    async def create_account(
        payload: AccountCreate,
        session: AsyncSession = Depends(get_session),
        cipher: TokenCipher = Depends(get_cipher_dep),
    ) -> AccountResponse:
        encrypted = cipher.encrypt(payload.access_token) if payload.access_token else None
        password_hash = hash_local_password(payload.local_password) if payload.local_password else None
        account = SocialAccount(
            handle=payload.handle.strip(),
            account_type=payload.account_type.value,
            ig_user_id=payload.ig_user_id.strip() if payload.ig_user_id else None,
            encrypted_access_token=encrypted,
            local_password_hash=password_hash,
            token_expires_at=payload.token_expires_at,
            token_validity_days=payload.token_validity_days,
            auto_renew_token=payload.auto_renew_token,
        )
        session.add(account)
        await session.commit()
        await session.refresh(account)
        audit_logger.info(
            "ACCOUNT_CREATED handle=%s account_id=%s type=%s has_password=%s",
            account.handle,
            account.id,
            account.account_type,
            bool(account.local_password_hash),
        )
        return _serialize_account(account)

    @app.post(
        "/api/accounts/browser/login",
        response_model=AccountResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["accounts"],
    )
    async def browser_login_account(
        payload: BrowserLoginRequest,
        session: AsyncSession = Depends(get_session),
        cipher: TokenCipher = Depends(get_cipher_dep),
        browser_publisher: BrowserPublisher = Depends(get_browser_publisher_dep),
    ) -> AccountResponse:
        try:
            login_result = await browser_publisher.capture_login_session(
                handle_hint=payload.handle_hint,
                timeout_seconds=payload.timeout_seconds,
            )
        except BrowserPublisherUnavailableError as exc:
            logger.warning("Browser login unavailable: %s", exc)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
        except TerminalPublishError as exc:
            logger.warning("Browser login failed: %s", exc)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        except Exception:
            logger.exception("Unexpected error during browser login")
            raise

        handle = f"@{login_result.username.lstrip('@')}"
        encrypted_state = cipher.encrypt(login_result.storage_state_json)
        password_hash = hash_local_password(payload.local_password) if payload.local_password else None
        existing = (
            await session.execute(
                select(SocialAccount).where(
                    SocialAccount.account_type == AccountType.PERSONAL_BROWSER.value,
                    SocialAccount.ig_user_id == login_result.ig_user_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.handle = handle
            existing.encrypted_access_token = encrypted_state
            existing.auto_renew_token = False
            if password_hash is not None:
                existing.local_password_hash = password_hash
            account = existing
        else:
            account = SocialAccount(
                handle=handle,
                account_type=AccountType.PERSONAL_BROWSER.value,
                ig_user_id=login_result.ig_user_id,
                encrypted_access_token=encrypted_state,
                local_password_hash=password_hash,
                auto_renew_token=False,
            )
            session.add(account)
        await session.commit()
        await session.refresh(account)
        audit_logger.info(
            "ACCOUNT_BROWSER_LOGIN handle=%s account_id=%s ig_user_id=%s has_password=%s",
            account.handle,
            account.id,
            account.ig_user_id,
            bool(account.local_password_hash),
        )
        return _serialize_account(account)

    @app.post(
        "/api/accounts/browser/session",
        response_model=AccountResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["accounts"],
    )
    async def import_browser_session(
        payload: BrowserSessionImportRequest,
        session: AsyncSession = Depends(get_session),
        cipher: TokenCipher = Depends(get_cipher_dep),
    ) -> AccountResponse:
        try:
            _, ds_user_id = validate_storage_state_json(payload.storage_state_json)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

        handle = f"@{payload.handle.strip().lstrip('@')}"
        encrypted_state = cipher.encrypt(payload.storage_state_json)
        password_hash = hash_local_password(payload.local_password) if payload.local_password else None
        ig_user_id = ds_user_id or None

        account = SocialAccount(
            handle=handle,
            account_type=AccountType.PERSONAL_BROWSER.value,
            ig_user_id=ig_user_id,
            encrypted_access_token=encrypted_state,
            local_password_hash=password_hash,
            auto_renew_token=False,
        )
        session.add(account)
        await session.commit()
        await session.refresh(account)
        audit_logger.info(
            "ACCOUNT_SESSION_IMPORTED handle=%s account_id=%s ig_user_id=%s has_password=%s",
            account.handle,
            account.id,
            account.ig_user_id,
            bool(account.local_password_hash),
        )
        return _serialize_account(account)

    @app.get("/api/accounts/oauth/start", tags=["accounts"])
    async def oauth_start(
        token_validity_days: int = Query(default=60, ge=1, le=60),
        auto_renew_token: bool = Query(default=True),
        cipher: TokenCipher = Depends(get_cipher_dep),
        oauth_client: InstagramOAuthClient = Depends(get_oauth_client_dep),
    ) -> RedirectResponse:
        state = encode_oauth_state(
            cipher,
            token_validity_days=token_validity_days,
            auto_renew_token=auto_renew_token,
        )
        try:
            url = oauth_client.build_authorize_url(state=state)
        except OAuthError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)

    @app.get("/api/accounts/oauth/callback", tags=["accounts"])
    async def oauth_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
        error_description: str | None = Query(default=None),
        session: AsyncSession = Depends(get_session),
        cipher: TokenCipher = Depends(get_cipher_dep),
        oauth_client: InstagramOAuthClient = Depends(get_oauth_client_dep),
    ) -> RedirectResponse:
        if error:
            qs = urlencode({"oauth": "error", "message": error_description or error})
            return RedirectResponse(url=f"/?{qs}", status_code=status.HTTP_302_FOUND)
        if not code or not state:
            qs = urlencode({"oauth": "error", "message": "Missing code or state parameter."})
            return RedirectResponse(url=f"/?{qs}", status_code=status.HTTP_302_FOUND)

        try:
            state_data = decode_oauth_state(cipher, state)
            validity_days = int(state_data["token_validity_days"])
            auto_renew = bool(state_data["auto_renew_token"])

            short_tok = await oauth_client.exchange_code_for_short_lived_token(code)
            long_tok = await oauth_client.exchange_for_long_lived_token(short_tok.access_token)
            profile = await oauth_client.fetch_profile(long_tok.access_token)
        except OAuthError as exc:
            qs = urlencode({"oauth": "error", "message": str(exc)})
            return RedirectResponse(url=f"/?{qs}", status_code=status.HTTP_302_FOUND)

        expires_at = compute_token_expiry(
            utcnow(),
            requested_days=validity_days,
            provider_expires_in_seconds=long_tok.expires_in_seconds,
        )
        encrypted_token = cipher.encrypt(long_tok.access_token)
        handle = f"@{profile.username.lstrip('@')}"

        existing = (
            await session.execute(
                select(SocialAccount).where(SocialAccount.ig_user_id == profile.ig_user_id)
            )
        ).scalar_one_or_none()

        if existing is not None:
            existing.handle = handle
            existing.encrypted_access_token = encrypted_token
            existing.token_expires_at = expires_at
            existing.token_validity_days = validity_days
            existing.auto_renew_token = auto_renew
        else:
            session.add(
                SocialAccount(
                    handle=handle,
                    ig_user_id=profile.ig_user_id,
                    encrypted_access_token=encrypted_token,
                    token_expires_at=expires_at,
                    token_validity_days=validity_days,
                    auto_renew_token=auto_renew,
                )
            )
        await session.commit()
        audit_logger.info(
            "ACCOUNT_OAUTH_CONNECTED handle=%s ig_user_id=%s auto_renew=%s validity_days=%d",
            handle,
            profile.ig_user_id,
            auto_renew,
            validity_days,
        )
        qs = urlencode({"oauth": "success", "handle": handle})
        return RedirectResponse(url=f"/?{qs}", status_code=status.HTTP_302_FOUND)

    @app.post("/api/accounts/{account_id}/unlock", tags=["accounts"])
    async def unlock_account(
        account_id: str,
        request: Request,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> dict:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password, client_ip=_client_ip(request))
        audit_logger.info(
            "ACCOUNT_UNLOCKED handle=%s account_id=%s ip=%s",
            account.handle,
            account.id,
            _client_ip(request),
        )
        return {"ok": True, "account_id": account.id}

    @app.patch("/api/accounts/{account_id}", response_model=AccountResponse, tags=["accounts"])
    async def update_account(
        account_id: str,
        payload: AccountUpdate,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> AccountResponse:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password)
        if payload.token_validity_days is not None:
            account.token_validity_days = payload.token_validity_days
        if payload.auto_renew_token is not None:
            account.auto_renew_token = payload.auto_renew_token
        if payload.local_password is not None:
            account.local_password_hash = hash_local_password(payload.local_password)
        await session.commit()
        await session.refresh(account)
        audit_logger.info(
            "ACCOUNT_UPDATED handle=%s account_id=%s auto_renew=%s validity_days=%s password_changed=%s",
            account.handle,
            account.id,
            account.auto_renew_token,
            account.token_validity_days,
            payload.local_password is not None,
        )
        return _serialize_account(account)

    @app.delete("/api/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["accounts"])
    async def delete_account(
        account_id: str,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> Response:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password)
        try:
            await session.delete(account)
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete account with existing scheduled or historical posts.",
            )
        audit_logger.info("ACCOUNT_DELETED handle=%s account_id=%s", account.handle, account.id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post(
        "/api/media",
        response_model=MediaAssetResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["media"],
    )
    async def upload_media(
        file: UploadFile = File(...),
        public_url: str | None = Form(default=None),
        session: AsyncSession = Depends(get_session),
        storage: StorageProvider = Depends(get_storage_dep),
        cfg: Settings = Depends(get_settings_dep),
    ) -> MediaAssetResponse:
        content_type = (file.content_type or "").lower()
        allowed_types = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
        if content_type not in allowed_types:
            logger.warning("Rejected media upload with unsupported content_type=%s", content_type)
            raise HTTPException(
                status_code=400,
                detail="Only JPEG, PNG, and WebP image uploads are supported.",
            )

        data = await file.read(cfg.max_upload_bytes + 1)
        if len(data) > cfg.max_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum size of {cfg.max_upload_bytes} bytes.",
            )

        conversion_warning: str | None = None
        try:
            with Image.open(BytesIO(data)) as img:
                img_format = (img.format or "").upper()
                if img_format == "JPEG":
                    width, height = img.size
                elif img_format in {"PNG", "WEBP"}:
                    if img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
                        rgba = img.convert("RGBA")
                        background = Image.new("RGB", rgba.size, (255, 255, 255))
                        background.paste(rgba, mask=rgba.split()[3])
                        rgb = background
                    else:
                        rgb = img.convert("RGB")
                    buf = BytesIO()
                    rgb.save(buf, format="JPEG", quality=95, subsampling=0)
                    data = buf.getvalue()
                    width, height = rgb.size
                    conversion_warning = (
                        f"Converted {img_format} to JPEG (quality=95, 4:4:4) for Instagram compatibility. "
                        "Slight quality loss or white background for transparency may occur."
                    )
                    logger.warning(
                        "Auto-converted %s upload (%s) to JPEG (%d bytes): %s",
                        img_format,
                        file.filename,
                        len(data),
                        conversion_warning,
                    )
                else:
                    logger.warning("Rejected media upload with unsupported image format=%s", img_format)
                    raise HTTPException(
                        status_code=400,
                        detail="Only JPEG, PNG, and WebP images are supported.",
                    )
        except (UnidentifiedImageError, OSError):
            logger.warning("Rejected invalid/corrupt media upload (%s)", file.filename)
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid image.")

        asset_id = new_uuid()
        storage_key = await storage.save(data, ".jpg")
        preview_url = f"/api/media/{asset_id}/file"
        resolved_public_url = (
            public_url.strip()
            if public_url and public_url.strip()
            else f"{cfg.public_base_url.rstrip('/')}{preview_url}"
        )

        asset = MediaAsset(
            id=asset_id,
            filename=Path(file.filename or "upload.jpg").name,
            storage_key=storage_key,
            public_url=resolved_public_url,
            mime_type="image/jpeg",
            size_bytes=len(data),
            width=width,
            height=height,
        )
        session.add(asset)
        await session.commit()
        await session.refresh(asset)
        audit_logger.info(
            "MEDIA_UPLOADED media_id=%s filename=%s size=%d dims=%dx%d",
            asset.id,
            asset.filename,
            asset.size_bytes,
            asset.width,
            asset.height,
        )
        return MediaAssetResponse(
            id=asset.id,
            filename=asset.filename,
            storage_key=asset.storage_key,
            public_url=asset.public_url,
            preview_url=preview_url,
            mime_type=asset.mime_type,
            size_bytes=asset.size_bytes,
            width=asset.width,
            height=asset.height,
            created_at=asset.created_at,
            warning=conversion_warning,
        )

    @app.get("/api/media/{media_id}/file", tags=["media"])
    async def get_media_file(
        media_id: str,
        session: AsyncSession = Depends(get_session),
        storage: StorageProvider = Depends(get_storage_dep),
    ) -> FileResponse:
        asset = await session.get(MediaAsset, media_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found")
        path = storage.get_path(asset.storage_key)
        if not path.exists():
            raise HTTPException(status_code=404, detail="Media file missing from storage")
        return FileResponse(path, media_type=asset.mime_type, filename=asset.filename)

    @app.get("/api/media", response_model=list[MediaAssetResponse], tags=["media"])
    async def list_media(session: AsyncSession = Depends(get_session)) -> list[MediaAssetResponse]:
        rows = (await session.execute(select(MediaAsset).order_by(MediaAsset.created_at.desc()))).scalars().all()
        return [
            MediaAssetResponse(
                id=asset.id,
                filename=asset.filename,
                storage_key=asset.storage_key,
                public_url=asset.public_url,
                preview_url=f"/api/media/{asset.id}/file",
                mime_type=asset.mime_type,
                size_bytes=asset.size_bytes,
                width=asset.width,
                height=asset.height,
                created_at=asset.created_at,
            )
            for asset in rows
        ]

    @app.delete("/api/media/{media_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["media"])
    async def delete_media(
        media_id: str,
        session: AsyncSession = Depends(get_session),
        storage: StorageProvider = Depends(get_storage_dep),
    ) -> Response:
        asset = await session.get(MediaAsset, media_id)
        if asset is None:
            raise HTTPException(status_code=404, detail="Media asset not found")
        storage_key = asset.storage_key
        try:
            await session.delete(asset)
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete media asset used by an existing post.",
            )
        await storage.delete(storage_key)
        audit_logger.info("MEDIA_DELETED media_id=%s filename=%s", asset.id, asset.filename)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/api/templates", response_model=list[CaptionTemplateResponse], tags=["templates"])
    async def list_templates(session: AsyncSession = Depends(get_session)) -> list[CaptionTemplate]:
        result = await session.execute(select(CaptionTemplate).order_by(CaptionTemplate.created_at.desc()))
        return list(result.scalars().all())

    @app.post(
        "/api/templates",
        response_model=CaptionTemplateResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["templates"],
    )
    async def create_template(
        payload: CaptionTemplateCreate,
        session: AsyncSession = Depends(get_session),
    ) -> CaptionTemplate:
        tmpl = CaptionTemplate(name=payload.name.strip(), content=payload.content)
        session.add(tmpl)
        await session.commit()
        await session.refresh(tmpl)
        return tmpl

    @app.delete("/api/templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["templates"])
    async def delete_template(
        template_id: str,
        session: AsyncSession = Depends(get_session),
    ) -> Response:
        tmpl = await session.get(CaptionTemplate, template_id)
        if tmpl is None:
            raise HTTPException(status_code=404, detail="Template not found")
        await session.delete(tmpl)
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/api/posts/export.csv", tags=["posts"])
    async def export_posts_csv(session: AsyncSession = Depends(get_session)) -> Response:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.account))
            .order_by(ScheduledPost.scheduled_at.asc())
        )
        posts = (await session.execute(stmt)).scalars().all()
        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "account_handle",
                "status",
                "caption",
                "scheduled_at",
                "user_timezone",
                "ig_media_id",
                "retry_count",
                "last_error",
            ]
        )
        for p in posts:
            writer.writerow(
                [
                    p.id,
                    p.account.handle if p.account else "",
                    p.status,
                    p.caption,
                    p.scheduled_at.isoformat() if p.scheduled_at else "",
                    p.user_timezone,
                    p.ig_media_id or "",
                    p.retry_count,
                    p.last_error or "",
                ]
            )
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="postcue-schedule.csv"'},
        )

    @app.get("/api/posts", response_model=list[PostResponse], tags=["posts"])
    async def list_posts(
        status_filter: PostStatus | None = Query(default=None, alias="status"),
        session: AsyncSession = Depends(get_session),
    ) -> list[ScheduledPost]:
        stmt = select(ScheduledPost).order_by(ScheduledPost.scheduled_at.asc())
        if status_filter is not None:
            stmt = stmt.where(ScheduledPost.status == status_filter.value)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @app.get("/api/posts/{post_id}", response_model=PostDetailResponse, tags=["posts"])
    async def get_post(
        post_id: str,
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.attempts))
            .where(ScheduledPost.id == post_id)
        )
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        return post

    @app.post(
        "/api/posts",
        response_model=PostResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["posts"],
    )
    async def create_post(
        payload: PostCreate,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        account = await session.get(SocialAccount, payload.account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password)
        media = await session.get(MediaAsset, payload.media_asset_id)
        if media is None:
            raise HTTPException(status_code=404, detail="Media asset not found")

        initial_status = (
            payload.status.value
            if payload.status in {PostStatus.DRAFT, PostStatus.SCHEDULED}
            else PostStatus.SCHEDULED.value
        )
        scheduled_utc = local_to_utc(payload.scheduled_at, payload.user_timezone)
        post = ScheduledPost(
            account_id=payload.account_id,
            media_asset_id=payload.media_asset_id,
            caption=payload.caption,
            scheduled_at=scheduled_utc,
            user_timezone=payload.user_timezone,
            status=initial_status,
        )
        session.add(post)
        await session.commit()
        await session.refresh(post)
        audit_logger.info(
            "POST_CREATED post_id=%s account=%s status=%s scheduled_at=%s tz=%s media_id=%s caption=%r",
            post.id,
            account.handle,
            post.status,
            post.scheduled_at.isoformat() if post.scheduled_at else None,
            post.user_timezone,
            post.media_asset_id,
            _preview(post.caption),
        )
        return post

    @app.patch("/api/posts/{post_id}", response_model=PostResponse, tags=["posts"])
    async def update_post(
        post_id: str,
        payload: PostUpdate,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        account = await session.get(SocialAccount, post.account_id)
        if account is not None:
            _require_local_password(account, x_account_password)
        if post.status not in {PostStatus.DRAFT.value, PostStatus.SCHEDULED.value}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot edit post in status {post.status}.",
            )

        if payload.caption is not None:
            post.caption = payload.caption
        if payload.user_timezone is not None:
            post.user_timezone = payload.user_timezone
        if payload.scheduled_at is not None:
            post.scheduled_at = local_to_utc(payload.scheduled_at, post.user_timezone)
        if payload.status is not None and payload.status in {PostStatus.DRAFT, PostStatus.SCHEDULED}:
            post.status = payload.status.value
        post.updated_at = utcnow()
        await session.commit()
        await session.refresh(post)
        audit_logger.info(
            "POST_UPDATED post_id=%s account=%s status=%s scheduled_at=%s caption=%r",
            post.id,
            account.handle if account else post.account_id,
            post.status,
            post.scheduled_at.isoformat() if post.scheduled_at else None,
            _preview(post.caption),
        )
        return post

    @app.post("/api/posts/{post_id}/cancel", response_model=PostResponse, tags=["posts"])
    async def cancel_post(
        post_id: str,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        account = await session.get(SocialAccount, post.account_id)
        if account is not None:
            _require_local_password(account, x_account_password)
        if post.status != PostStatus.SCHEDULED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only SCHEDULED posts can be cancelled (current status: {post.status}).",
            )
        post.status = PostStatus.CANCELLED.value
        post.updated_at = utcnow()
        await session.commit()
        await session.refresh(post)
        audit_logger.info(
            "POST_CANCELLED post_id=%s account=%s",
            post.id,
            account.handle if account else post.account_id,
        )
        return post

    @app.post("/api/posts/{post_id}/publish-now", response_model=PostResponse, tags=["posts"])
    async def publish_post_now(
        post_id: str,
        request: Request,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        account = await session.get(SocialAccount, post.account_id)
        if account is not None:
            _require_local_password(account, x_account_password)
        if post.status not in {
            PostStatus.DRAFT.value,
            PostStatus.SCHEDULED.value,
            PostStatus.FAILED_RETRYABLE.value,
            PostStatus.FAILED_TERMINAL.value,
        }:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot publish post in status {post.status}.",
            )
        now = utcnow()
        post.status = PostStatus.SCHEDULED.value
        post.scheduled_at = now
        post.next_retry_at = None
        post.last_error = None
        post.updated_at = now
        await session.commit()

        claimed = await try_claim_post(request.app.state.session_maker, post_id, now)
        if claimed:
            await process_claimed_post(
                request.app.state.session_maker,
                post_id,
                publisher=request.app.state.publisher,
                browser_publisher=request.app.state.browser_publisher,
                storage=request.app.state.storage,
                cipher=request.app.state.cipher,
                settings=request.app.state.settings,
                now=now,
            )
        await session.refresh(post)
        audit_logger.info(
            "POST_PUBLISH_NOW post_id=%s account=%s outcome=%s media_id=%s",
            post.id,
            account.handle if account else post.account_id,
            post.status,
            post.ig_media_id,
        )
        return post

    @app.post("/api/posts/{post_id}/retry", response_model=PostResponse, tags=["posts"])
    async def retry_post(
        post_id: str,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        account = await session.get(SocialAccount, post.account_id)
        if account is not None:
            _require_local_password(account, x_account_password)
        if post.status not in {PostStatus.FAILED_RETRYABLE.value, PostStatus.FAILED_TERMINAL.value}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only FAILED posts can be retried (current status: {post.status}).",
            )
        now = utcnow()
        post.status = PostStatus.SCHEDULED.value
        post.scheduled_at = now
        post.retry_count = 0
        post.next_retry_at = None
        post.last_error = None
        post.updated_at = now
        await session.commit()
        await session.refresh(post)
        audit_logger.info("POST_RETRY post_id=%s account=%s", post.id, account.handle if account else post.account_id)
        return post

    @app.post(
        "/api/posts/{post_id}/duplicate",
        response_model=PostResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["posts"],
    )
    async def duplicate_post(
        post_id: str,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        account = await session.get(SocialAccount, post.account_id)
        if account is not None:
            _require_local_password(account, x_account_password)
        copy = ScheduledPost(
            account_id=post.account_id,
            media_asset_id=post.media_asset_id,
            caption=post.caption,
            scheduled_at=utcnow(),
            user_timezone=post.user_timezone,
            status=PostStatus.DRAFT.value,
        )
        session.add(copy)
        await session.commit()
        await session.refresh(copy)
        return copy

    return app


app = create_app()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run the PostCue server")
    parser.add_argument(
        "--auto-setup",
        action="store_true",
        help="Create .env with a generated FERNET_KEY and default settings if missing before starting.",
    )
    args = parser.parse_args()
    if args.auto_setup:
        try:
            _, setup_msg = ensure_env_fernet_key(fail_if_configured=True)
            print(setup_msg)
        except RuntimeError as exc:
            print(f"Error: {exc}")
            raise SystemExit(1) from exc
        app = create_app()
    uvicorn.run(app, host="0.0.0.0", port=8000)
