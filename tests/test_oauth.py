from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import Settings
from app.db import create_db_engine, create_session_maker, run_migrations
from app.main import create_app
from app.models import SocialAccount
from app.oauth import (
    InstagramOAuthClient,
    OAuthError,
    compute_token_expiry,
    decode_oauth_state,
    encode_oauth_state,
    should_refresh_token,
)
from app.security import TokenCipher, generate_fernet_key
from app.worker import refresh_expiring_tokens


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    defaults = dict(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'oauth.db').as_posix()}",
        enable_embedded_worker=False,
        mock_publish=True,
        fernet_key=generate_fernet_key(),
        public_base_url="https://example.com",
        token_refresh_window_days=7,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_oauth_state_round_trip_and_invalid_state():
    cipher = TokenCipher(generate_fernet_key())
    state = encode_oauth_state(cipher, token_validity_days=30, auto_renew_token=False)
    decoded = decode_oauth_state(cipher, state)
    assert decoded["token_validity_days"] == 30
    assert decoded["auto_renew_token"] is False

    with pytest.raises(OAuthError):
        decode_oauth_state(cipher, "tampered-state")


def test_compute_token_expiry_caps_at_requested_days():
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    # Provider gives 60 days, user asks for 14 -> capped at 14
    exp = compute_token_expiry(now, requested_days=14, provider_expires_in_seconds=60 * 86400)
    assert exp == now + timedelta(days=14)
    # Provider gives 5 days, user asks for 30 -> capped at 5
    exp_short = compute_token_expiry(now, requested_days=30, provider_expires_in_seconds=5 * 86400)
    assert exp_short == now + timedelta(days=5)


def test_should_refresh_token_respects_window():
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    assert should_refresh_token(now + timedelta(days=5), now=now, token_validity_days=60, refresh_window_days=7) is True
    assert should_refresh_token(now + timedelta(days=20), now=now, token_validity_days=60, refresh_window_days=7) is False
    assert should_refresh_token(None, now=now, token_validity_days=60, refresh_window_days=7) is False


@pytest.mark.asyncio
async def test_mock_oauth_start_callback_and_account_patch(tmp_path: Path):
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            start_res = await client.get(
                "/api/accounts/oauth/start?token_validity_days=21&auto_renew_token=false"
            )
            assert start_res.status_code == 302
            parsed = urlparse(start_res.headers["location"])
            qs = parse_qs(parsed.query)
            assert parsed.path == "/api/accounts/oauth/callback"
            assert "code" in qs and "state" in qs

            cb_res = await client.get(
                f"/api/accounts/oauth/callback?code={qs['code'][0]}&state={qs['state'][0]}"
            )
            assert cb_res.status_code == 302
            cb_qs = parse_qs(urlparse(cb_res.headers["location"]).query)
            assert cb_qs["oauth"] == ["success"]

            accounts = (await client.get("/api/accounts")).json()
            assert len(accounts) == 1
            acc = accounts[0]
            assert acc["token_validity_days"] == 21
            assert acc["auto_renew_token"] is False
            assert acc["token_expires_at"] is not None
            assert "encrypted_access_token" not in acc
            assert "access_token" not in acc

            # Toggle auto-renew on
            patch_res = await client.patch(
                f"/api/accounts/{acc['id']}",
                json={"auto_renew_token": True, "token_validity_days": 45},
            )
            assert patch_res.status_code == 200
            assert patch_res.json()["auto_renew_token"] is True
            assert patch_res.json()["token_validity_days"] == 45

            # Bad state rejected gracefully via redirect
            bad_cb = await client.get("/api/accounts/oauth/callback?code=abc&state=invalid")
            assert bad_cb.status_code == 302
            bad_qs = parse_qs(urlparse(bad_cb.headers["location"]).query)
            assert bad_qs["oauth"] == ["error"]


