from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.comments import (
    compute_next_browser_scan_delay,
    sync_all_post_comments,
    sync_browser_post_comments,
    sync_post_comments,
    try_claim_browser_scan_slot,
)
from app.config import (
    BROWSER_COMMENT_SCAN_MIN_INTERVAL_SECONDS,
    Settings,
    ensure_data_dirs,
    get_log_file,
    get_settings,
)
from app.db import create_db_engine, create_session_maker, run_migrations
from app.logging_config import configure_file_logging
from app.models import AccountType, PostStatus, PublishAttempt, ScheduledPost, SocialAccount, utcnow
from app.oauth import (
    InstagramOAuthClient,
    OAuthError,
    compute_token_expiry,
    should_refresh_token,
)
from app.publishers.base import Publisher, TerminalPublishError, TransientPublishError
from app.publishers.browser import BrowserPublisher
from app.publishers.graph_api import GraphApiPublisher
from app.security import TokenCipher
from app.storage import LocalStorage, StorageProvider

logger = logging.getLogger(__name__)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compute_backoff_seconds(base_seconds: int, retry_count: int) -> int:
    return base_seconds * (2 ** max(0, retry_count - 1))


async def try_claim_post(
    session_maker: async_sessionmaker[AsyncSession],
    post_id: str,
    now: datetime,
) -> bool:
    """Atomically claim a single SCHEDULED or FAILED_RETRYABLE post using SQLite-safe UPDATE."""
    now_utc = _ensure_utc(now)
    async with session_maker() as session:
        result = await session.execute(
            update(ScheduledPost)
            .where(
                ScheduledPost.id == post_id,
                ScheduledPost.status.in_([PostStatus.SCHEDULED.value, PostStatus.FAILED_RETRYABLE.value]),
            )
            .values(status=PostStatus.PROCESSING_CONTAINER.value, updated_at=now_utc)
        )
        await session.commit()
        return result.rowcount == 1


async def claim_due_post_ids(
    session_maker: async_sessionmaker[AsyncSession],
    now: datetime,
) -> list[str]:
    """Select due candidate posts and atomically claim each one."""
    now_utc = _ensure_utc(now)
    async with session_maker() as session:
        stmt = (
            select(ScheduledPost.id)
            .where(
                or_(
                    and_(
                        ScheduledPost.status == PostStatus.SCHEDULED.value,
                        ScheduledPost.scheduled_at <= now_utc,
                    ),
                    and_(
                        ScheduledPost.status == PostStatus.FAILED_RETRYABLE.value,
                        ScheduledPost.next_retry_at.is_not(None),
                        ScheduledPost.next_retry_at <= now_utc,
                    ),
                )
            )
            .order_by(ScheduledPost.scheduled_at.asc())
        )
        candidate_ids = list((await session.execute(stmt)).scalars().all())

    claimed: list[str] = []
    for post_id in candidate_ids:
        if await try_claim_post(session_maker, post_id, now_utc):
            claimed.append(post_id)
    return claimed


async def _record_attempt(
    session: AsyncSession,
    *,
    post_id: str,
    attempt_number: int,
    publisher_type: str,
    status: str,
    payload: dict,
    now_utc: datetime,
) -> None:
    session.add(
        PublishAttempt(
            post_id=post_id,
            attempt_number=attempt_number,
            publisher_type=publisher_type,
            status=status,
            response_payload=json.dumps(payload, default=str),
            created_at=now_utc,
        )
    )


