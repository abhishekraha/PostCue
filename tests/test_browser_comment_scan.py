import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.comments import (
    compute_next_browser_scan_delay,
    get_browser_scan_schedule,
    sync_browser_post_comments,
    try_claim_browser_scan_slot,
)
from app.config import BROWSER_COMMENT_SCAN_MIN_INTERVAL_SECONDS, Settings
from app.db import create_db_engine, create_session_maker, run_migrations
from app.models import AccountType, IgComment, MediaAsset, PostStatus, PublishAttempt, ScheduledPost, SocialAccount
from app.publishers.base import TerminalPublishError
from app.publishers.browser import BrowserPublisher, make_browser_comment_id
from app.security import TokenCipher, generate_fernet_key
from app.worker import compute_next_browser_scan_delay
from sqlalchemy import select


def test_browser_comment_scan_defaults_and_floor():
    cfg = Settings(fernet_key="x" * 44)
    assert cfg.browser_comment_scan_enabled is False
    assert cfg.browser_comment_scan_interval_seconds == 3600
    assert BROWSER_COMMENT_SCAN_MIN_INTERVAL_SECONDS == 3600
    assert 180 < cfg.browser_comment_scan_jitter_min_seconds <= cfg.browser_comment_scan_jitter_max_seconds <= 1800


def test_compute_next_browser_scan_delay_enforces_floor_and_jitter():
    delay_plus_min = compute_next_browser_scan_delay(120, rng=lambda a, b: a, sign_rng=lambda: 1)
    delay_plus_max = compute_next_browser_scan_delay(3600, rng=lambda a, b: b, sign_rng=lambda: 1)
    delay_minus_min = compute_next_browser_scan_delay(3600, rng=lambda a, b: a, sign_rng=lambda: -1)
    delay_minus_max = compute_next_browser_scan_delay(3600, rng=lambda a, b: b, sign_rng=lambda: -1)
    assert delay_plus_min == 3600 + 181
    assert delay_plus_max == 3600 + 1500
    assert delay_minus_min == 3600 - 181
    assert delay_minus_max == 3600 - 1500
    assert compute_next_browser_scan_delay(7200, rng=lambda a, b: 600, sign_rng=lambda: 1) == 7800
    assert compute_next_browser_scan_delay(7200, rng=lambda a, b: 600, sign_rng=lambda: -1) == 6600


def test_make_browser_comment_id_is_deterministic_and_unique():
    a = make_browser_comment_id("p1", "alice", "Nice photo!", "2026-12-24T10:00:00Z")
    b = make_browser_comment_id("p1", "Alice", "Nice photo!", "2026-12-24T10:00:00Z")
    c = make_browser_comment_id("p1", "alice", "Different comment", "2026-12-24T10:00:00Z")
    assert a == b
    assert a.startswith("br_")
    assert a != c


@pytest.mark.asyncio
async def test_browser_list_comments_skips_in_dev_mode():
    pub = BrowserPublisher(dev_mode=True)
    assert await pub.list_comments(ig_post_url="https://www.instagram.com/p/ABC/", access_token=None, post_id="p1") == []


