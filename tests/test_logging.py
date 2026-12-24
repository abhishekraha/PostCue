import logging
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings, get_log_file
from app.logging_config import configure_file_logging
from app.main import create_app
from app.security import generate_fernet_key


def _detach_log_handler(log_path: Path) -> None:
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "baseFilename", None) == str(log_path.resolve()):
            root.removeHandler(h)
            h.close()


def test_configure_file_logging_is_idempotent_and_uses_daily_rotation(tmp_path: Path):
    log_path = tmp_path / "logs" / "postcue.log"
    resolved_first = configure_file_logging(log_path)
    resolved_second = configure_file_logging(log_path)
    assert resolved_first == resolved_second == log_path.resolve()

    root = logging.getLogger()
    matching = [h for h in root.handlers if getattr(h, "baseFilename", None) == str(resolved_first)]
    assert len(matching) == 1
    assert isinstance(matching[0], TimedRotatingFileHandler)
    assert matching[0].when == "MIDNIGHT"

    logging.getLogger("postcue.test_logging").info("hello log file")
    matching[0].flush()

    assert "hello log file" in log_path.read_text(encoding="utf-8")
    _detach_log_handler(log_path)


def test_configure_file_logging_rotates_on_restart_and_respects_backup_count(tmp_path: Path):
    log_path = tmp_path / "logs" / "postcue.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("run 1\n", encoding="utf-8")

    # Simulate restart 1 -> rotates "run 1"
    configure_file_logging(log_path, backup_count=2, rotate_on_start=True)
    logging.getLogger("postcue.test_logging").info("run 2")
    _detach_log_handler(log_path)

    backups = sorted(p for p in log_path.parent.iterdir() if p.name.startswith("postcue.log."))
    assert len(backups) == 1
    assert "run 1" in backups[0].read_text(encoding="utf-8")
    assert "run 2" in log_path.read_text(encoding="utf-8")

    # Simulate restart 2 -> rotates "run 2"
    configure_file_logging(log_path, backup_count=2, rotate_on_start=True)
    logging.getLogger("postcue.test_logging").info("run 3")
    _detach_log_handler(log_path)

    # Simulate restart 3 -> rotates "run 3", oldest backup pruned to keep backup_count=2
    configure_file_logging(log_path, backup_count=2, rotate_on_start=True)
    _detach_log_handler(log_path)

    backups = sorted(p for p in log_path.parent.iterdir() if p.name.startswith("postcue.log."))
    assert len(backups) == 2


def test_configure_file_logging_rotates_on_size_limit(tmp_path: Path):
    log_path = tmp_path / "logs" / "postcue.log"
    configure_file_logging(log_path, max_bytes=120, backup_count=5, rotate_on_start=False)
    test_logger = logging.getLogger("postcue.test_logging")
    for i in range(5):
        test_logger.info("log entry number %d with some padding text", i)
    _detach_log_handler(log_path)

    backups = sorted(p for p in log_path.parent.iterdir() if p.name.startswith("postcue.log."))
    assert len(backups) >= 1


@pytest.mark.asyncio
async def test_app_creates_default_log_file_under_data_dir(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        media_dir=tmp_path / "data" / "media",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'log.db').as_posix()}",
        enable_embedded_worker=False,
        fernet_key=generate_fernet_key(),
    )
    app = create_app(settings)
    log_path = get_log_file(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/api/health")
            assert res.status_code == 200

    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "PostCue API starting" in content
    _detach_log_handler(log_path)


@pytest.mark.asyncio
async def test_audit_logs_record_auth_and_post_lifecycle_without_secrets(tmp_path: Path):
    from io import BytesIO
    from PIL import Image

    settings = Settings(
        data_dir=tmp_path / "data",
        media_dir=tmp_path / "data" / "media",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'audit.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=True,
        fernet_key=generate_fernet_key(),
    )
    app = create_app(settings)
    log_path = get_log_file(settings)
    buf = BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buf, format="JPEG")
    secret_pw = "super_secret_pw_123"

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            acc = (
                await client.post(
                    "/api/accounts",
                    json={"handle": "@audit_user", "local_password": secret_pw},
                )
            ).json()
            bad_unlock = await client.post(
                f"/api/accounts/{acc['id']}/unlock",
                headers={"X-Account-Password": "wrong_password"},
            )
            assert bad_unlock.status_code == 401
            ok_unlock = await client.post(
                f"/api/accounts/{acc['id']}/unlock",
                headers={"X-Account-Password": secret_pw},
            )
            assert ok_unlock.status_code == 200
            media = (
                await client.post(
                    "/api/media",
                    files={"file": ("audit.jpg", buf.getvalue(), "image/jpeg")},
                )
            ).json()
            draft = await client.post(
                "/api/posts",
                headers={"X-Account-Password": secret_pw},
                json={
                    "account_id": acc["id"],
                    "media_asset_id": media["id"],
                    "caption": "Draft audit caption",
                    "scheduled_at": "2026-12-25T10:00:00",
                    "user_timezone": "UTC",
                    "status": "DRAFT",
                },
            )
            assert draft.status_code == 201

    content = log_path.read_text(encoding="utf-8")
    assert "ACCOUNT_CREATED handle=@audit_user" in content
    assert "AUTH_DENIED account=@audit_user" in content
    assert "ACCOUNT_UNLOCKED handle=@audit_user" in content
    assert "MEDIA_UPLOADED" in content
    assert "POST_CREATED" in content
    assert "status=DRAFT" in content
    assert "payload=" in content
    assert "***REDACTED***" in content
    assert secret_pw not in content
    assert "wrong_password" not in content
    _detach_log_handler(log_path)
