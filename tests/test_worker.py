import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import create_db_engine, create_session_maker, run_migrations
from app.models import MediaAsset, PostStatus, PublishAttempt, ScheduledPost, SocialAccount
from app.publishers.base import (
    ContainerResult,
    ContainerStatus,
    Publisher,
    PublishResult,
    TerminalPublishError,
    TransientPublishError,
)
from app.publishers.graph_api import GraphApiPublisher
from app.security import TokenCipher, generate_fernet_key
from app.worker import run_once, try_claim_post


async def _seed_post(
    session_maker,
    *,
    status: str = PostStatus.SCHEDULED.value,
    scheduled_at: datetime | None = None,
    ig_container_id: str | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    async with session_maker() as session:
        account = SocialAccount(handle="@example_account", ig_user_id="1784140000")
        media = MediaAsset(
            filename="sample.jpg",
            storage_key=f"sample_{now.timestamp()}.jpg",
            public_url="https://example.com/media/sample.jpg",
            mime_type="image/jpeg",
            size_bytes=1234,
            width=1080,
            height=1080,
        )
        session.add_all([account, media])
        await session.flush()
        post = ScheduledPost(
            account_id=account.id,
            media_asset_id=media.id,
            caption="Test caption",
            scheduled_at=scheduled_at or (now - timedelta(seconds=10)),
            user_timezone="UTC",
            status=status,
            ig_container_id=ig_container_id,
        )
        session.add(post)
        await session.commit()
        return post.id


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        media_dir=tmp_path / "data" / "media",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'worker.db').as_posix()}",
        fernet_key=generate_fernet_key(),
        worker_max_retries=3,
        worker_base_backoff_seconds=30,
    )


class _SpyPublisher(Publisher):
    publisher_type = "spy"

    def __init__(self, *, fail_error: Exception | None = None) -> None:
        self.fail_error = fail_error
        self.create_calls = 0
        self.status_calls = 0
        self.publish_calls = 0

    async def create_container(self, *, ig_user_id, access_token, image_url, caption) -> ContainerResult:
        self.create_calls += 1
        if self.fail_error is not None:
            raise self.fail_error
        return ContainerResult(container_id="spy_c_1", raw_payload={"id": "spy_c_1"})

    async def check_container_status(self, *, container_id, access_token) -> ContainerStatus:
        self.status_calls += 1
        return ContainerStatus(status_code="FINISHED", raw_payload={"status_code": "FINISHED"})

    async def publish_container(self, *, ig_user_id, access_token, creation_id) -> PublishResult:
        self.publish_calls += 1
        return PublishResult(media_id="spy_m_1", raw_payload={"id": "spy_m_1"})


@pytest.mark.asyncio
async def test_atomic_claim_prevents_double_claim(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    try:
        post_id = await _seed_post(session_maker)
        now = datetime.now(timezone.utc)
        results = await asyncio.gather(
            try_claim_post(session_maker, post_id, now),
            try_claim_post(session_maker, post_id, now),
        )
        assert sorted(results) == [False, True]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_publishes_mock_post_and_records_attempts(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    try:
        post_id = await _seed_post(session_maker)
        count = await run_once(
            session_maker,
            publisher=GraphApiPublisher(mock_publish=True),
            cipher=cipher,
            settings=settings,
        )
        assert count == 1
        async with session_maker() as session:
            post = await session.get(ScheduledPost, post_id)
            attempts = (
                await session.execute(select(PublishAttempt).where(PublishAttempt.post_id == post_id))
            ).scalars().all()
        assert post.status == PostStatus.PUBLISHED.value
        assert post.ig_container_id.startswith("mock_container_")
        assert post.ig_media_id.startswith("mock_media_")
        assert len(attempts) == 1
        assert attempts[0].status == PostStatus.PUBLISHED.value
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_idempotency_reuses_existing_container_id(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    spy = _SpyPublisher()
    try:
        post_id = await _seed_post(session_maker, ig_container_id="existing_c")
        count = await run_once(session_maker, publisher=spy, cipher=cipher, settings=settings)
        assert count == 1
        assert spy.create_calls == 0
        assert spy.status_calls == 1
        assert spy.publish_calls == 1
        async with session_maker() as session:
            post = await session.get(ScheduledPost, post_id)
        assert post.status == PostStatus.PUBLISHED.value
        assert post.ig_media_id == "spy_m_1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_transient_errors_backoff_and_become_terminal_after_3_attempts(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    spy = _SpyPublisher(fail_error=TransientPublishError("temporary 503"))
    try:
        post_id = await _seed_post(session_maker)
        t0 = datetime.now(timezone.utc)

        # Attempt 1
        await run_once(session_maker, publisher=spy, cipher=cipher, settings=settings, now=t0)
        async with session_maker() as session:
            p1 = await session.get(ScheduledPost, post_id)
        assert p1.status == PostStatus.FAILED_RETRYABLE.value
        assert p1.retry_count == 1
        b1 = (p1.next_retry_at.replace(tzinfo=timezone.utc) - t0).total_seconds()
        assert b1 == pytest.approx(30, abs=1)

        # Attempt 2
        t1 = t0 + timedelta(seconds=31)
        await run_once(session_maker, publisher=spy, cipher=cipher, settings=settings, now=t1)
        async with session_maker() as session:
            p2 = await session.get(ScheduledPost, post_id)
        assert p2.status == PostStatus.FAILED_RETRYABLE.value
        assert p2.retry_count == 2
        b2 = (p2.next_retry_at.replace(tzinfo=timezone.utc) - t1).total_seconds()
        assert b2 == pytest.approx(60, abs=1)

        # Attempt 3 -> terminal
        t2 = t1 + timedelta(seconds=61)
        await run_once(session_maker, publisher=spy, cipher=cipher, settings=settings, now=t2)
        async with session_maker() as session:
            p3 = await session.get(ScheduledPost, post_id)
        assert p3.status == PostStatus.FAILED_TERMINAL.value
        assert p3.retry_count == 3
        assert p3.next_retry_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_terminal_error_immediately_marks_failed_terminal(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    spy = _SpyPublisher(fail_error=TerminalPublishError("invalid token"))
    try:
        post_id = await _seed_post(session_maker)
        await run_once(session_maker, publisher=spy, cipher=cipher, settings=settings)
        async with session_maker() as session:
            post = await session.get(ScheduledPost, post_id)
        assert post.status == PostStatus.FAILED_TERMINAL.value
        assert post.retry_count == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_post_is_never_claimed_or_published(tmp_path: Path):
    settings = _make_settings(tmp_path)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    try:
        post_id = await _seed_post(session_maker, status=PostStatus.CANCELLED.value)
        count = await run_once(
            session_maker,
            publisher=GraphApiPublisher(mock_publish=True),
            cipher=cipher,
            settings=settings,
        )
        assert count == 0
        async with session_maker() as session:
            post = await session.get(ScheduledPost, post_id)
        assert post.status == PostStatus.CANCELLED.value
    finally:
        await engine.dispose()
