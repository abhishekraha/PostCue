from io import BytesIO
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import Settings
from app.main import create_app
from app.security import generate_fernet_key


def _make_jpeg_bytes(width: int = 100, height: int = 80) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", (width, height), color=(120, 180, 220))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_test_settings(tmp_path: Path, **overrides) -> Settings:
    data_dir = tmp_path / "data"
    defaults = dict(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'api.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=True,
        fernet_key=generate_fernet_key(),
        public_base_url="https://example.com",
    )
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_app_startup_fails_fast_without_fernet_key(tmp_path: Path):
    app = create_app(_make_test_settings(tmp_path, fernet_key=""))
    with pytest.raises(ValueError, match="python -m app.security generate-key"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.asyncio
async def test_health_endpoint(tmp_path: Path):
    app = create_app(_make_test_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/api/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "db_ok": True, "dev_mode": True}


@pytest.mark.asyncio
async def test_account_crud_never_leaks_token(tmp_path: Path):
    app = create_app(_make_test_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            create_res = await client.post(
                "/api/accounts",
                json={
                    "handle": "@demo_creator",
                    "ig_user_id": "1784140000",
                    "access_token": "super-secret-token",
                },
            )
            assert create_res.status_code == 201
            body = create_res.json()
            assert "access_token" not in body
            assert "encrypted_access_token" not in body
            assert "super-secret-token" not in create_res.text

            list_res = await client.get("/api/accounts")
            assert list_res.status_code == 200
            assert len(list_res.json()) == 1
            assert "super-secret-token" not in list_res.text

            del_res = await client.delete(f"/api/accounts/{body['id']}")
            assert del_res.status_code == 204


@pytest.mark.asyncio
async def test_media_upload_validates_jpeg_and_serves_file(tmp_path: Path):
    settings = _make_test_settings(tmp_path, max_upload_bytes=100_000)
    app = create_app(settings)
    jpeg = _make_jpeg_bytes(100, 80)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.post(
                "/api/media",
                files={"file": ("photo.jpg", jpeg, "image/jpeg")},
            )
            assert res.status_code == 201
            asset = res.json()
            assert asset["width"] == 100
            assert asset["height"] == 80
            assert asset["public_url"] == f"https://example.com/api/media/{asset['id']}/file"

            file_res = await client.get(asset["preview_url"])
            assert file_res.status_code == 200
            assert file_res.headers["content-type"] == "image/jpeg"

            # Optional override URL
            override_res = await client.post(
                "/api/media",
                files={"file": ("photo2.jpg", jpeg, "image/jpeg")},
                data={"public_url": "https://cdn.example.com/photo2.jpg"},
            )
            assert override_res.status_code == 201
            assert override_res.json()["public_url"] == "https://cdn.example.com/photo2.jpg"


@pytest.mark.asyncio
async def test_media_upload_rejects_non_jpeg_corrupt_and_oversize(tmp_path: Path):
    settings = _make_test_settings(tmp_path, max_upload_bytes=200)
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            png_res = await client.post("/api/media", files={"file": ("a.png", b"png", "image/png")})
            assert png_res.status_code == 400

            corrupt_res = await client.post(
                "/api/media",
                files={"file": ("../../evil.jpg", b"not-a-jpeg", "image/jpeg")},
            )
            assert corrupt_res.status_code == 400
            assert list(settings.media_dir.iterdir()) == []

            big_res = await client.post(
                "/api/media",
                files={"file": ("big.jpg", b"x" * 801, "image/jpeg")},
            )
            assert big_res.status_code == 413


@pytest.mark.asyncio
async def test_media_upload_auto_compresses_oversized_image(tmp_path: Path):
    import os

    settings = _make_test_settings(tmp_path, max_upload_bytes=120_000)
    app = create_app(settings)

    # Generate a noisy image whose lossless PNG exceeds 120 KB but compresses cleanly under 120 KB as JPEG.
    raw = os.urandom(300 * 300 * 3)
    img = Image.frombytes("RGB", (300, 300), raw)
    png_buf = BytesIO()
    img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    assert len(png_bytes) > 120_000

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.post("/api/media", files={"file": ("huge.png", png_bytes, "image/png")})
            assert res.status_code == 201
            asset = res.json()
            assert asset["mime_type"] == "image/jpeg"
            assert asset["size_bytes"] <= 120_000
            assert asset["warning"] and "auto-compressed" in asset["warning"].lower()


@pytest.mark.asyncio
async def test_media_upload_converts_png_and_webp_to_high_quality_jpeg(tmp_path: Path):
    settings = _make_test_settings(tmp_path, max_upload_bytes=100_000)
    app = create_app(settings)

    png_buf = BytesIO()
    Image.new("RGBA", (64, 48), (120, 180, 240, 128)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    webp_buf = BytesIO()
    Image.new("RGB", (80, 60), (200, 100, 50)).save(webp_buf, format="WEBP")
    webp_bytes = webp_buf.getvalue()

    jpeg_bytes = _make_jpeg_bytes(40, 30)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            png_res = await client.post("/api/media", files={"file": ("shot.png", png_bytes, "image/png")})
            assert png_res.status_code == 201
            png_asset = png_res.json()
            assert png_asset["mime_type"] == "image/jpeg"
            assert (png_asset["width"], png_asset["height"]) == (64, 48)
            assert png_asset["warning"] and "Converted PNG to JPEG" in png_asset["warning"]
            served_png = await client.get(png_asset["preview_url"])
            assert served_png.status_code == 200
            with Image.open(BytesIO(served_png.content)) as converted:
                assert converted.format == "JPEG"
                assert converted.mode == "RGB"

            webp_res = await client.post("/api/media", files={"file": ("pic.webp", webp_bytes, "image/webp")})
            assert webp_res.status_code == 201
            webp_asset = webp_res.json()
            assert webp_asset["mime_type"] == "image/jpeg"
            assert (webp_asset["width"], webp_asset["height"]) == (80, 60)
            assert webp_asset["warning"] and "Converted WEBP to JPEG" in webp_asset["warning"]

            jpg_res = await client.post("/api/media", files={"file": ("orig.jpg", jpeg_bytes, "image/jpeg")})
            assert jpg_res.status_code == 201
            assert jpg_res.json()["warning"] is None
            served_jpg = await client.get(jpg_res.json()["preview_url"])
            assert served_jpg.content == jpeg_bytes


@pytest.mark.asyncio
async def test_post_lifecycle_and_delete_account_conflict(tmp_path: Path):
    app = create_app(_make_test_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            acc = (await client.post("/api/accounts", json={"handle": "@brand"})).json()
            media = (
                await client.post(
                    "/api/media",
                    files={"file": ("post.jpg", _make_jpeg_bytes(), "image/jpeg")},
                )
            ).json()

            # Caption > 2200 -> 422
            bad_cap = await client.post(
                "/api/posts",
                json={
                    "account_id": acc["id"],
                    "media_asset_id": media["id"],
                    "caption": "a" * 2201,
                    "scheduled_at": "2026-12-23T18:30:00",
                    "user_timezone": "Asia/Kolkata",
                },
            )
            assert bad_cap.status_code == 422

            # Invalid timezone -> 422
            bad_tz = await client.post(
                "/api/posts",
                json={
                    "account_id": acc["id"],
                    "media_asset_id": media["id"],
                    "caption": "ok",
                    "scheduled_at": "2026-12-23T18:30:00",
                    "user_timezone": "Mars/Olympus",
                },
            )
            assert bad_tz.status_code == 422

            # Valid schedule (Asia/Kolkata -> UTC)
            create_res = await client.post(
                "/api/posts",
                json={
                    "account_id": acc["id"],
                    "media_asset_id": media["id"],
                    "caption": "Hello world",
                    "scheduled_at": "2026-12-23T18:30:00",
                    "user_timezone": "Asia/Kolkata",
                },
            )
            assert create_res.status_code == 201
            post = create_res.json()
            assert post["status"] == "SCHEDULED"
            assert post["scheduled_at"].startswith("2026-12-23T13:00:00")

            # Deleting account with posts -> 409
            del_acc = await client.delete(f"/api/accounts/{acc['id']}")
            assert del_acc.status_code == 409

            # Filter & detail
            listed = (await client.get("/api/posts?status=SCHEDULED")).json()
            assert len(listed) == 1
            detail = (await client.get(f"/api/posts/{post['id']}")).json()
            assert detail["attempts"] == []

            # Patch while SCHEDULED
            patched = await client.patch(
                f"/api/posts/{post['id']}",
                json={"caption": "Updated caption"},
            )
            assert patched.status_code == 200
            assert patched.json()["caption"] == "Updated caption"

            # Cancel
            cancelled = await client.post(f"/api/posts/{post['id']}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "CANCELLED"

            # Double cancel and patch after cancel -> 409
            assert (await client.post(f"/api/posts/{post['id']}/cancel")).status_code == 409
            assert (
                await client.patch(f"/api/posts/{post['id']}", json={"caption": "nope"})
            ).status_code == 409