@pytest.mark.asyncio
async def test_sync_browser_post_comments_deduplicates_skips_and_aborts_on_checkpoint(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{(data_dir / 'scan.db').as_posix()}"
    run_migrations(db_url)
    engine = create_db_engine(db_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(generate_fernet_key())
    now = datetime.now(timezone.utc)

    sample_state = json.dumps(
        {
            "cookies": [
                {"name": "sessionid", "value": "fake_sess", "domain": ".instagram.com", "path": "/"},
                {"name": "ds_user_id", "value": "12345", "domain": ".instagram.com", "path": "/"},
            ],
            "origins": [],
        }
    )

    try:
        async with session_maker() as session:
            acc = SocialAccount(
                handle="@browser_user",
                account_type=AccountType.PERSONAL_BROWSER.value,
                ig_user_id="12345",
                encrypted_access_token=cipher.encrypt(sample_state),
                auto_renew_token=False,
            )
            media = MediaAsset(
                filename="pic.jpg",
                storage_key="pic.jpg",
                public_url=None,
                mime_type="image/jpeg",
                size_bytes=10,
                width=100,
                height=100,
            )
            session.add_all([acc, media])
            await session.flush()

            no_link_post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="No permalink",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="browser_media_abc123",
            )
            linked_post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Has permalink",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="ig_post_XYZ789",
            )
            linked_post_2 = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Second post",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="ig_post_SECOND",
            )
            session.add_all([no_link_post, linked_post, linked_post_2])
            await session.commit()
            linked_id = linked_post.id

        class _FakeBrowserPub:
            def __init__(self, fail_terminal: bool = False):
                self.calls = 0
                self.fail_terminal = fail_terminal

            async def list_comments(self, *, ig_post_url: str, access_token: str | None, post_id: str):
                self.calls += 1
                if self.fail_terminal:
                    raise TerminalPublishError("checkpoint")
                return [
                    {
                        "id": make_browser_comment_id(post_id, "viewer", "Great shot!", "2026-12-24T12:00:00Z"),
                        "username": "viewer",
                        "text": "Great shot!",
                        "timestamp": "2026-12-24T12:00:00Z",
                        "replies": [],
                    }
                ]

        fake = _FakeBrowserPub()
        first = await sync_browser_post_comments(session_maker, browser_publisher=fake, cipher=cipher, now=now)
        assert first == {"scanned_posts": 2, "new_comments": 2, "skipped_posts": 1, "errors": 0}

        # Re-scanning the same posts must NOT create duplicates.
        second = await sync_browser_post_comments(session_maker, browser_publisher=fake, cipher=cipher, now=now)
        assert second == {"scanned_posts": 2, "new_comments": 0, "skipped_posts": 1, "errors": 0}

        async with session_maker() as session:
            rows = (await session.execute(select(IgComment))).scalars().all()
            assert len(rows) == 2

        # On TerminalPublishError (login/checkpoint/CAPTCHA), must abort cycle immediately after first failure.
        failing = _FakeBrowserPub(fail_terminal=True)
        aborted = await sync_browser_post_comments(session_maker, browser_publisher=failing, cipher=cipher, now=now)
        assert failing.calls == 1
        assert aborted["errors"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_browser_comment_scan_settings_persist_in_db_and_enforce_floor(tmp_path: Path):
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app

    fernet_key = generate_fernet_key()
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'cfg.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=False,
        fernet_key=fernet_key,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            bad = await client.patch(
                "/api/settings",
                json={"browser_comment_scan_interval_seconds": 600},
            )
            assert bad.status_code == 422

            ok = await client.patch(
                "/api/settings",
                json={
                    "browser_comment_scan_enabled": True,
                    "browser_comment_scan_interval_seconds": 7200,
                    "browser_comment_scan_jitter_min_seconds": 240,
                    "browser_comment_scan_jitter_max_seconds": 1200,
                },
            )
            assert ok.status_code == 200
            body = ok.json()
            assert body["browser_comment_scan_enabled"] is True
            assert body["browser_comment_scan_interval_seconds"] == 7200
            assert body["browser_comment_scan_jitter_min_seconds"] == 240
            assert body["browser_comment_scan_jitter_max_seconds"] == 1200

    # Restart simulation: settings persist from SQLite app_settings without .env entries.
    app2 = create_app(
        Settings(
            data_dir=data_dir,
            media_dir=data_dir / "media",
            database_url=f"sqlite+aiosqlite:///{(data_dir / 'cfg.db').as_posix()}",
            enable_embedded_worker=False,
            dev_mode=False,
            fernet_key=fernet_key,
        )
    )
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            reloaded = (await client.get("/api/settings")).json()
            assert reloaded["browser_comment_scan_enabled"] is True
            assert reloaded["browser_comment_scan_interval_seconds"] == 7200
            assert reloaded["browser_comment_scan_jitter_min_seconds"] == 240
            assert reloaded["browser_comment_scan_jitter_max_seconds"] == 1200


@pytest.mark.asyncio
async def test_db_cooldown_tracks_auto_and_force_refresh_independently(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{(data_dir / 'cooldown.db').as_posix()}"
    run_migrations(db_url)
    engine = create_db_engine(db_url)
    session_maker = create_session_maker(engine)
    t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)

    try:
        # Auto refresh init reserves its own >= 1h + jitter slot.
        claimed_init, init_info = await try_claim_browser_scan_slot(
            session_maker,
            interval_seconds=120,
            jitter_min_seconds=181,
            jitter_max_seconds=300,
            scope="auto",
            now=t0,
            initialize_if_missing=True,
            rng=lambda a, b: a,
        )
        assert claimed_init is False
        assert init_info["delay_seconds"] in {3600 - 181, 3600 + 181}
        assert init_info["next_allowed_at"] == t0 + timedelta(seconds=init_info["delay_seconds"])

        # Simulate auto refresh actually running after its initial delay.
        t_auto = t0 + timedelta(seconds=init_info["delay_seconds"])
        claimed_auto, auto_info = await try_claim_browser_scan_slot(
            session_maker,
            interval_seconds=3600,
            jitter_min_seconds=181,
            jitter_max_seconds=300,
            scope="auto",
            now=t_auto,
            initialize_if_missing=True,
            rng=lambda a, b: b,
        )
        assert claimed_auto is True
        assert auto_info["last_run_at"] == t_auto

        # Even 5 minutes AFTER an auto refresh, manual FORCE refresh is still available!
        t_force = t_auto + timedelta(minutes=5)
        claimed_force, force_info = await try_claim_browser_scan_slot(
            session_maker,
            interval_seconds=3600,
            jitter_min_seconds=181,
            jitter_max_seconds=300,
            scope="force",
            now=t_force,
            initialize_if_missing=False,
            rng=lambda a, b: a,
        )
        assert claimed_force is True
        assert force_info["last_run_at"] == t_force

        # A second force refresh within the cooldown is strictly blocked.
        claimed_blocked, blocked_info = await try_claim_browser_scan_slot(
            session_maker,
            interval_seconds=3600,
            jitter_min_seconds=181,
            jitter_max_seconds=300,
            scope="force",
            now=t_force + timedelta(minutes=10),
            initialize_if_missing=False,
            rng=lambda a, b: a,
        )
        assert claimed_blocked is False
        assert blocked_info["cooldown_remaining_seconds"] == force_info["delay_seconds"] - 600

        # Auto schedule remains independent.
        auto_sched = await get_browser_scan_schedule(session_maker, scope="auto", now=t_force + timedelta(minutes=10))
        force_sched = await get_browser_scan_schedule(session_maker, scope="force", now=t_force + timedelta(minutes=10))
        assert auto_sched["last_run_at"] == t_auto
        assert force_sched["last_run_at"] == t_force
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_force_browser_scan_persists_cooldown_across_restart_and_enforces_password(tmp_path: Path):
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app

    fernet_key = generate_fernet_key()
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'force_live.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=False,
        fernet_key=fernet_key,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/accounts",
                json={
                    "handle": "@nonpro_user",
                    "account_type": "PERSONAL_BROWSER",
                    "local_password": "secret-password",
                },
            )
            assert created.status_code == 201

            # Missing consent must be rejected.
            no_consent = await client.post("/api/comments/browser-scan/force", json={})
            assert no_consent.status_code == 400

            # Missing local password must be rejected.
            unauth = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
            )
            assert unauth.status_code == 401

            # First force refresh succeeds and records the DB cooldown.
            first = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
                headers={"X-Account-Password": "secret-password"},
            )
            assert first.status_code == 200
            body = first.json()
            assert body["delay_seconds"] >= 3600 - 1500
            assert body["delay_seconds"] <= 3600 + 1500
            assert body["cooldown_remaining_seconds"] == body["delay_seconds"]

            # Immediate retry must fail with 429 even with accept_consequences=true.
            blocked = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
                headers={"X-Account-Password": "secret-password"},
            )
            assert blocked.status_code == 429
            assert int(blocked.headers["retry-after"]) >= 2000

    # Restart simulation: cooldown MUST survive app restart.
    app2 = create_app(
        Settings(
            data_dir=data_dir,
            media_dir=data_dir / "media",
            database_url=f"sqlite+aiosqlite:///{(data_dir / 'force_live.db').as_posix()}",
            enable_embedded_worker=False,
            dev_mode=False,
            fernet_key=fernet_key,
        )
    )
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            status_res = await client.get("/api/comments/browser-scan/status")
            assert status_res.status_code == 200
            st = status_res.json()
            assert st["can_force_refresh"] is False
            assert st["cooldown_remaining_seconds"] >= 2000

            still_blocked = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
                headers={"X-Account-Password": "secret-password"},
            )
            assert still_blocked.status_code == 429


