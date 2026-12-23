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
