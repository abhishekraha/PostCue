from io import BytesIO
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import Settings
from app.main import create_app
from app.security import generate_fernet_key, hash_local_password, verify_local_password


def _make_jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color=(80, 140, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'pw.db').as_posix()}",
        enable_embedded_worker=False,
        mock_publish=True,
        fernet_key=generate_fernet_key(),
    )


def test_local_password_hash_and_verify():
    hashed = hash_local_password("my-local-pass")
    assert hashed.startswith("scrypt$")
    assert "my-local-pass" not in hashed
    assert verify_local_password("my-local-pass", hashed) is True
    assert verify_local_password("wrong-pass", hashed) is False
    assert verify_local_password(None, hashed) is False
    assert verify_local_password(None, None) is True


@pytest.mark.asyncio
async def test_local_password_protects_account_and_post_mutations(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            acc_res = await client.post(
                "/api/accounts",
                json={"handle": "@locked_user", "local_password": "secret-local-password"},
            )
            assert acc_res.status_code == 201
            acc = acc_res.json()
            assert acc["has_local_password"] is True
            assert "local_password" not in acc
            assert "local_password_hash" not in acc
            assert "secret-local-password" not in acc_res.text

            media = (
                await client.post(
                    "/api/media",
                    files={"file": ("pic.jpg", _make_jpeg_bytes(), "image/jpeg")},
                )
            ).json()

            post_payload = {
                "account_id": acc["id"],
                "media_asset_id": media["id"],
                "caption": "Protected post",
                "scheduled_at": "2026-12-23T18:30:00",
                "user_timezone": "UTC",
            }
            # Missing or wrong password -> 401
            assert (await client.post(f"/api/accounts/{acc['id']}/unlock")).status_code == 401
            assert (
                await client.post(
                    f"/api/accounts/{acc['id']}/unlock",
                    headers={"X-Account-Password": "nope"},
                )
            ).status_code == 401
            assert (
                await client.post(
                    f"/api/accounts/{acc['id']}/unlock",
                    headers={"X-Account-Password": "secret-local-password"},
                )
            ).status_code == 200
            assert (await client.post("/api/posts", json=post_payload)).status_code == 401
            assert (
                await client.post(
                    "/api/posts",
                    json=post_payload,
                    headers={"X-Account-Password": "nope"},
                )
            ).status_code == 401

            # Correct password -> 201
            good_headers = {"X-Account-Password": "secret-local-password"}
            post = (await client.post("/api/posts", json=post_payload, headers=good_headers)).json()

            # Patch/Cancel post require password
            assert (
                await client.patch(f"/api/posts/{post['id']}", json={"caption": "hacked"})
            ).status_code == 401
            assert (
                await client.patch(
                    f"/api/posts/{post['id']}",
                    json={"caption": "edited"},
                    headers=good_headers,
                )
            ).status_code == 200

            assert (await client.post(f"/api/posts/{post['id']}/cancel")).status_code == 401
            assert (
                await client.post(f"/api/posts/{post['id']}/cancel", headers=good_headers)
            ).status_code == 200

            # Patch/Delete account require password
            assert (
                await client.patch(f"/api/accounts/{acc['id']}", json={"auto_renew_token": False})
            ).status_code == 401
            assert (
                await client.patch(
                    f"/api/accounts/{acc['id']}",
                    json={"auto_renew_token": False},
                    headers=good_headers,
                )
            ).status_code == 200
            assert (await client.delete(f"/api/accounts/{acc['id']}")).status_code == 401