async def process_claimed_post(
    session_maker: async_sessionmaker[AsyncSession],
    post_id: str,
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    settings: Settings,
    browser_publisher: BrowserPublisher | None = None,
    storage: StorageProvider | None = None,
    now: datetime | None = None,
    container_poll_delay: float = 0.0,
) -> None:
    """Execute the container -> poll -> publish flow for an already-claimed post."""
    now_utc = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.account), selectinload(ScheduledPost.media_asset))
            .where(ScheduledPost.id == post_id)
        )
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post is None or post.status == PostStatus.CANCELLED.value:
            return

        attempt_number = post.retry_count + 1
        account_type = post.account.account_type
        account_handle = post.account.handle
        ig_user_id = post.account.ig_user_id or ""
        access_token = cipher.decrypt(post.account.encrypted_access_token)
        is_browser = account_type == AccountType.PERSONAL_BROWSER.value
        active_publisher: Publisher = (
            (browser_publisher or BrowserPublisher(dev_mode=settings.dev_mode))
            if is_browser
            else publisher
        )
        local_media_path: str | None = None
        if is_browser:
            media_storage = storage or LocalStorage(settings.media_dir)
            local_media_path = str(media_storage.get_path(post.media_asset.storage_key))
            image_url = local_media_path
        else:
            image_url = post.media_asset.public_url or (
                f"{settings.public_base_url.rstrip('/')}/api/media/{post.media_asset.id}/file"
            )
        caption = post.caption
        existing_container_id = post.ig_container_id

    try:
        # Step 1: Create container (idempotent: skip if ig_container_id already saved)
        container_id = existing_container_id
        container_payload: dict = {"id": container_id, "reused": True}
        if not container_id:
            container = await active_publisher.create_container(
                ig_user_id=ig_user_id,
                access_token=access_token,
                image_url=image_url,
                caption=caption,
            )
            container_id = container.container_id
            container_payload = container.raw_payload
            async with session_maker() as session:
                await session.execute(
                    update(ScheduledPost)
                    .where(ScheduledPost.id == post_id)
                    .values(ig_container_id=container_id, updated_at=utcnow())
                )
                await session.commit()

        # Step 2: Poll container status until FINISHED
        status_result = None
        for poll_idx in range(5):
            status_result = await active_publisher.check_container_status(
                container_id=container_id,
                access_token=access_token,
            )
            if status_result.status_code == "FINISHED":
                break
            if poll_idx < 4 and container_poll_delay > 0:
                await asyncio.sleep(container_poll_delay)
        if status_result is None or status_result.status_code != "FINISHED":
            raise TransientPublishError(
                f"Container {container_id} still processing after polling.",
                payload=status_result.raw_payload if status_result else None,
            )

        async with session_maker() as session:
            await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .values(status=PostStatus.CONTAINER_READY.value, updated_at=utcnow())
            )
            await session.commit()

        # Step 3: Publish container
        async with session_maker() as session:
            await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .values(status=PostStatus.PUBLISHING.value, updated_at=utcnow())
            )
            await session.commit()

        if isinstance(active_publisher, BrowserPublisher):
            published = await active_publisher.publish_container(
                ig_user_id=ig_user_id,
                access_token=access_token,
                creation_id=container_id,
                local_media_path=local_media_path,
                caption=caption,
                account_handle=account_handle,
            )
        else:
            published = await active_publisher.publish_container(
                ig_user_id=ig_user_id,
                access_token=access_token,
                creation_id=container_id,
            )

        finished_at = _ensure_utc(now or utcnow())
        async with session_maker() as session:
            await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .values(
                    status=PostStatus.PUBLISHED.value,
                    ig_media_id=published.media_id,
                    last_error=None,
                    next_retry_at=None,
                    updated_at=finished_at,
                )
            )
            await _record_attempt(
                session,
                post_id=post_id,
                attempt_number=attempt_number,
                publisher_type=active_publisher.publisher_type,
                status=PostStatus.PUBLISHED.value,
                payload={
                    "container": container_payload,
                    "status": status_result.raw_payload,
                    "publish": published.raw_payload,
                },
                now_utc=finished_at,
            )
            await session.commit()
        logger.info(
            "PUBLISHED post_id=%s ig_user_id=%s attempt=%d publisher=%s ig_media_id=%s",
            post_id,
            ig_user_id,
            attempt_number,
            active_publisher.publisher_type,
            published.media_id,
        )
        try:
            await sync_post_comments(
                session_maker,
                post_id,
                publisher=active_publisher,
                cipher=cipher,
                now=finished_at,
            )
        except Exception:
            logger.exception("Initial comment sync failed after publishing post %s", post_id)

    except TransientPublishError as exc:
        new_retry_count = attempt_number
        if new_retry_count >= settings.worker_max_retries:
            new_status = PostStatus.FAILED_TERMINAL.value
            next_retry_at = None
        else:
            new_status = PostStatus.FAILED_RETRYABLE.value
            backoff = _compute_backoff_seconds(settings.worker_base_backoff_seconds, new_retry_count)
            next_retry_at = now_utc + timedelta(seconds=backoff)

        logger.warning(
            "PUBLISH_FAILURE post_id=%s attempt=%d status=%s retry_at=%s error=%s",
            post_id,
            new_retry_count,
            new_status,
            next_retry_at.isoformat() if next_retry_at else "none",
            exc,
        )

        async with session_maker() as session:
            await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .values(
                    status=new_status,
                    retry_count=new_retry_count,
                    next_retry_at=next_retry_at,
                    last_error=str(exc),
                    updated_at=now_utc,
                )
            )
            await _record_attempt(
                session,
                post_id=post_id,
                attempt_number=new_retry_count,
                publisher_type=active_publisher.publisher_type,
                status=new_status,
                payload={"error": str(exc), "details": exc.payload},
                now_utc=now_utc,
            )
            await session.commit()

    except TerminalPublishError as exc:
        async with session_maker() as session:
            await session.execute(
                update(ScheduledPost)
                .where(ScheduledPost.id == post_id)
                .values(
                    status=PostStatus.FAILED_TERMINAL.value,
                    retry_count=attempt_number,
                    next_retry_at=None,
                    last_error=str(exc),
                    updated_at=now_utc,
                )
            )
            await _record_attempt(
                session,
                post_id=post_id,
                attempt_number=attempt_number,
                publisher_type=active_publisher.publisher_type,
                status=PostStatus.FAILED_TERMINAL.value,
                payload={"error": str(exc), "details": exc.payload},
                now_utc=now_utc,
            )
            await session.commit()


