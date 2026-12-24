from io import BytesIO
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import Settings
from app.main import create_app
from app.security import generate_fernet_key


def _make_jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color=(100, 160, 220)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'creator.db').as_posix()}",
        enable_embedded_worker=False,
        mock_publish=True,
        fernet_key=generate_fernet_key(),
    )


@pytest.mark.asyncio
async def test_draft_duplicate_publish_now_and_csv_export(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            acc = (
                await client.post(
                    "/api/accounts",
                    json={"handle": "@creator", "local_password": "pw1234"},
                )
            ).json()
            headers = {"X-Account-Password": "pw1234"}
            media = (
                await client.post(
                    "/api/media",
                    files={"file": ("shot.jpg", _make_jpeg_bytes(), "image/jpeg")},
                )
            ).json()

            # Save as DRAFT
            draft_res = await client.post(
                "/api/posts",
                json={
                    "account_id": acc["id"],
                    "media_asset_id": media["id"],
                    "caption": "Draft post",
                    "scheduled_at": "2026-12-25T10:00:00",
                    "user_timezone": "UTC",
                    "status": "DRAFT",
                },
                headers=headers,
            )
            assert draft_res.status_code == 201
            draft = draft_res.json()
            assert draft["status"] == "DRAFT"

            # Duplicate requires password and creates a new DRAFT
            assert (await client.post(f"/api/posts/{draft['id']}/duplicate")).status_code == 401
            dup_res = await client.post(f"/api/posts/{draft['id']}/duplicate", headers=headers)
            assert dup_res.status_code == 201
            dup = dup_res.json()
            assert dup["id"] != draft["id"]
            assert dup["status"] == "DRAFT"
            assert dup["media_asset_id"] == media["id"]

            # Publish Now runs immediately in mock mode
            assert (await client.post(f"/api/posts/{draft['id']}/publish-now")).status_code == 401
            pub_res = await client.post(f"/api/posts/{draft['id']}/publish-now", headers=headers)
            assert pub_res.status_code == 200
            assert pub_res.json()["status"] == "PUBLISHED"
            assert pub_res.json()["ig_media_id"].startswith("mock_media_")

            # CSV export includes both rows
            csv_res = await client.get("/api/posts/export.csv")
            assert csv_res.status_code == 200
            assert "text/csv" in csv_res.headers["content-type"]
            lines = [line for line in csv_res.text.strip().splitlines() if line]
            assert lines[0].startswith("id,account_handle,status,caption")
            assert len(lines) == 3


@pytest.mark.asyncio
async def test_templates_and_media_library_crud(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Caption templates
            t_res = await client.post(
                "/api/templates",
                json={"name": "Launch hashtags", "content": "#launch #new #creator"},
            )
            assert t_res.status_code == 201
            tid = t_res.json()["id"]
            listed = (await client.get("/api/templates")).json()
            assert len(listed) == 1
            assert listed[0]["name"] == "Launch hashtags"
            assert (await client.delete(f"/api/templates/{tid}")).status_code == 204
            assert (await client.get("/api/templates")).json() == []

            # Media library
            acc = (await client.post("/api/accounts", json={"handle": "@media_user"})).json()
            used = (
                await client.post(
                    "/api/media",
                    files={"file": ("used.jpg", _make_jpeg_bytes(), "image/jpeg")},
                )
            ).json()
            unused = (
                await client.post(
                    "/api/media",
                    files={"file": ("unused.jpg", _make_jpeg_bytes(), "image/jpeg")},
                )
            ).json()
            await client.post(
                "/api/posts",
                json={
                    "account_id": acc["id"],
                    "media_asset_id": used["id"],
                    "caption": "uses image",
                    "scheduled_at": "2026-12-26T10:00:00",
                    "user_timezone": "UTC",
                },
            )
            assert len((await client.get("/api/media")).json()) == 2
            assert (await client.delete(f"/api/media/{used['id']}")).status_code == 409
            assert (await client.delete(f"/api/media/{unused['id']}")).status_code == 204
            assert len((await client.get("/api/media")).json()) == 1

            # Stats & portable backup (no raw secrets leaked)
            stats = (await client.get("/api/stats")).json()
            assert stats["accounts"] == 1
            assert stats["media_assets"] == 1
            assert stats["scheduled"] == 1
            assert stats["success_rate_pct"] == 100.0

            backup_res = await client.get("/api/backup.json")
            assert backup_res.status_code == 200
            backup = backup_res.json()
            assert len(backup["accounts"]) == 1
            assert len(backup["posts"]) == 1
            assert "encrypted_access_token" not in backup_res.text
            assert "local_password_hash" not in backup_res.text
