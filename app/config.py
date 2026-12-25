from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# WARNING: Browser-based comment scanning uses a saved Instagram web session instead of the official API.
# Setting BROWSER_COMMENT_SCAN_INTERVAL_SECONDS below 3600 (1 hour) significantly increases the risk of
# Instagram rate limits, CAPTCHAs, security checkpoints, temporary action blocks, or account bans.
# If you modify this floor or configure a shorter interval, you assume full responsibility for your account.
BROWSER_COMMENT_SCAN_MIN_INTERVAL_SECONDS = 3600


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
    log_file: Path | None = None
    max_upload_bytes: int = 8 * 1024 * 1024

    dev_mode: bool = False
    enable_embedded_worker: bool = True
    worker_poll_interval_seconds: int = 30
    worker_max_retries: int = 3
    worker_base_backoff_seconds: int = 30
    comment_sync_interval_seconds: int = 60
    # WARNING: Opt-in read-only browser comment scanning. Keep disabled unless needed, and never lower
    # the interval below 3600s (1 hour) — doing so risks rate limits, CAPTCHAs, checkpoints, or bans.
    browser_comment_scan_enabled: bool = False
    browser_comment_scan_interval_seconds: int = BROWSER_COMMENT_SCAN_MIN_INTERVAL_SECONDS
    browser_comment_scan_jitter_min_seconds: int = 181
    browser_comment_scan_jitter_max_seconds: int = 1500

    fernet_key: str = ""
    ig_graph_api_version: str = "v27.0"
    ig_graph_api_base_url: str = "https://graph.instagram.com"
    meta_app_id: str = ""
    meta_app_secret: str = ""
    meta_oauth_redirect_uri: str = ""
    ig_oauth_authorize_url: str = "https://www.instagram.com/oauth/authorize"
    ig_oauth_token_url: str = "https://api.instagram.com/oauth/access_token"
    ig_oauth_scopes: str = (
        "instagram_business_basic,"
        "instagram_business_content_publish,"
        "instagram_business_manage_comments"
    )
    token_refresh_window_days: int = 7
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])
    public_base_url: str = "http://localhost:8000"


def get_settings() -> Settings:
    return Settings()


def get_log_file(settings: Settings) -> Path:
    """Return the configured log file path, defaulting under `<data_dir>/logs/`."""
    return settings.log_file if settings.log_file is not None else settings.data_dir / "logs" / "postcue.log"


def get_workspace_mode_file(settings: Settings) -> Path:
    """Return the JSON file storing the active workspace mode (live vs dev)."""
    return settings.data_dir / "workspace_mode.json"


def get_workspace_database_url(settings: Settings, *, is_dev: bool) -> str:
    """Return the SQLite URL for either the live or dev workspace."""
    if not is_dev:
        return settings.database_url
    prefix = "sqlite+aiosqlite:///"
    if settings.database_url.startswith(prefix):
        raw_path = Path(settings.database_url[len(prefix) :])
        dev_path = raw_path.with_name(f"{raw_path.stem}_dev{raw_path.suffix or '.db'}")
        return f"{prefix}{dev_path.as_posix()}"
    return f"{settings.database_url}_dev"


def get_workspace_media_dir(settings: Settings, *, is_dev: bool) -> Path:
    """Return the media directory for either the live or dev workspace."""
    if not is_dev:
        return settings.media_dir
    return settings.media_dir.with_name(f"{settings.media_dir.name}_dev")


def ensure_data_dirs(settings: Settings) -> None:
    """Create runtime data and media directories if they do not exist."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    get_workspace_media_dir(settings, is_dev=True).mkdir(parents=True, exist_ok=True)
    get_log_file(settings).parent.mkdir(parents=True, exist_ok=True)