async def run_once(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    settings: Settings,
    browser_publisher: BrowserPublisher | None = None,
    storage: StorageProvider | None = None,
    now: datetime | None = None,
) -> int:
    """Claim and process all currently due posts once."""
    current = _ensure_utc(now or utcnow())
    claimed_ids = await claim_due_post_ids(session_maker, current)
    for post_id in claimed_ids:
        await process_claimed_post(
            session_maker,
            post_id,
            publisher=publisher,
            cipher=cipher,
            settings=settings,
            browser_publisher=browser_publisher,
            storage=storage,
            now=current,
        )
    return len(claimed_ids)


async def refresh_expiring_tokens(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    oauth_client: InstagramOAuthClient,
    cipher: TokenCipher,
    settings: Settings,
    now: datetime | None = None,
) -> int:
    """Refresh long-lived tokens for accounts with auto_renew_token enabled."""
    current = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        accounts = list(
            (
                await session.execute(
                    select(SocialAccount).where(
                        SocialAccount.account_type == AccountType.PROFESSIONAL_API.value,
                        SocialAccount.auto_renew_token.is_(True),
                        SocialAccount.encrypted_access_token.is_not(None),
                        SocialAccount.token_expires_at.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )

    refreshed_count = 0
    for account in accounts:
        if not should_refresh_token(
            account.token_expires_at,
            now=current,
            token_validity_days=account.token_validity_days,
            refresh_window_days=settings.token_refresh_window_days,
        ):
            continue
        try:
            current_token = cipher.decrypt(account.encrypted_access_token)
            if not current_token:
                continue
            token_result = await oauth_client.refresh_long_lived_token(current_token)
            new_encrypted = cipher.encrypt(token_result.access_token)
            new_expiry = compute_token_expiry(
                current,
                requested_days=account.token_validity_days,
                provider_expires_in_seconds=token_result.expires_in_seconds,
            )
            async with session_maker() as session:
                await session.execute(
                    update(SocialAccount)
                    .where(SocialAccount.id == account.id)
                    .values(
                        encrypted_access_token=new_encrypted,
                        token_expires_at=new_expiry,
                    )
                )
                await session.commit()
            refreshed_count += 1
        except (OAuthError, ValueError):
            logger.exception("Failed to auto-renew token for account %s", account.id)
    return refreshed_count


async def run_worker_loop(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    settings: Settings,
    stop_event: asyncio.Event,
    oauth_client: InstagramOAuthClient | None = None,
    app_state: object | None = None,
) -> None:
    """Continuously poll for due posts and expiring tokens until `stop_event` is set."""
    interval = max(1, settings.worker_poll_interval_seconds)
    comment_interval = max(1, settings.comment_sync_interval_seconds)
    last_comment_sync: datetime | None = None
    logger.info(
        "PostCue worker started (poll interval=%ss, comment sync interval=%ss, browser_scan=%s, dev=%s)",
        interval,
        comment_interval,
        settings.browser_comment_scan_enabled,
        settings.dev_mode,
    )
    while not stop_event.is_set():
        active_session_maker = getattr(app_state, "session_maker", session_maker) if app_state else session_maker
        active_publisher = getattr(app_state, "publisher", publisher) if app_state else publisher
        active_browser = getattr(app_state, "browser_publisher", None) if app_state else None
        active_storage = getattr(app_state, "storage", None) if app_state else None
        active_oauth = getattr(app_state, "oauth_client", oauth_client) if app_state else (oauth_client or InstagramOAuthClient(settings))
        try:
            refreshed = await refresh_expiring_tokens(
                active_session_maker,
                oauth_client=active_oauth,
                cipher=cipher,
                settings=settings,
            )
            if refreshed:
                logger.info("Auto-renewed %d Instagram access token(s)", refreshed)
            count = await run_once(
                active_session_maker,
                publisher=active_publisher,
                browser_publisher=active_browser,
                storage=active_storage,
                cipher=cipher,
                settings=settings,
            )
            if count:
                logger.info("Processed %d due post(s)", count)
            now_cycle = utcnow()
            if last_comment_sync is None or (now_cycle - last_comment_sync).total_seconds() >= comment_interval:
                last_comment_sync = now_cycle
                summary = await sync_all_post_comments(
                    active_session_maker,
                    publisher=active_publisher,
                    cipher=cipher,
                    settings=settings,
                    now=now_cycle,
                )
                if summary.get("new_comments") or summary.get("auto_replies_sent"):
                    logger.info(
                        "Comment sync: new=%s auto_replies=%s synced_posts=%s",
                        summary.get("new_comments", 0),
                        summary.get("auto_replies_sent", 0),
                        summary.get("synced_posts", 0),
                    )
            if settings.browser_comment_scan_enabled and active_browser is not None:
                claimed, scan_schedule = await try_claim_browser_scan_slot(
                    active_session_maker,
                    interval_seconds=settings.browser_comment_scan_interval_seconds,
                    jitter_min_seconds=settings.browser_comment_scan_jitter_min_seconds,
                    jitter_max_seconds=settings.browser_comment_scan_jitter_max_seconds,
                    scope="auto",
                    now=now_cycle,
                    initialize_if_missing=True,
                )
                if claimed:
                    b_summary = await sync_browser_post_comments(
                        active_session_maker,
                        browser_publisher=active_browser,
                        cipher=cipher,
                        now=now_cycle,
                    )
                    logger.info(
                        "Browser comment scan: scanned=%s new=%s skipped=%s errors=%s next_in=%ss",
                        b_summary["scanned_posts"],
                        b_summary["new_comments"],
                        b_summary["skipped_posts"],
                        b_summary["errors"],
                        scan_schedule["delay_seconds"],
                    )
                elif scan_schedule.get("delay_seconds"):
                    logger.info(
                        "Browser comment scan enabled; next run persisted in DB for %ss from now",
                        scan_schedule["delay_seconds"],
                    )
        except Exception:
            logger.exception("Unhandled error in worker poll cycle")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
    logger.info("PostCue worker stopped")


async def _run_standalone() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    cipher = TokenCipher(settings.fernet_key)
    ensure_data_dirs(settings)
    configure_file_logging(get_log_file(settings))
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    publisher = GraphApiPublisher(
        dev_mode=settings.dev_mode,
        api_version=settings.ig_graph_api_version,
        base_url=settings.ig_graph_api_base_url,
    )
    stop_event = asyncio.Event()
    try:
        await run_worker_loop(
            session_maker,
            publisher=publisher,
            cipher=cipher,
            settings=settings,
            stop_event=stop_event,
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(_run_standalone())
    except KeyboardInterrupt:
        pass
