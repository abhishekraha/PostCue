from pathlib import Path
from urllib.parse import urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import Settings
from app.models import AppSetting
from app.security import generate_fernet_key
from app.main import create_app


def _make_settings(tmp_path: Path, fernet_key: str) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'settings.db').as_posix()}",
        enable_embedded_worker=False,
        mock_publish=True,
        fernet_key=fernet_key,
        public_base_url="http://localhost:8000",
    )


@pytest.mark.asyncio
async def test_settings_api_encrypts_secret_hot_reloads_and_persists(tmp_path: Path):
    fernet_key = generate_fernet_key()
    app = create_app(_make_settings(tmp_path, fernet_key))
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            initial = (await client.get("/api/settings")).json()
            assert initial["mock_publish"] is True
            assert initial["has_meta_app_secret"] is False
            assert "meta_app_secret" not in initial

            patch_res = await client.patch(
                "/api/settings",
                json={
                    "mock_publish": False,
                    "meta_app_id": "1234567890",
                    "meta_app_secret": "very-secret-value",
                    "public_base_url": "https://example.com",
                },
            )
            assert patch_res.status_code == 200
            body = patch_res.json()
            assert body["mock_publish"] is False
            assert body["meta_app_id"] == "1234567890"
            assert body["has_meta_app_secret"] is True
            assert "very-secret-value" not in patch_res.text

            # Health immediately reflects live mode without restart
            health = (await client.get("/api/health")).json()
            assert health["mock_publish"] is False

            # OAuth start now redirects to real Instagram authorize endpoint
            start = await client.get("/api/accounts/oauth/start")
            assert start.status_code == 302
            parsed = urlparse(start.headers["location"])
            assert parsed.netloc == "www.instagram.com"

            # Verify secret is encrypted at rest in SQLite
            async with app.state.session_maker() as session:
                row = (
                    await session.execute(select(AppSetting).where(AppSetting.key == "meta_app_secret"))
                ).scalar_one()
                assert row.is_secret is True
                assert row.value != "very-secret-value"

    # Restart simulation: new app instance loads persisted UI settings from SQLite
    app2 = create_app(_make_settings(tmp_path, fernet_key))
    async with app2.router.lifespan_context(app2):
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            reloaded = (await client.get("/api/settings")).json()
            assert reloaded["mock_publish"] is False
            assert reloaded["meta_app_id"] == "1234567890"
            assert reloaded["has_meta_app_secret"] is True
            assert reloaded["public_base_url"] == "https://example.com"


@pytest.mark.asyncio
async def test_mock_and_live_workspaces_are_isolated_databases(tmp_path: Path):
    fernet_key = generate_fernet_key()
    settings = _make_settings(tmp_path, fernet_key)
    settings.mock_publish = False
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Live workspace starts empty; create real account.
            assert (await client.get("/api/accounts")).json() == []
            live_acc = (await client.post("/api/accounts", json={"handle": "@real_brand"})).json()
            assert live_acc["handle"] == "@real_brand"

            # Switch to Mock workspace -> must NOT see live account.
            await client.patch("/api/settings", json={"mock_publish": True})
            assert (await client.get("/api/accounts")).json() == []
            mock_acc = (await client.post("/api/accounts", json={"handle": "@sandbox_demo"})).json()
            assert mock_acc["handle"] == "@sandbox_demo"

            # Switch back to Live -> must ONLY see real account.
            await client.patch("/api/settings", json={"mock_publish": False})
            live_list = (await client.get("/api/accounts")).json()
            assert [a["handle"] for a in live_list] == ["@real_brand"]

    # Confirm both separate DB files exist on disk.
    assert (tmp_path / "data" / "settings.db").exists()
    assert (tmp_path / "data" / "settings_mock.db").exists()
