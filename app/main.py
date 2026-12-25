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
from typing import AsyncGenerator, Literal

import uvicorn
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from PIL import Image, UnidentifiedImageError
from sqlalchemy import func, select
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
from app.comments import (
    deliver_comment_reply,
    get_browser_scan_schedule,
    is_own_author,
    process_post_auto_replies,
    sync_all_post_comments,
    sync_browser_post_comments,
    try_claim_browser_scan_slot,
    validate_auto_reply_settings,
)
from app.models import (
    AccountType,
    AppSetting,
    AutoReplyMode,
    CaptionTemplate,
    CommentReply,
    CommentReplyStatus,
    CommentReplyTrigger,
    IgComment,
    MediaAsset,
    PostStatus,
    ScheduledPost,
    SocialAccount,
    new_uuid,
    utcnow,
)
from app.publishers.base import TerminalPublishError, get_publish_activity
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
    BrowserCommentScanStatusResponse,
    BrowserLoginRequest,
    BrowserSessionImportRequest,
    CaptionTemplateCreate,
    CaptionTemplateResponse,
    CommentCountsResponse,
    CommentReplyCreate,
    CommentReplyResponse,
    CommentResponse,
    CommentSyncError,
    CommentSyncResponse,
    CommentUpdate,
    ForceBrowserCommentScanRequest,
    ForceBrowserCommentScanResponse,
    HealthResponse,
    MediaAssetResponse,
    DevInstagramCommentCreate,
    DevInstagramPostResponse,
    PostCreate,
    PostDetailResponse,
    PostResponse,
    PostUpdate,
    ThreadCommentResponse,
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
    "/api/comments",
    "/api/comments/counts",
    "/api/activity",
}


_SENSITIVE_KEY_PARTS = ("password", "secret", "token", "cookie", "storage_state", "authorization", "fernet")


def _redact_payload(obj, *, max_str: int = 240):
    if isinstance(obj, dict):
        redacted = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if any(part in key_lower for part in _SENSITIVE_KEY_PARTS):
                redacted[k] = "***REDACTED***"
            else:
                redacted[k] = _redact_payload(v, max_str=max_str)
        return redacted
    if isinstance(obj, list):
        return [_redact_payload(item, max_str=max_str) for item in obj]
    if isinstance(obj, str) and len(obj) > max_str:
        return f"{obj[:max_str]}…({len(obj)} chars)"
    return obj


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
        if row.key == "dev_mode":
            cfg.dev_mode = raw.lower() in {"1", "true", "yes"}
        elif row.key == "meta_app_id":
            cfg.meta_app_id = raw
        elif row.key == "meta_app_secret":
            cfg.meta_app_secret = raw
        elif row.key == "public_base_url":
            cfg.public_base_url = raw
        elif row.key == "meta_oauth_redirect_uri":
            cfg.meta_oauth_redirect_uri = raw
        elif row.key == "browser_comment_scan_enabled":
            cfg.browser_comment_scan_enabled = raw.lower() in {"1", "true", "yes"}
        elif row.key == "browser_comment_scan_interval_seconds":
            try:
                cfg.browser_comment_scan_interval_seconds = max(3600, int(raw))
            except ValueError:
                pass
        elif row.key == "browser_comment_scan_jitter_min_seconds":
            try:
                cfg.browser_comment_scan_jitter_min_seconds = max(181, int(raw))
            except ValueError:
                pass
        elif row.key == "browser_comment_scan_jitter_max_seconds":
            try:
                cfg.browser_comment_scan_jitter_max_seconds = max(181, int(raw))
            except ValueError:
                pass


def _serialize_app_settings(cfg: Settings) -> AppSettingsResponse:
    return AppSettingsResponse(
        dev_mode=cfg.dev_mode,
        meta_app_id=cfg.meta_app_id,
        has_meta_app_secret=bool(cfg.meta_app_secret),
        public_base_url=cfg.public_base_url,
        meta_oauth_redirect_uri=cfg.meta_oauth_redirect_uri,
        browser_comment_scan_enabled=cfg.browser_comment_scan_enabled,
        browser_comment_scan_interval_seconds=cfg.browser_comment_scan_interval_seconds,
        browser_comment_scan_jitter_min_seconds=cfg.browser_comment_scan_jitter_min_seconds,
        browser_comment_scan_jitter_max_seconds=cfg.browser_comment_scan_jitter_max_seconds,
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
        comments_last_synced_at=account.comments_last_synced_at,
        comments_last_error=account.comments_last_error,
        created_at=account.created_at,
    )


def _require_dev_mode(request: Request) -> None:
    if not request.app.state.settings.dev_mode:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Dev Instagram is only available in Developer Mode.",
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


