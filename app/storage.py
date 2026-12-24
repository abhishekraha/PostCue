from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from uuid import uuid4


# TODO (see ROADMAP.md Phase 3): Add S3 / Cloudflare R2 / GCS StorageProvider implementations
# and optional post-publish media cleanup.
class StorageProvider(ABC):
    """Abstract interface for storing and retrieving scheduled post media."""

    @abstractmethod
    async def save(self, data: bytes, extension: str) -> str:
        """Persist media bytes and return a unique storage key."""

    @abstractmethod
    def get_path(self, storage_key: str) -> Path:
        """Return the local filesystem path for a stored object."""

    @abstractmethod
    async def delete(self, storage_key: str) -> None:
        """Delete a stored object if it exists."""


class LocalStorage(StorageProvider):
    """Stores media files on local disk inside `media_dir`."""

    def __init__(self, media_dir: Path) -> None:
        self.media_dir = Path(media_dir)

    async def save(self, data: bytes, extension: str) -> str:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        ext = extension if extension.startswith(".") else f".{extension}"
        storage_key = f"{uuid4().hex}{ext.lower()}"
        target = self.get_path(storage_key)
        target.write_bytes(data)
        return storage_key

    def get_path(self, storage_key: str) -> Path:
        if not storage_key or "/" in storage_key or "\\" in storage_key or ".." in storage_key:
            raise ValueError("Invalid storage key")
        base = self.media_dir.resolve()
        target = (base / storage_key).resolve()
        if not target.is_relative_to(base):
            raise ValueError("Invalid storage key")
        return target

    async def delete(self, storage_key: str) -> None:
        target = self.get_path(storage_key)
        if target.exists():
            target.unlink()