@pytest.mark.asyncio
async def test_force_browser_scan_requires_dev_consent_checkbox_and_still_enforces_cooldown(tmp_path: Path):
    from httpx import ASGITransport, AsyncClient
    from app.main import create_app

    fernet_key = generate_fernet_key()
    data_dir = tmp_path / "data"
    settings = Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'force_dev.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=True,
        fernet_key=fernet_key,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            st = (await client.get("/api/comments/browser-scan/status")).json()
            assert st["dev_mode"] is True
            assert st["interval_seconds"] == 3600
            assert st["can_force_refresh"] is True

            # Without ticking the consent checkbox, must be rejected.
            no_consent = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": False},
            )
            assert no_consent.status_code == 400
            assert "i agree that i want to force refresh this" in no_consent.json()["detail"].lower()

            # With consent ticked, first force refresh succeeds.
            ok = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
            )
            assert ok.status_code == 200
            assert 3600 - 1500 <= ok.json()["cooldown_remaining_seconds"] <= 3600 + 1500

            # Second attempt is hard-blocked by the DB cooldown in dev mode too (no override).
            blocked = await client.post(
                "/api/comments/browser-scan/force",
                json={"accept_consequences": True},
            )
            assert blocked.status_code == 429


def test_ui_includes_force_browser_scan_controls_and_dev_consent_text():
    html = Path("app/static/index.html").read_text(encoding="utf-8")
    assert "Force Refresh Comments" in html
    assert 'id="force-refresh-modal"' in html
    assert 'id="force-refresh-agree"' in html
    assert 'id="force-refresh-confirm-btn"' in html
    assert "I agree that I want to force refresh this." in html
    assert "does not promote manual scanning of your comments" in html
    assert "only works once every hour" in html
    assert "comments-pro-only-note" not in html
    assert "/api/comments/browser-scan/force" in html
    assert "/api/comments/browser-scan/status" in html