def _serialize_thread_comment(comment: IgComment) -> ThreadCommentResponse:
    return ThreadCommentResponse(
        id=comment.id,
        ig_comment_id=comment.ig_comment_id,
        author_username=comment.author_username,
        author_ig_user_id=comment.author_ig_user_id,
        text=comment.text,
        like_count=comment.like_count,
        ig_created_at=comment.ig_created_at,
    )


def _serialize_comment(comment: IgComment, nested: list[IgComment]) -> CommentResponse:
    account = comment.account
    post = comment.post
    reply = comment.replies[0] if comment.replies else None
    own_nested = [item for item in nested if account is not None and is_own_author(item, account)]
    is_answered = (
        reply is not None
        and reply.status in {CommentReplyStatus.PENDING.value, CommentReplyStatus.SENT.value}
    ) or bool(own_nested)
    return CommentResponse(
        id=comment.id,
        account_id=comment.account_id,
        account_handle=account.handle if account else "",
        account_has_local_password=bool(account and account.local_password_hash),
        post_id=comment.post_id,
        post_caption=post.caption if post else "",
        post_media_asset_id=post.media_asset_id if post else None,
        ig_media_id=comment.ig_media_id,
        ig_comment_id=comment.ig_comment_id,
        author_username=comment.author_username,
        author_ig_user_id=comment.author_ig_user_id,
        text=comment.text,
        like_count=comment.like_count,
        ig_created_at=comment.ig_created_at,
        fetched_at=comment.fetched_at,
        is_read=comment.is_read,
        is_answered=is_answered,
        is_own_comment=bool(account is not None and is_own_author(comment, account)),
        source=comment.source,
        thread_replies=[
            _serialize_thread_comment(item)
            for item in nested
            if not (account is not None and is_own_author(item, account))
        ],
        account_reply=CommentReplyResponse.model_validate(reply) if reply is not None else None,
    )


async def _load_nested_comments(
    session: AsyncSession,
    roots: list[IgComment],
) -> dict[str, list[IgComment]]:
    root_ig_ids = [root.ig_comment_id for root in roots]
    if not root_ig_ids:
        return {}
    rows = (
        await session.execute(
            select(IgComment)
            .where(IgComment.parent_ig_comment_id.in_(root_ig_ids))
            .order_by(IgComment.ig_created_at.asc(), IgComment.fetched_at.asc())
        )
    ).scalars().all()
    nested: dict[str, list[IgComment]] = {}
    for row in rows:
        if row.parent_ig_comment_id:
            nested.setdefault(row.parent_ig_comment_id, []).append(row)
    return nested


