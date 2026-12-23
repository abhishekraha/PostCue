from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode
from typing import AsyncGenerator

import uvicorn
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings, ensure_data_dirs, get_settings
from app.db import check_db_health, create_db_engine, create_session_maker, run_migrations
from app.models import MediaAsset, PostStatus, ScheduledPost, SocialAccount, new_uuid, utcnow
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
    HealthResponse,
    MediaAssetResponse,
    PostCreate,
    PostDetailResponse,
    PostResponse,
    PostUpdate,
    local_to_utc,
)
from app.security import TokenCipher
from app.storage import LocalStorage, StorageProvider
from app.worker import run_worker_loop

STATIC_DIR = Path(__file__).resolve().parent / "static"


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


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Fail fast if FERNET_KEY is missing or invalid (prints keygen & setup instructions)
        cipher = TokenCipher(app_settings.fernet_key)
        ensure_data_dirs(app_settings)
        run_migrations(app_settings.database_url)

        engine = create_db_engine(app_settings.database_url)
        session_maker = create_session_maker(engine)
        storage = LocalStorage(app_settings.media_dir)
        publisher = GraphApiPublisher(
            mock_publish=app_settings.mock_publish,
            api_version=app_settings.ig_graph_api_version,
            base_url=app_settings.ig_graph_api_base_url,
        )
        oauth_client = InstagramOAuthClient(app_settings)

        app.state.settings = app_settings
        app.state.cipher = cipher
        app.state.engine = engine
        app.state.session_maker = session_maker
        app.state.storage = storage
        app.state.publisher = publisher
        app.state.oauth_client = oauth_client

        stop_event = asyncio.Event()
        worker_task: asyncio.Task | None = None
        if app_settings.enable_embedded_worker:
            worker_task = asyncio.create_task(
                run_worker_loop(
                    session_maker,
                    publisher=publisher,
                    cipher=cipher,
                    settings=app_settings,
                    stop_event=stop_event,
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
            await engine.dispose()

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

    @app.get("/", include_in_schema=False)
    async def serve_ui():
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="UI not found")
        return FileResponse(index_path, media_type="text/html")

    @app.get("/api/health", response_model=HealthResponse, tags=["health"])
    async def health(
        session: AsyncSession = Depends(get_session),
        cfg: Settings = Depends(get_settings_dep),
    ) -> HealthResponse:
        db_ok = await check_db_health(session)
        return HealthResponse(status="ok" if db_ok else "error", db_ok=db_ok, mock_publish=cfg.mock_publish)

    @app.get("/api/accounts", response_model=list[AccountResponse], tags=["accounts"])
    async def list_accounts(session: AsyncSession = Depends(get_session)) -> list[SocialAccount]:
        result = await session.execute(select(SocialAccount).order_by(SocialAccount.created_at.desc()))
        return list(result.scalars().all())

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
    ) -> SocialAccount:
        encrypted = cipher.encrypt(payload.access_token) if payload.access_token else None
        account = SocialAccount(
            handle=payload.handle.strip(),
            account_type=payload.account_type.value,
            ig_user_id=payload.ig_user_id.strip() if payload.ig_user_id else None,
            encrypted_access_token=encrypted,
            token_expires_at=payload.token_expires_at,
            token_validity_days=payload.token_validity_days,
            auto_renew_token=payload.auto_renew_token,
        )
        session.add(account)
        await session.commit()
        await session.refresh(account)
        return account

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
        qs = urlencode({"oauth": "success", "handle": handle})
        return RedirectResponse(url=f"/?{qs}", status_code=status.HTTP_302_FOUND)

    @app.patch("/api/accounts/{account_id}", response_model=AccountResponse, tags=["accounts"])
    async def update_account(
        account_id: str,
        payload: AccountUpdate,
        session: AsyncSession = Depends(get_session),
    ) -> SocialAccount:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        if payload.token_validity_days is not None:
            account.token_validity_days = payload.token_validity_days
        if payload.auto_renew_token is not None:
            account.auto_renew_token = payload.auto_renew_token
        await session.commit()
        await session.refresh(account)
        return account

    @app.delete("/api/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["accounts"])
    async def delete_account(
        account_id: str,
        session: AsyncSession = Depends(get_session),
    ) -> Response:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        try:
            await session.delete(account)
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete account with existing scheduled or historical posts.",
            )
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
        if content_type not in {"image/jpeg", "image/jpg"}:
            raise HTTPException(status_code=400, detail="Only JPEG uploads (image/jpeg) are supported.")

        data = await file.read(cfg.max_upload_bytes + 1)
        if len(data) > cfg.max_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum size of {cfg.max_upload_bytes} bytes.",
            )

        try:
            with Image.open(BytesIO(data)) as img:
                if img.format != "JPEG":
                    raise HTTPException(status_code=400, detail="Uploaded file is not a valid JPEG image.")
                width, height = img.size
        except (UnidentifiedImageError, OSError):
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid JPEG image.")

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
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        account = await session.get(SocialAccount, payload.account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        media = await session.get(MediaAsset, payload.media_asset_id)
        if media is None:
            raise HTTPException(status_code=404, detail="Media asset not found")

        scheduled_utc = local_to_utc(payload.scheduled_at, payload.user_timezone)
        post = ScheduledPost(
            account_id=payload.account_id,
            media_asset_id=payload.media_asset_id,
            caption=payload.caption,
            scheduled_at=scheduled_utc,
            user_timezone=payload.user_timezone,
            status=PostStatus.SCHEDULED.value,
        )
        session.add(post)
        await session.commit()
        await session.refresh(post)
        return post

    @app.patch("/api/posts/{post_id}", response_model=PostResponse, tags=["posts"])
    async def update_post(
        post_id: str,
        payload: PostUpdate,
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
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
        post.updated_at = utcnow()
        await session.commit()
        await session.refresh(post)
        return post

    @app.post("/api/posts/{post_id}/cancel", response_model=PostResponse, tags=["posts"])
    async def cancel_post(
        post_id: str,
        session: AsyncSession = Depends(get_session),
    ) -> ScheduledPost:
        post = await session.get(ScheduledPost, post_id)
        if post is None:
            raise HTTPException(status_code=404, detail="Post not found")
        if post.status != PostStatus.SCHEDULED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Only SCHEDULED posts can be cancelled (current status: {post.status}).",
            )
        post.status = PostStatus.CANCELLED.value
        post.updated_at = utcnow()
        await session.commit()
        await session.refresh(post)
        return post

    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
