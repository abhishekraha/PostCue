from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    database_url: str = "sqlite+aiosqlite:///./data/postcue.db"
    data_dir: Path = Path("./data")
    media_dir: Path = Path("./data/media")
    max_upload_bytes: int = 8 * 1024 * 1024

    mock_publish: bool = True
    enable_embedded_worker: bool = True
    worker_poll_interval_seconds: int = 30
    worker_max_retries: int = 3
    worker_base_backoff_seconds: int = 30

    fernet_key: str = ""
    ig_graph_api_version: str = "v27.0"
    ig_graph_api_base_url: str = "https://graph.instagram.com"
    meta_app_id: str = ""
    meta_app_secret: str = ""
    meta_oauth_redirect_uri: str = ""
    ig_oauth_authorize_url: str = "https://www.instagram.com/oauth/authorize"
    ig_oauth_token_url: str = "https://api.instagram.com/oauth/access_token"
    ig_oauth_scopes: str = "instagram_business_basic,instagram_business_content_publish"
    token_refresh_window_days: int = 7
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    public_base_url: str = "http://localhost:8000"


def get_settings() -> Settings:
    return Settings()


def ensure_data_dirs(settings: Settings) -> None:
    """Create runtime data and media directories if they do not exist."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