@pytest.mark.asyncio
async def test_browser_reply_to_comment_dev_mode_and_delivery_routing(tmp_path: Path):
    from app.comments import deliver_comment_reply
    from app.models import CommentReply, CommentReplyStatus, CommentReplyTrigger
    from app.publishers.base import CommentReplyResult
    from app.publishers.graph_api import GraphApiPublisher

    dev_pub = BrowserPublisher(dev_mode=True)
    dev_res = await dev_pub.reply_to_comment(
        ig_post_url="https://www.instagram.com/p/ABC/",
        access_token=None,
        ig_comment_id="br_123",
        message="Thanks!",
        author_username="alice",
    )
    assert dev_res.reply_id.startswith("br_reply_dev_")

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{(data_dir / 'reply.db').as_posix()}"
    run_migrations(db_url)
    engine = create_db_engine(db_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(generate_fernet_key())
    now = datetime.now(timezone.utc)
    sample_state = json.dumps(
        {
            "cookies": [
                {"name": "sessionid", "value": "fake_sess", "domain": ".instagram.com", "path": "/"},
                {"name": "ds_user_id", "value": "12345", "domain": ".instagram.com", "path": "/"},
            ],
            "origins": [],
        }
    )

    try:
        async with session_maker() as session:
            acc = SocialAccount(
                handle="@browser_replier",
                account_type=AccountType.PERSONAL_BROWSER.value,
                ig_user_id="12345",
                encrypted_access_token=cipher.encrypt(sample_state),
                auto_renew_token=False,
            )
            media = MediaAsset(
                filename="pic.jpg",
                storage_key="pic.jpg",
                public_url=None,
                mime_type="image/jpeg",
                size_bytes=10,
                width=100,
                height=100,
            )
            session.add_all([acc, media])
            await session.flush()

            post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Post with permalink",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="ig_post_REPLY123",
            )
            session.add(post)
            await session.flush()

            comment = IgComment(
                post_id=post.id,
                account_id=acc.id,
                ig_comment_id="br_comment_1",
                author_username="visitor",
                text="Love this!",
                ig_created_at=now,
            )
            session.add(comment)
            await session.flush()

            reply = CommentReply(
                comment_id=comment.id,
                account_id=acc.id,
                trigger=CommentReplyTrigger.MANUAL.value,
                text="Thank you!",
                status=CommentReplyStatus.PENDING.value,
                created_at=now,
            )
            session.add(reply)
            await session.commit()
            reply_id = reply.id

        calls = []

        class _FakeBrowserPub:
            async def reply_to_comment(self, **kwargs):
                calls.append(kwargs)
                return CommentReplyResult(reply_id="br_reply_fake_1", raw_payload={"ok": True})

        sent = await deliver_comment_reply(
            session_maker,
            reply_id,
            publisher=GraphApiPublisher(dev_mode=False),
            browser_publisher=_FakeBrowserPub(),
            cipher=cipher,
            now=now,
        )
        assert sent is True
        assert len(calls) == 1
        assert calls[0]["ig_post_url"] == "https://www.instagram.com/p/REPLY123/"
        assert calls[0]["ig_comment_id"] == "br_comment_1"
        assert calls[0]["author_username"] == "visitor"
        assert calls[0]["message"] == "Thank you!"

        async with session_maker() as session:
            stored = await session.get(CommentReply, reply_id)
            assert stored is not None
            assert stored.status == CommentReplyStatus.SENT.value
            assert stored.ig_reply_id == "br_reply_fake_1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_ig_post_is_marked_deleted_comments_cleared_and_scan_continues(tmp_path: Path):
    from app.publishers.browser import PostDeletedError

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{(data_dir / 'deleted.db').as_posix()}"
    run_migrations(db_url)
    engine = create_db_engine(db_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(generate_fernet_key())
    now = datetime.now(timezone.utc)
    sample_state = json.dumps(
        {
            "cookies": [
                {"name": "sessionid", "value": "fake_sess", "domain": ".instagram.com", "path": "/"},
                {"name": "ds_user_id", "value": "12345", "domain": ".instagram.com", "path": "/"},
            ],
            "origins": [],
        }
    )

    try:
        async with session_maker() as session:
            acc = SocialAccount(
                handle="@browser_user",
                account_type=AccountType.PERSONAL_BROWSER.value,
                ig_user_id="12345",
                encrypted_access_token=cipher.encrypt(sample_state),
                auto_renew_token=False,
            )
            media = MediaAsset(
                filename="pic.jpg",
                storage_key="pic.jpg",
                public_url=None,
                mime_type="image/jpeg",
                size_bytes=10,
                width=100,
                height=100,
            )
            session.add_all([acc, media])
            await session.flush()

            deleted_post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Deleted on IG",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="ig_post_GONE",
            )
            live_post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Still live",
                scheduled_at=now,
                user_timezone="UTC",
                status=PostStatus.PUBLISHED.value,
                ig_media_id="ig_post_LIVE",
            )
            session.add_all([deleted_post, live_post])
            await session.flush()

            session.add(
                IgComment(
                    post_id=deleted_post.id,
                    account_id=acc.id,
                    ig_comment_id="br_old_1",
                    author_username="someone",
                    text="old comment",
                    ig_created_at=now,
                )
            )
            await session.commit()
            deleted_id = deleted_post.id
            live_id = live_post.id

        class _FakePub:
            async def list_comments(self, *, ig_post_url: str, access_token: str | None, post_id: str):
                if post_id == deleted_id:
                    raise PostDeletedError("gone")
                return [
                    {
                        "id": make_browser_comment_id(post_id, "viewer", "Nice!", "2026-12-25T10:00:00Z"),
                        "username": "viewer",
                        "text": "Nice!",
                        "timestamp": "2026-12-25T10:00:00Z",
                        "replies": [],
                    }
                ]

        summary = await sync_browser_post_comments(session_maker, browser_publisher=_FakePub(), cipher=cipher, now=now)
        assert summary == {"scanned_posts": 1, "new_comments": 1, "skipped_posts": 1, "errors": 0}

        async with session_maker() as session:
            p_del = await session.get(ScheduledPost, deleted_id)
            p_live = await session.get(ScheduledPost, live_id)
            assert p_del is not None and p_del.status == PostStatus.DELETED.value
            assert p_live is not None and p_live.status == PostStatus.PUBLISHED.value
            comments = (await session.execute(select(IgComment))).scalars().all()
            assert len(comments) == 1
            assert comments[0].post_id == live_id
    finally:
        await engine.dispose()