async def _load_comment_response(session: AsyncSession, comment_id: str) -> CommentResponse | None:
    stmt = (
        select(IgComment)
        .options(
            selectinload(IgComment.replies),
            selectinload(IgComment.post),
            selectinload(IgComment.account),
        )
        .where(IgComment.id == comment_id)
        .execution_options(populate_existing=True)
    )
    comment = (await session.execute(stmt)).scalar_one_or_none()
    if comment is None:
        return None
    nested_map = await _load_nested_comments(session, [comment])
    return _serialize_comment(comment, nested_map.get(comment.ig_comment_id, []))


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
                if isinstance(saved_mode.get("dev_mode"), bool):
                    app_settings.dev_mode = saved_mode["dev_mode"]
            except (OSError, json.JSONDecodeError):
                logger.warning("Could not read workspace mode file %s; using default", mode_file)

        live_db_url = get_workspace_database_url(app_settings, is_dev=False)
        dev_db_url = get_workspace_database_url(app_settings, is_dev=True)
        run_migrations(live_db_url)
        run_migrations(dev_db_url)

        live_engine = create_db_engine(live_db_url)
        dev_engine = create_db_engine(dev_db_url)
        live_session_maker = create_session_maker(live_engine)
        dev_session_maker = create_session_maker(dev_engine)
        live_storage = LocalStorage(get_workspace_media_dir(app_settings, is_dev=False))
        dev_storage = LocalStorage(get_workspace_media_dir(app_settings, is_dev=True))

        # Apply persisted non-mode settings from the live DB (keeps Meta App credentials shared).
        saved_dev = app_settings.dev_mode
        await _apply_persisted_settings(live_session_maker, app_settings, cipher)
        if mode_file.exists():
            app_settings.dev_mode = saved_dev

        app.state.workspaces = {
            "live": {"engine": live_engine, "session_maker": live_session_maker, "storage": live_storage},
            "dev": {"engine": dev_engine, "session_maker": dev_session_maker, "storage": dev_storage},
        }
        active_key = "dev" if app_settings.dev_mode else "live"
        active_ws = app.state.workspaces[active_key]

        publisher = GraphApiPublisher(
            dev_mode=app_settings.dev_mode,
            api_version=app_settings.ig_graph_api_version,
            base_url=app_settings.ig_graph_api_base_url,
        )
        oauth_client = InstagramOAuthClient(app_settings)
        browser_publisher = BrowserPublisher(dev_mode=app_settings.dev_mode)

        app.state.settings = app_settings
        app.state.cipher = cipher
        app.state.engine = active_ws["engine"]
        app.state.session_maker = active_ws["session_maker"]
        app.state.storage = active_ws["storage"]
        app.state.publisher = publisher
        app.state.oauth_client = oauth_client
        app.state.browser_publisher = browser_publisher
        logger.info("Active workspace=%s db=%s", active_key, dev_db_url if app_settings.dev_mode else live_db_url)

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
            await dev_engine.dispose()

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
        path = request.url.path
        payload_summary = ""
        if path.startswith("/api/") and request.method in {"POST", "PATCH", "PUT", "DELETE"}:
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" in ctype:
                raw_body = await request.body()
                if raw_body:
                    try:
                        parsed = json.loads(raw_body)
                        payload_summary = f" payload={json.dumps(_redact_payload(parsed), ensure_ascii=False)}"
                    except (ValueError, UnicodeDecodeError):
                        payload_summary = f" payload=<invalid-json:{len(raw_body)}B>"
            elif "multipart/form-data" in ctype:
                payload_summary = " payload=<multipart>"
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        is_quiet_poll = request.method == "GET" and path in _QUIET_POLL_PATHS and response.status_code < 400
        if not is_quiet_poll and path.startswith("/api/"):
            query = f"?{request.url.query}" if request.url.query else ""
            log_fn = logger.warning if response.status_code >= 400 else logger.info
            log_fn(
                "HTTP %s %s%s -> %d (%.1fms) ip=%s%s",
                request.method,
                path,
                query,
                response.status_code,
                elapsed_ms,
                _client_ip(request),
                payload_summary,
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

    @app.get("/api/activity", tags=["health"])
    async def get_activity() -> dict:
        return get_publish_activity()

    @app.get("/api/health", response_model=HealthResponse, tags=["health"])
    async def health(
        session: AsyncSession = Depends(get_session),
        cfg: Settings = Depends(get_settings_dep),
    ) -> HealthResponse:
        db_ok = await check_db_health(session)
        return HealthResponse(status="ok" if db_ok else "error", db_ok=db_ok, dev_mode=cfg.dev_mode)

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
                    "auto_reply_mode": p.auto_reply_mode,
                    "auto_reply_keywords": p.auto_reply_keywords,
                    "auto_reply_message": p.auto_reply_message,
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
        if payload.dev_mode is not None:
            cfg.dev_mode = payload.dev_mode
            updates["dev_mode"] = ("true" if payload.dev_mode else "false", False)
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
        if payload.browser_comment_scan_enabled is not None:
            cfg.browser_comment_scan_enabled = payload.browser_comment_scan_enabled
            updates["browser_comment_scan_enabled"] = (
                "true" if payload.browser_comment_scan_enabled else "false",
                False,
            )
        if payload.browser_comment_scan_interval_seconds is not None:
            cfg.browser_comment_scan_interval_seconds = payload.browser_comment_scan_interval_seconds
            updates["browser_comment_scan_interval_seconds"] = (
                str(payload.browser_comment_scan_interval_seconds),
                False,
            )
        next_jitter_min = (
            payload.browser_comment_scan_jitter_min_seconds
            if payload.browser_comment_scan_jitter_min_seconds is not None
            else cfg.browser_comment_scan_jitter_min_seconds
        )
        next_jitter_max = (
            payload.browser_comment_scan_jitter_max_seconds
            if payload.browser_comment_scan_jitter_max_seconds is not None
            else cfg.browser_comment_scan_jitter_max_seconds
        )
        if next_jitter_max < next_jitter_min:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Browser comment scan max jitter must be greater than or equal to min jitter.",
            )
        if payload.browser_comment_scan_jitter_min_seconds is not None:
            cfg.browser_comment_scan_jitter_min_seconds = payload.browser_comment_scan_jitter_min_seconds
            updates["browser_comment_scan_jitter_min_seconds"] = (
                str(payload.browser_comment_scan_jitter_min_seconds),
                False,
            )
        if payload.browser_comment_scan_jitter_max_seconds is not None:
            cfg.browser_comment_scan_jitter_max_seconds = payload.browser_comment_scan_jitter_max_seconds
            updates["browser_comment_scan_jitter_max_seconds"] = (
                str(payload.browser_comment_scan_jitter_max_seconds),
                False,
            )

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
        request.app.state.publisher.dev_mode = cfg.dev_mode
        request.app.state.publisher.publisher_type = (
            "graph_api_dev" if cfg.dev_mode else "graph_api"
        )
        request.app.state.oauth_client = InstagramOAuthClient(cfg)
        request.app.state.browser_publisher.dev_mode = cfg.dev_mode
        if payload.dev_mode is not None:
            ws_key = "dev" if cfg.dev_mode else "live"
            active_ws = request.app.state.workspaces[ws_key]
            request.app.state.engine = active_ws["engine"]
            request.app.state.session_maker = active_ws["session_maker"]
            request.app.state.storage = active_ws["storage"]
            get_workspace_mode_file(cfg).write_text(
                json.dumps({"dev_mode": cfg.dev_mode}),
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

        # Allow raw uploads up to 4x max_upload_bytes so oversized photos/PNGs can be auto-compressed.
        raw_limit = cfg.max_upload_bytes * 4
        data = await file.read(raw_limit + 1)
        if len(data) > raw_limit:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum raw upload size of {raw_limit} bytes.",
            )

        orig_size = len(data)
        conversion_warning: str | None = None
        try:
            with Image.open(BytesIO(data)) as img:
                img_format = (img.format or "").upper()
                if img_format == "JPEG" and orig_size <= cfg.max_upload_bytes:
                    width, height = img.size
                elif img_format in {"JPEG", "MPO", "PNG", "WEBP"}:
                    if img.mode in {"RGBA", "LA"} or (img.mode == "P" and "transparency" in img.info):
                        rgba = img.convert("RGBA")
                        background = Image.new("RGB", rgba.size, (255, 255, 255))
                        background.paste(rgba, mask=rgba.split()[3])
                        rgb = background
                    else:
                        rgb = img.convert("RGB")

                    compressed = False
                    if img_format in {"PNG", "WEBP"}:
                        buf = BytesIO()
                        rgb.save(buf, format="JPEG", quality=95, subsampling=0)
                        candidate = buf.getvalue()
                        if len(candidate) <= cfg.max_upload_bytes:
                            data = candidate
                            width, height = rgb.size
                            conversion_warning = (
                                f"Converted {img_format} to JPEG (quality=95, 4:4:4) for Instagram compatibility. "
                                "Slight quality loss or white background for transparency may occur."
                            )
                            compressed = True

                    if not compressed:
                        work = rgb
                        fitted = False
                        chosen_quality = 92
                        for max_side in (None, 2160, 1920, 1600, 1440, 1080):
                            if max_side is not None and max(work.size) > max_side:
                                work = rgb.copy()
                                work.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                            for quality in (92, 85, 78, 70, 60):
                                buf = BytesIO()
                                work.save(buf, format="JPEG", quality=quality, optimize=True)
                                candidate = buf.getvalue()
                                if len(candidate) <= cfg.max_upload_bytes:
                                    data = candidate
                                    width, height = work.size
                                    chosen_quality = quality
                                    fitted = True
                                    break
                            if fitted:
                                break
                        if not fitted:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    f"Could not compress image under maximum size of {cfg.max_upload_bytes} bytes."
                                ),
                            )
                        conversion_warning = (
                            f"File size exceeded max allowed; auto-compressed {img_format} to JPEG "
                            f"({orig_size / (1024 * 1024):.1f} MB → {len(data) / (1024 * 1024):.1f} MB, "
                            f"{width}x{height}, quality={chosen_quality})."
                        )

                    logger.warning(
                        "Processed %s upload (%s) to JPEG (%d -> %d bytes, %dx%d): %s",
                        img_format,
                        file.filename,
                        orig_size,
                        len(data),
                        width,
                        height,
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

    def _extract_post_url(post: ScheduledPost) -> str | None:
        media_id = post.ig_media_id or ""
        if media_id.startswith("ig_post_"):
            shortcode = media_id[len("ig_post_") :]
            if shortcode:
                return f"https://www.instagram.com/p/{shortcode}/"
        for att in getattr(post, "attempts", []) or []:
            if att.status != PostStatus.PUBLISHED.value or not att.response_payload:
                continue
            try:
                parsed = json.loads(att.response_payload)
                publish_info = parsed.get("publish") if isinstance(parsed, dict) else None
                if isinstance(publish_info, dict) and publish_info.get("permalink"):
                    return str(publish_info["permalink"])
            except (ValueError, TypeError):
                continue
        return None

    def _serialize_post_response(post: ScheduledPost) -> PostResponse:
        return PostResponse(
            id=post.id,
            account_id=post.account_id,
            media_asset_id=post.media_asset_id,
            caption=post.caption,
            scheduled_at=post.scheduled_at,
            user_timezone=post.user_timezone,
            status=PostStatus(post.status),
            ig_container_id=post.ig_container_id,
            ig_media_id=post.ig_media_id,
            ig_post_url=_extract_post_url(post),
            retry_count=post.retry_count,
            next_retry_at=post.next_retry_at,
            last_error=post.last_error,
            auto_reply_mode=AutoReplyMode(post.auto_reply_mode),
            auto_reply_keywords=post.auto_reply_keywords,
            auto_reply_message=post.auto_reply_message,
            created_at=post.created_at,
            updated_at=post.updated_at,
        )

    @app.get("/api/posts", response_model=list[PostResponse], tags=["posts"])
    async def list_posts(
        status_filter: PostStatus | None = Query(default=None, alias="status"),
        session: AsyncSession = Depends(get_session),
    ) -> list[PostResponse]:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.attempts))
            .order_by(ScheduledPost.scheduled_at.asc())
        )
        if status_filter is not None:
            stmt = stmt.where(ScheduledPost.status == status_filter.value)
        result = await session.execute(stmt)
        return [_serialize_post_response(p) for p in result.scalars().all()]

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
        try:
            validate_auto_reply_settings(
                payload.auto_reply_mode.value,
                payload.auto_reply_keywords,
                payload.auto_reply_message,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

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
            auto_reply_mode=payload.auto_reply_mode.value,
            auto_reply_keywords=payload.auto_reply_keywords.strip(),
            auto_reply_message=payload.auto_reply_message.strip(),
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

        auto_reply_touched = any(
            value is not None
            for value in (
                payload.auto_reply_mode,
                payload.auto_reply_keywords,
                payload.auto_reply_message,
            )
        )
        next_mode = (
            payload.auto_reply_mode.value if payload.auto_reply_mode is not None else post.auto_reply_mode
        )
        next_keywords = (
            payload.auto_reply_keywords.strip()
            if payload.auto_reply_keywords is not None
            else post.auto_reply_keywords
        )
        next_message = (
            payload.auto_reply_message.strip()
            if payload.auto_reply_message is not None
            else post.auto_reply_message
        )
        if auto_reply_touched:
            try:
                validate_auto_reply_settings(next_mode, next_keywords, next_message)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

        has_protected_changes = any(
            value is not None
            for value in (payload.caption, payload.scheduled_at, payload.user_timezone, payload.status)
        )
        if post.status not in {PostStatus.DRAFT.value, PostStatus.SCHEDULED.value} and has_protected_changes:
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
        if payload.auto_reply_mode is not None:
            post.auto_reply_mode = next_mode
        if payload.auto_reply_keywords is not None:
            post.auto_reply_keywords = next_keywords
        if payload.auto_reply_message is not None:
            post.auto_reply_message = next_message
        post.updated_at = utcnow()
        await session.commit()
        await session.refresh(post)
        if (
            auto_reply_touched
            and post.status == PostStatus.PUBLISHED.value
            and post.auto_reply_mode != AutoReplyMode.OFF.value
        ):
            try:
                await process_post_auto_replies(
                    request.app.state.session_maker,
                    post.id,
                    publisher=request.app.state.publisher,
                    cipher=request.app.state.cipher,
                )
            except Exception:
                logger.exception("Auto-reply processing failed after updating post %s", post.id)
        audit_logger.info(
            "POST_UPDATED post_id=%s account=%s status=%s scheduled_at=%s caption=%r auto_reply_mode=%s",
            post.id,
            account.handle if account else post.account_id,
            post.status,
            post.scheduled_at.isoformat() if post.scheduled_at else None,
            _preview(post.caption),
            post.auto_reply_mode,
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

    async def _list_all_comment_payloads(
        session: AsyncSession,
        *,
        account_id: str | None = None,
    ) -> list[CommentResponse]:
        stmt = (
            select(IgComment)
            .options(
                selectinload(IgComment.replies),
                selectinload(IgComment.post),
                selectinload(IgComment.account),
            )
            .where(IgComment.parent_ig_comment_id.is_(None))
            .order_by(func.coalesce(IgComment.ig_created_at, IgComment.fetched_at).desc())
        )
        if account_id:
            stmt = stmt.where(IgComment.account_id == account_id)
        roots = [row for row in (await session.execute(stmt)).scalars().all() if row.account is not None]
        nested_map = await _load_nested_comments(session, roots)
        results: list[CommentResponse] = []
        for root in roots:
            if root.post is not None and root.post.status == PostStatus.DELETED.value:
                continue
            if is_own_author(root, root.account):
                continue
            results.append(_serialize_comment(root, nested_map.get(root.ig_comment_id, [])))
        return results

    @app.get("/api/comments/counts", response_model=CommentCountsResponse, tags=["comments"])
    async def comment_counts(
        account_id: str | None = Query(default=None),
        session: AsyncSession = Depends(get_session),
    ) -> CommentCountsResponse:
        payloads = await _list_all_comment_payloads(session, account_id=account_id)
        return CommentCountsResponse(
            total=len(payloads),
            unanswered=sum(1 for item in payloads if not item.is_answered),
            unread=sum(1 for item in payloads if not item.is_read),
        )

    @app.get("/api/comments", response_model=list[CommentResponse], tags=["comments"])
    async def list_comments(
        filter: Literal["all", "unanswered", "unread"] = Query(default="unanswered"),
        account_id: str | None = Query(default=None),
        search: str | None = Query(default=None, max_length=200),
        session: AsyncSession = Depends(get_session),
    ) -> list[CommentResponse]:
        payloads = await _list_all_comment_payloads(session, account_id=account_id)
        search_lower = (search or "").strip().lower()
        results: list[CommentResponse] = []
        for payload in payloads:
            if filter == "unanswered" and payload.is_answered:
                continue
            if filter == "unread" and payload.is_read:
                continue
            if search_lower:
                haystack = " ".join(
                    [
                        payload.text,
                        payload.author_username,
                        payload.post_caption,
                        payload.account_handle,
                        " ".join(item.text for item in payload.thread_replies),
                    ]
                ).lower()
                if search_lower not in haystack:
                    continue
            results.append(payload)
        return results

    @app.post("/api/comments/sync", response_model=CommentSyncResponse, tags=["comments"])
    async def sync_comments(
        request: Request,
        account_id: str | None = Query(default=None),
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> CommentSyncResponse:
        account_ids: list[str] | None = None
        pre_errors: list[dict[str, str]] = []
        if account_id:
            account = await session.get(SocialAccount, account_id)
            if account is None:
                raise HTTPException(status_code=404, detail="Account not found")
            _require_local_password(account, x_account_password)
            account_ids = [account.id]
        else:
            accounts = list((await session.execute(select(SocialAccount))).scalars().all())
            account_ids = []
            for acct in accounts:
                if not acct.local_password_hash:
                    account_ids.append(acct.id)
                    continue
                if x_account_password and verify_local_password(x_account_password, acct.local_password_hash):
                    account_ids.append(acct.id)
                    continue
                pre_errors.append(
                    {
                        "account_id": acct.id,
                        "handle": acct.handle,
                        "error": f"Local password required for account {acct.handle}.",
                    }
                )

        summary = await sync_all_post_comments(
            request.app.state.session_maker,
            publisher=request.app.state.publisher,
            cipher=request.app.state.cipher,
            settings=request.app.state.settings,
            account_ids=account_ids,
        )
        if pre_errors:
            summary["errors"] = pre_errors + list(summary.get("errors") or [])
        audit_logger.info(
            "COMMENTS_SYNCED synced_posts=%s new_comments=%s auto_replies_sent=%s errors=%d",
            summary.get("synced_posts", 0),
            summary.get("new_comments", 0),
            summary.get("auto_replies_sent", 0),
            len(summary.get("errors") or []),
        )
        return CommentSyncResponse(**summary)

    @app.get(
        "/api/comments/browser-scan/status",
        response_model=BrowserCommentScanStatusResponse,
        tags=["comments"],
    )
    async def get_browser_comment_scan_status(
        request: Request,
    ) -> BrowserCommentScanStatusResponse:
        cfg = request.app.state.settings
        schedule = await get_browser_scan_schedule(request.app.state.session_maker, scope="force")
        remaining = int(schedule["cooldown_remaining_seconds"])
        return BrowserCommentScanStatusResponse(
            enabled=bool(cfg.browser_comment_scan_enabled),
            dev_mode=bool(cfg.dev_mode),
            interval_seconds=int(cfg.browser_comment_scan_interval_seconds),
            last_run_at=schedule["last_run_at"],
            next_allowed_at=schedule["next_allowed_at"],
            cooldown_remaining_seconds=remaining,
            can_force_refresh=remaining == 0,
            requires_dev_consent=True,
        )

    @app.post(
        "/api/comments/browser-scan/force",
        response_model=ForceBrowserCommentScanResponse,
        tags=["comments"],
    )
    async def force_browser_comment_scan(
        payload: ForceBrowserCommentScanRequest,
        request: Request,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> ForceBrowserCommentScanResponse:
        cfg = request.app.state.settings
        if not payload.accept_consequences:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please accept the terms and tick 'I agree that I want to force refresh this.' before continuing.",
            )

        browser_accounts = list(
            (
                await session.execute(
                    select(SocialAccount).where(
                        SocialAccount.account_type == AccountType.PERSONAL_BROWSER.value
                    )
                )
            )
            .scalars()
            .all()
        )
        protected_browser_accounts = [acct for acct in browser_accounts if acct.local_password_hash]
        if protected_browser_accounts and not any(
            x_account_password and verify_local_password(x_account_password, acct.local_password_hash)
            for acct in protected_browser_accounts
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Local password required to force refresh browser comments.",
            )

        claimed, schedule = await try_claim_browser_scan_slot(
            request.app.state.session_maker,
            interval_seconds=cfg.browser_comment_scan_interval_seconds,
            jitter_min_seconds=cfg.browser_comment_scan_jitter_min_seconds,
            jitter_max_seconds=cfg.browser_comment_scan_jitter_max_seconds,
            scope="force",
            initialize_if_missing=False,
        )
        if not claimed:
            remaining = int(schedule["cooldown_remaining_seconds"])
            mins = max(1, (remaining + 59) // 60)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Force refresh is locked by the DB cooldown. "
                    f"Try again in about {mins} minute{'s' if mins != 1 else ''} ({remaining}s)."
                ),
                headers={"Retry-After": str(remaining)},
            )

        summary = await sync_browser_post_comments(
            request.app.state.session_maker,
            browser_publisher=request.app.state.browser_publisher,
            cipher=request.app.state.cipher,
            now=schedule["last_run_at"],
        )
        audit_logger.info(
            "BROWSER_COMMENT_SCAN_FORCED dev_mode=%s scanned=%s new=%s skipped=%s errors=%s next_allowed_at=%s",
            cfg.dev_mode,
            summary["scanned_posts"],
            summary["new_comments"],
            summary["skipped_posts"],
            summary["errors"],
            schedule["next_allowed_at"].isoformat(),
        )
        return ForceBrowserCommentScanResponse(
            scanned_posts=summary["scanned_posts"],
            new_comments=summary["new_comments"],
            skipped_posts=summary["skipped_posts"],
            errors=summary["errors"],
            last_run_at=schedule["last_run_at"],
            next_allowed_at=schedule["next_allowed_at"],
            cooldown_remaining_seconds=int(schedule["delay_seconds"]),
            delay_seconds=int(schedule["delay_seconds"]),
        )

    @app.post(
        "/api/comments/{comment_id}/reply",
        response_model=CommentResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["comments"],
    )
    async def reply_to_comment(
        comment_id: str,
        payload: CommentReplyCreate,
        request: Request,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> CommentResponse:
        stmt = (
            select(IgComment)
            .options(
                selectinload(IgComment.replies),
                selectinload(IgComment.post),
                selectinload(IgComment.account),
            )
            .where(IgComment.id == comment_id)
        )
        comment = (await session.execute(stmt)).scalar_one_or_none()
        if comment is None:
            raise HTTPException(status_code=404, detail="Comment not found")
        if comment.parent_ig_comment_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only root-level comments can be replied to.",
            )
        account = comment.account
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password)
        if is_own_author(comment, account):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot reply to your own comment.",
            )
        nested_map = await _load_nested_comments(session, [comment])
        if any(is_own_author(item, account) for item in nested_map.get(comment.ig_comment_id, [])):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This comment already has a reply from this account.",
            )
        existing_reply = comment.replies[0] if comment.replies else None
        if existing_reply is not None and existing_reply.status != CommentReplyStatus.FAILED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This comment already has a reply from this account.",
            )

        now = utcnow()
        db_comment_id = comment.id
        ig_comment_id = comment.ig_comment_id
        account_handle = account.handle
        if existing_reply is not None:
            existing_reply.text = payload.text
            existing_reply.trigger = CommentReplyTrigger.MANUAL.value
            existing_reply.status = CommentReplyStatus.PENDING.value
            existing_reply.ig_reply_id = None
            existing_reply.error_message = None
            existing_reply.sent_at = None
            existing_reply.created_at = now
            reply_id = existing_reply.id
        else:
            reply_id = new_uuid()
            session.add(
                CommentReply(
                    id=reply_id,
                    comment_id=db_comment_id,
                    account_id=account.id,
                    text=payload.text,
                    trigger=CommentReplyTrigger.MANUAL.value,
                    status=CommentReplyStatus.PENDING.value,
                    created_at=now,
                )
            )
        comment.is_read = True
        await session.commit()

        sent = await deliver_comment_reply(
            request.app.state.session_maker,
            reply_id,
            publisher=request.app.state.publisher,
            browser_publisher=request.app.state.browser_publisher,
            cipher=request.app.state.cipher,
            now=now,
        )
        audit_logger.info(
            "COMMENT_REPLIED comment_id=%s ig_comment_id=%s account=%s status=%s",
            db_comment_id,
            ig_comment_id,
            account_handle,
            "SENT" if sent else "FAILED",
        )
        session.expire_all()
        refreshed = await _load_comment_response(session, db_comment_id)
        if refreshed is None:
            raise HTTPException(status_code=404, detail="Comment not found")
        if not sent:
            error_detail = (
                refreshed.account_reply.error_message
                if refreshed.account_reply is not None
                else None
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=error_detail or "Failed to send reply to Instagram.",
            )
        return refreshed

    @app.patch("/api/comments/{comment_id}", response_model=CommentResponse, tags=["comments"])
    async def update_comment(
        comment_id: str,
        payload: CommentUpdate,
        request: Request,
        x_account_password: str | None = Header(default=None, alias="X-Account-Password"),
        session: AsyncSession = Depends(get_session),
    ) -> CommentResponse:
        stmt = (
            select(IgComment)
            .options(selectinload(IgComment.replies), selectinload(IgComment.post), selectinload(IgComment.account))
            .where(IgComment.id == comment_id)
        )
        comment = (await session.execute(stmt)).scalar_one_or_none()
        if comment is None:
            raise HTTPException(status_code=404, detail="Comment not found")
        account = comment.account
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        _require_local_password(account, x_account_password)
        comment.is_read = payload.is_read
        await session.commit()
        refreshed = await _load_comment_response(session, comment.id)
        if refreshed is None:
            raise HTTPException(status_code=404, detail="Comment not found")
        audit_logger.info(
            "COMMENT_UPDATED comment_id=%s is_read=%s account=%s",
            comment.id,
            payload.is_read,
            account.handle,
        )
        return refreshed

    @app.get(
        "/api/dev/instagram/posts",
        response_model=list[DevInstagramPostResponse],
        tags=["dev"],
    )
    async def list_dev_instagram_posts(
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> list[DevInstagramPostResponse]:
        _require_dev_mode(request)
        posts = list(
            (
                await session.execute(
                    select(ScheduledPost)
                    .options(selectinload(ScheduledPost.account), selectinload(ScheduledPost.media_asset))
                    .where(
                        ScheduledPost.status == PostStatus.PUBLISHED.value,
                        ScheduledPost.ig_media_id.is_not(None),
                    )
                    .order_by(ScheduledPost.updated_at.desc())
                )
            )
            .scalars()
            .all()
        )
        if not posts:
            return []
        post_ids = [post.id for post in posts]
        roots = list(
            (
                await session.execute(
                    select(IgComment)
                    .options(
                        selectinload(IgComment.replies),
                        selectinload(IgComment.post),
                        selectinload(IgComment.account),
                    )
                    .where(
                        IgComment.post_id.in_(post_ids),
                        IgComment.parent_ig_comment_id.is_(None),
                    )
                    .order_by(func.coalesce(IgComment.ig_created_at, IgComment.fetched_at).desc())
                )
            )
            .scalars()
            .all()
        )
        nested_map = await _load_nested_comments(session, roots)
        roots_by_post: dict[str, list[IgComment]] = {}
        for root in roots:
            if root.account is not None and is_own_author(root, root.account):
                continue
            if root.post_id:
                roots_by_post.setdefault(root.post_id, []).append(root)

        response: list[DevInstagramPostResponse] = []
        for post in posts:
            account = post.account
            comments = [
                _serialize_comment(root, nested_map.get(root.ig_comment_id, []))
                for root in roots_by_post.get(post.id, [])
            ]
            response.append(
                DevInstagramPostResponse(
                    id=post.id,
                    account_id=post.account_id,
                    account_handle=account.handle if account else "",
                    caption=post.caption,
                    media_asset_id=post.media_asset_id,
                    ig_media_id=post.ig_media_id or "",
                    published_at=post.updated_at,
                    auto_reply_mode=AutoReplyMode(post.auto_reply_mode),
                    auto_reply_keywords=post.auto_reply_keywords,
                    auto_reply_message=post.auto_reply_message,
                    comments=comments,
                )
            )
        return response

    @app.post(
        "/api/dev/instagram/posts/{post_id}/comments",
        response_model=CommentResponse,
        status_code=status.HTTP_201_CREATED,
        tags=["dev"],
    )
    async def add_dev_instagram_comment(
        post_id: str,
        payload: DevInstagramCommentCreate,
        request: Request,
        session: AsyncSession = Depends(get_session),
    ) -> CommentResponse:
        _require_dev_mode(request)
        post = await session.get(ScheduledPost, post_id)
        if (
            post is None
            or post.status != PostStatus.PUBLISHED.value
            or not post.ig_media_id
        ):
            raise HTTPException(status_code=404, detail="Published dev post not found")
        now = utcnow()
        ig_comment_id = f"dev_ig_comment_{new_uuid().replace('-', '')[:16]}"
        author_ig_user_id = f"dev_ext_{new_uuid().replace('-', '')[:12]}"
        comment = IgComment(
            id=new_uuid(),
            account_id=post.account_id,
            post_id=post.id,
            ig_media_id=post.ig_media_id,
            ig_comment_id=ig_comment_id,
            parent_ig_comment_id=None,
            author_username=payload.author_username,
            author_ig_user_id=author_ig_user_id,
            text=payload.text,
            like_count=0,
            ig_created_at=now,
            fetched_at=now,
            is_read=False,
            source="dev_instagram",
            raw_payload=json.dumps(
                {
                    "id": ig_comment_id,
                    "text": payload.text,
                    "username": payload.author_username,
                    "from": {"id": author_ig_user_id, "username": payload.author_username},
                    "timestamp": now.isoformat(),
                    "dev": True,
                }
            ),
        )
        session.add(comment)
        await session.commit()
        refreshed = await _load_comment_response(session, comment.id)
        if refreshed is None:
            raise HTTPException(status_code=404, detail="Comment not found")
        audit_logger.info(
            "DEV_IG_COMMENT_ADDED post_id=%s comment_id=%s author=%s",
            post_id,
            ig_comment_id,
            payload.author_username,
        )
        return refreshed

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