@pytest.mark.asyncio
async def test_live_oauth_client_calls_expected_meta_endpoints(tmp_path: Path):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        if request.url.path == "/oauth/access_token":
            return httpx.Response(200, json={"access_token": "short_tok"})
        if request.url.path == "/access_token":
            return httpx.Response(200, json={"access_token": "long_tok", "expires_in": 5184000})
        if request.url.path == "/refresh_access_token":
            return httpx.Response(200, json={"access_token": "refreshed_tok", "expires_in": 5184000})
        if request.url.path == "/v27.0/me":
            return httpx.Response(200, json={"user_id": "1784", "username": "demo_brand"})
        return httpx.Response(404, json={"error": "not found"})

    settings = _make_settings(
        tmp_path,
        mock_publish=False,
        meta_app_id="test_app_id",
        meta_app_secret="test_app_secret",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        oauth = InstagramOAuthClient(settings, http_client=client)
        short_tok = await oauth.exchange_code_for_short_lived_token("code_123")
        long_tok = await oauth.exchange_for_long_lived_token(short_tok.access_token)
        refreshed = await oauth.refresh_long_lived_token(long_tok.access_token)
        profile = await oauth.fetch_profile(long_tok.access_token)

    assert short_tok.access_token == "short_tok"
    assert long_tok.access_token == "long_tok"
    assert refreshed.access_token == "refreshed_tok"
    assert profile.ig_user_id == "1784"
    assert profile.username == "demo_brand"
    assert seen[0][0] == "POST"
    assert "/access_token" in seen[1][1]
    assert "/refresh_access_token" in seen[2][1]
    assert "/v27.0/me" in seen[3][1]


@pytest.mark.asyncio
async def test_worker_auto_renews_only_eligible_expiring_tokens(tmp_path: Path):
    settings = _make_settings(tmp_path, mock_publish=True, token_refresh_window_days=7)
    run_migrations(settings.database_url)
    engine = create_db_engine(settings.database_url)
    session_maker = create_session_maker(engine)
    cipher = TokenCipher(settings.fernet_key)
    oauth = InstagramOAuthClient(settings)
    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    try:
        async with session_maker() as session:
            # Eligible: auto_renew=True, expires in 3 days
            a_renew = SocialAccount(
                handle="@renew_me",
                ig_user_id="1001",
                encrypted_access_token=cipher.encrypt("old_token_1"),
                token_expires_at=now + timedelta(days=3),
                token_validity_days=30,
                auto_renew_token=True,
            )
            # Ineligible: auto_renew=False, expires in 3 days
            a_no_renew = SocialAccount(
                handle="@leave_me",
                ig_user_id="1002",
                encrypted_access_token=cipher.encrypt("old_token_2"),
                token_expires_at=now + timedelta(days=3),
                token_validity_days=30,
                auto_renew_token=False,
            )
            # Ineligible: expires in 25 days (outside window)
            a_fresh = SocialAccount(
                handle="@still_fresh",
                ig_user_id="1003",
                encrypted_access_token=cipher.encrypt("old_token_3"),
                token_expires_at=now + timedelta(days=25),
                token_validity_days=30,
                auto_renew_token=True,
            )
            session.add_all([a_renew, a_no_renew, a_fresh])
            await session.commit()

        count = await refresh_expiring_tokens(
            session_maker,
            oauth_client=oauth,
            cipher=cipher,
            settings=settings,
            now=now,
        )
        assert count == 1

        async with session_maker() as session:
            rows = {
                a.handle: a
                for a in (await session.execute(select(SocialAccount))).scalars().all()
            }
        assert cipher.decrypt(rows["@renew_me"].encrypted_access_token).startswith("mock_refreshed_")
        assert rows["@renew_me"].token_expires_at.replace(tzinfo=timezone.utc) == now + timedelta(days=30)
        assert cipher.decrypt(rows["@leave_me"].encrypted_access_token) == "old_token_2"
        assert cipher.decrypt(rows["@still_fresh"].encrypted_access_token) == "old_token_3"
    finally:
        await engine.dispose()
