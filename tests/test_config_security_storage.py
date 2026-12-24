from pathlib import Path
import pytest
from cryptography.fernet import Fernet

from app.config import Settings, ensure_data_dirs
from app.security import TokenCipher, generate_fernet_key
from app.storage import LocalStorage


def test_ensure_data_dirs_creates_directories(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data", media_dir=tmp_path / "data" / "media")
    ensure_data_dirs(settings)
    assert settings.data_dir.is_dir()
    assert settings.media_dir.is_dir()


def test_token_cipher_round_trip_and_none():
    key = generate_fernet_key()
    cipher = TokenCipher(key)
    assert cipher.encrypt(None) is None
    assert cipher.decrypt(None) is None
    token = "example-access-token"
    encrypted = cipher.encrypt(token)
    assert encrypted != token
    assert cipher.decrypt(encrypted) == token


def test_token_cipher_requires_valid_key():
    with pytest.raises(ValueError, match="python -m app.security generate-key"):
        TokenCipher("")
    with pytest.raises(ValueError, match="FERNET_KEY"):
        TokenCipher("not-a-valid-key")


@pytest.mark.asyncio
async def test_local_storage_save_read_delete_and_blocks_traversal(tmp_path: Path):
    storage = LocalStorage(tmp_path / "media")
    key = await storage.save(b"jpeg-bytes", ".jpg")
    path = storage.get_path(key)
    assert path.exists()
    assert path.read_bytes() == b"jpeg-bytes"
    assert key.endswith(".jpg")
    with pytest.raises(ValueError, match="Invalid storage key"):
        storage.get_path("../../escape.jpg")
    await storage.delete(key)
    assert not path.exists()


def test_ensure_env_fernet_key_creates_backs_up_and_fails_when_configured(tmp_path: Path):
    from app.security import TokenCipher, ensure_env_fernet_key

    env_file = tmp_path / ".env"
    example_file = tmp_path / ".env.example"
    example_file.write_text("FERNET_KEY=\nPUBLIC_BASE_URL=http://localhost:8000\n", encoding="utf-8")

    # Scenario 3: .env does not exist -> creates from .env.example with a generated key.
    generated, msg = ensure_env_fernet_key(env_file, example_path=example_file, fail_if_configured=True)
    assert TokenCipher(generated).encrypt("ok")
    assert "Created" in msg
    text = env_file.read_text(encoding="utf-8")
    assert f"FERNET_KEY={generated}" in text
    assert "PUBLIC_BASE_URL=http://localhost:8000" in text

    # Scenario 1: .env exists with FERNET_KEY and fail_if_configured=True -> fails clearly.
    with pytest.raises(RuntimeError, match="without --auto-setup"):
        ensure_env_fernet_key(env_file, example_path=example_file, fail_if_configured=True)

    # Scenario 2: .env exists without FERNET_KEY -> backs up existing file and adds key.
    env_file.write_text("PUBLIC_BASE_URL=http://localhost:9000\n", encoding="utf-8")
    new_key, backup_msg = ensure_env_fernet_key(env_file, example_path=example_file, fail_if_configured=True)
    assert TokenCipher(new_key).encrypt("ok")
    assert "Backed up" in backup_msg
    backups = list(tmp_path.glob(".env.backup.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "PUBLIC_BASE_URL=http://localhost:9000\n"
    updated = env_file.read_text(encoding="utf-8")
    assert f"FERNET_KEY={new_key}" in updated
    assert "PUBLIC_BASE_URL=http://localhost:9000" in updated
