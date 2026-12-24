from datetime import datetime, timezone
from pathlib import Path
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db import create_db_engine, create_session_maker, run_migrations
from app.models import PostStatus, ScheduledPost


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
            tables = set(
                (await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table';"))).scalars().all()
            )
        assert journal.lower() == "wal"
        assert busy == 5000
        assert fks == 1
        assert {
            "social_accounts",
            "media_assets",
            "scheduled_posts",
            "publish_attempts",
            "ig_comments",
            "comment_replies",
        }.issubset(tables)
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
                scheduled_at=datetime.now(timezone.utc),
                user_timezone="UTC",
                status=PostStatus.SCHEDULED.value,
            )
            session.add(post)
            with pytest.raises(IntegrityError):
                await session.commit()
    finally:
        await engine.dispose()
