import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.db import create_db_engine, create_session_maker, run_migrations
from app.main import create_app
from app.models import AccountType, MediaAsset, PostStatus, ScheduledPost, SocialAccount
from app.oauth import InstagramOAuthClient
from app.publishers.browser import (
    BrowserPublisher,
    BrowserPublisherUnavailableError,
    validate_storage_state_json,
)
from app.publishers.graph_api import GraphApiPublisher
from app.security import TokenCipher, generate_fernet_key
from app.worker import refresh_expiring_tokens, run_once


def _sample_storage_state(session_id: str = "demo_session_123", user_id: str = "998877") -> str:
    return json.dumps(
        {
            "cookies": [
                {"name": "sessionid", "value": session_id, "domain": ".instagram.com", "path": "/"},
                {"name": "ds_user_id", "value": user_id, "domain": ".instagram.com", "path": "/"},
            ],
            "origins": [],
        }
    )


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    defaults = dict(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'browser.db').as_posix()}",
        enable_embedded_worker=False,
        mock_publish=True,
        fernet_key=generate_fernet_key(),
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_validate_storage_state_json():
    state, ds_user = validate_storage_state_json(_sample_storage_state())
    assert len(state["cookies"]) == 2
    assert ds_user == "998877"

    with pytest.raises(ValueError, match="Invalid storage_state JSON"):
        validate_storage_state_json("{bad json")
    with pytest.raises(ValueError, match="sessionid"):
        validate_storage_state_json(json.dumps({"cookies": []}))


@pytest.mark.asyncio
async def test_browser_publisher_reports_missing_playwright(monkeypatch):
    def _fail_import():
        raise BrowserPublisherUnavailableError("Playwright is not installed.")

    monkeypatch.setattr("app.publishers.browser._import_playwright", _fail_import)
    pub = BrowserPublisher(mock_publish=False)
    with pytest.raises(BrowserPublisherUnavailableError, match="Playwright is not installed"):
        await pub.capture_login_session()


@pytest.mark.asyncio
async def test_browser_publisher_wraps_missing_chromium_binary(monkeypatch):
    class _FakeChromium:
        async def launch(self, headless=False):
            raise RuntimeError("BrowserType.launch: Executable doesn't exist at /fake/chrome")

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeCtx:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.publishers.browser._import_playwright", lambda: _FakeCtx)
    pub = BrowserPublisher(mock_publish=False)
    with pytest.raises(Exception, match="playwright install chromium"):
        await pub.capture_login_session()


@pytest.mark.asyncio
async def test_browser_publisher_formats_empty_exception_message(monkeypatch):
    class _FakeChromium:
        async def launch(self, headless=False):
            raise NotImplementedError()

    class _FakePlaywright:
        chromium = _FakeChromium()

    class _FakeCtx:
        async def __aenter__(self):
            return _FakePlaywright()

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr("app.publishers.browser._import_playwright", lambda: _FakeCtx)
    pub = BrowserPublisher(mock_publish=False)
    with pytest.raises(Exception, match="NotImplementedError"):
        await pub.capture_login_session()


def test_run_with_subprocess_support_uses_proactor_on_windows_selector_loop():
    import asyncio
    import sys

    from app.publishers.browser import _run_with_subprocess_support

    if sys.platform != "win32":
        pytest.skip("Windows SelectorEventLoop test")

    def _run_on_selector():
        loop = asyncio.SelectorEventLoop()
        try:
            async def _inner():
                async def _check():
                    return isinstance(asyncio.get_running_loop(), asyncio.ProactorEventLoop)

                return await _run_with_subprocess_support(_check)

            return loop.run_until_complete(_inner())
        finally:
            loop.close()

    assert _run_on_selector() is True


@pytest.mark.asyncio
async def test_browser_login_and_session_import_endpoints(tmp_path: Path):
    app = create_app(_make_settings(tmp_path, mock_publish=True))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_res = await client.post(
                "/api/accounts/browser/login",
                json={"handle_hint": "demo_creator"},
            )
            assert login_res.status_code == 201
            acc = login_res.json()
            assert acc["account_type"] == AccountType.PERSONAL_BROWSER.value
            assert acc["handle"] == "@demo_creator"
            assert "sessionid" not in login_res.text
            assert "encrypted_access_token" not in acc

            bad_import = await client.post(
                "/api/accounts/browser/session",
                json={"handle": "other", "storage_state_json": json.dumps({"cookies": []})},
            )
            assert bad_import.status_code == 400

            good_import = await client.post(
                "/api/accounts/browser/session",
                json={"handle": "headless_user", "storage_state_json": _sample_storage_state("sess_abc", "445566")},
            )
            assert good_import.status_code == 201
            imported = good_import.json()
            assert imported["handle"] == "@headless_user"
            assert imported["ig_user_id"] == "445566"
            assert "sess_abc" not in good_import.text


@pytest.mark.asyncio
async def test_worker_routes_browser_account_and_skips_oauth_refresh(tmp_path: Path):
    settings = _make_settings(tmp_path, mock_publish=True)
    run_migrations(settings.database_url)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    (settings.media_dir / "local_pic.jpg").write_bytes(b"fake-jpeg")

    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    now = datetime.now(timezone.utc)
    try:
        async with session_maker() as session:
            acc = SocialAccount(
                handle="@personal_user",
                account_type=AccountType.PERSONAL_BROWSER.value,
                ig_user_id="445566",
                encrypted_access_token=cipher.encrypt(_sample_storage_state()),
                token_expires_at=now + timedelta(days=1),
                auto_renew_token=True,
            )
            media = MediaAsset(
                filename="local_pic.jpg",
                storage_key="local_pic.jpg",
                public_url=None,
                mime_type="image/jpeg",
                size_bytes=9,
                width=100,
                height=100,
            )
            session.add_all([acc, media])
            await session.flush()
            post = ScheduledPost(
                account_id=acc.id,
                media_asset_id=media.id,
                caption="Browser scheduled post",
                scheduled_at=now - timedelta(seconds=5),
                user_timezone="UTC",
                status=PostStatus.SCHEDULED.value,
            )
            session.add(post)
            await session.commit()
            post_id = post.id

        # Must skip browser accounts during OAuth token refresh
        refreshed = await refresh_expiring_tokens(
            session_maker,
            oauth_client=InstagramOAuthClient(settings),
            cipher=cipher,
            settings=settings,
            now=now,
        )
        assert refreshed == 0

        # Must route to BrowserPublisher using local disk path
        processed = await run_once(
            session_maker,
            publisher=GraphApiPublisher(mock_publish=True),
            browser_publisher=BrowserPublisher(mock_publish=True),
            cipher=cipher,
            settings=settings,
            now=now,
        )
        assert processed == 1

        async with session_maker() as session:
            saved = await session.get(ScheduledPost, post_id)
        assert saved.status == PostStatus.PUBLISHED.value
        assert saved.ig_container_id.startswith("browser_container_")
        assert saved.ig_media_id.startswith("browser_media_")
    finally:
        await engine.dispose()
