from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import AccountType, AutoReplyMode, PostStatus


def local_to_utc(dt: datetime, user_timezone: str) -> datetime:
    """Convert a naive local datetime (in `user_timezone`) or aware datetime to UTC."""
    try:
        tz = ZoneInfo(user_timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown timezone: {user_timezone}") from exc

    if dt.tzinfo is None:
        localized = dt.replace(tzinfo=tz)
    else:
        localized = dt
    return localized.astimezone(timezone.utc)


def _validate_tz(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown IANA timezone: {value}") from exc
    return value


class HealthResponse(BaseModel):
    status: str
    db_ok: bool
    dev_mode: bool


class AppSettingsResponse(BaseModel):
    dev_mode: bool
    meta_app_id: str
    has_meta_app_secret: bool
    public_base_url: str
    meta_oauth_redirect_uri: str
    browser_comment_scan_enabled: bool = False
    browser_comment_scan_interval_seconds: int = 3600
    browser_comment_scan_jitter_min_seconds: int = 181
    browser_comment_scan_jitter_max_seconds: int = 1500


class AppSettingsUpdate(BaseModel):
    dev_mode: bool | None = None
    meta_app_id: str | None = None
    meta_app_secret: str | None = None
    public_base_url: str | None = None
    meta_oauth_redirect_uri: str | None = None
    browser_comment_scan_enabled: bool | None = None
    # WARNING: Minimum 3600s (1 hour). Lowering risks rate limits, CAPTCHAs, checkpoints, or bans.
    browser_comment_scan_interval_seconds: int | None = Field(default=None, ge=3600)
    browser_comment_scan_jitter_min_seconds: int | None = Field(default=None, ge=181)
    browser_comment_scan_jitter_max_seconds: int | None = Field(default=None, ge=181)


class AccountCreate(BaseModel):
    handle: str = Field(..., min_length=1, max_length=255)
    account_type: AccountType = AccountType.PROFESSIONAL_API
    ig_user_id: str | None = Field(default=None, max_length=128)
    access_token: str | None = None
    local_password: str | None = Field(default=None, min_length=4, max_length=256)
    token_expires_at: datetime | None = None
    token_validity_days: int = Field(default=60, ge=1, le=60)
    auto_renew_token: bool = True


class AccountUpdate(BaseModel):
    token_validity_days: int | None = Field(default=None, ge=1, le=60)
    auto_renew_token: bool | None = None
    local_password: str | None = Field(default=None, min_length=4, max_length=256)


class BrowserLoginRequest(BaseModel):
    handle_hint: str | None = Field(default=None, max_length=255)
    local_password: str | None = Field(default=None, min_length=4, max_length=256)
    timeout_seconds: int = Field(default=300, ge=30, le=900)


class BrowserSessionImportRequest(BaseModel):
    handle: str = Field(..., min_length=1, max_length=255)
    storage_state_json: str = Field(..., min_length=2)
    local_password: str | None = Field(default=None, min_length=4, max_length=256)


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    handle: str
    account_type: str
    ig_user_id: str | None
    token_expires_at: datetime | None
    token_validity_days: int
    auto_renew_token: bool
    has_local_password: bool = False
    comments_last_synced_at: datetime | None = None
    comments_last_error: str | None = None
    created_at: datetime


class MediaAssetResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    filename: str
    storage_key: str
    public_url: str | None
    preview_url: str
    mime_type: str
    size_bytes: int
    width: int
    height: int
    created_at: datetime
    warning: str | None = None


class PostCreate(BaseModel):
    account_id: str
    media_asset_id: str
    caption: str = Field(default="", max_length=2200)
    scheduled_at: datetime
    user_timezone: str = Field(default="UTC", min_length=1, max_length=100)
    status: PostStatus = PostStatus.SCHEDULED
    auto_reply_mode: AutoReplyMode = AutoReplyMode.OFF
    auto_reply_keywords: str = Field(default="", max_length=1000)
    auto_reply_message: str = Field(default="", max_length=2200)

    @field_validator("user_timezone")
    @classmethod
    def check_timezone(cls, v: str) -> str:
        return _validate_tz(v)


class PostUpdate(BaseModel):
    caption: str | None = Field(default=None, max_length=2200)
    scheduled_at: datetime | None = None
    user_timezone: str | None = Field(default=None, min_length=1, max_length=100)
    status: PostStatus | None = None
    auto_reply_mode: AutoReplyMode | None = None
    auto_reply_keywords: str | None = Field(default=None, max_length=1000)
    auto_reply_message: str | None = Field(default=None, max_length=2200)

    @field_validator("user_timezone")
    @classmethod
    def check_timezone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_tz(v)


class PublishAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    post_id: str
    attempt_number: int
    publisher_type: str
    status: str
    response_payload: str
    created_at: datetime


class PostResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    account_id: str
    media_asset_id: str
    caption: str
    scheduled_at: datetime
    user_timezone: str
    status: PostStatus
    ig_container_id: str | None
    ig_media_id: str | None
    ig_post_url: str | None = None
    auto_reply_mode: AutoReplyMode
    auto_reply_keywords: str
    auto_reply_message: str
    retry_count: int
    next_retry_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class PostDetailResponse(PostResponse):
    attempts: list[PublishAttemptResponse] = Field(default_factory=list)


class CaptionTemplateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=2200)


class CaptionTemplateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    content: str
    created_at: datetime


class CommentReplyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    text: str
    trigger: str
    status: str
    ig_reply_id: str | None
    error_message: str | None
    created_at: datetime
    sent_at: datetime | None


class ThreadCommentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    ig_comment_id: str
    author_username: str
    author_ig_user_id: str | None
    text: str
    like_count: int
    ig_created_at: datetime | None


class CommentResponse(BaseModel):
    id: str
    account_id: str
    account_handle: str
    account_has_local_password: bool
    post_id: str | None
    post_caption: str
    post_media_asset_id: str | None
    ig_media_id: str | None
    ig_comment_id: str
    author_username: str
    author_ig_user_id: str | None
    text: str
    like_count: int
    ig_created_at: datetime | None
    fetched_at: datetime
    is_read: bool
    is_answered: bool
    is_own_comment: bool
    source: str
    thread_replies: list[ThreadCommentResponse] = Field(default_factory=list)
    account_reply: CommentReplyResponse | None = None


class CommentReplyCreate(BaseModel):
    text: str = Field(..., min_length=1, max_length=2200)

    @field_validator("text")
    @classmethod
    def strip_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Reply text cannot be empty.")
        return cleaned


class CommentUpdate(BaseModel):
    is_read: bool


class CommentSyncError(BaseModel):
    account_id: str
    handle: str
    error: str


class CommentSyncResponse(BaseModel):
    synced_posts: int = 0
    new_comments: int = 0
    auto_replies_sent: int = 0
    errors: list[CommentSyncError] = Field(default_factory=list)


class CommentCountsResponse(BaseModel):
    total: int = 0
    unanswered: int = 0
    unread: int = 0


class BrowserCommentScanStatusResponse(BaseModel):
    enabled: bool
    dev_mode: bool
    interval_seconds: int = 3600
    last_run_at: datetime | None = None
    next_allowed_at: datetime | None = None
    cooldown_remaining_seconds: int = 0
    can_force_refresh: bool = True
    requires_dev_consent: bool = False


class ForceBrowserCommentScanRequest(BaseModel):
    accept_consequences: bool = False


class ForceBrowserCommentScanResponse(BaseModel):
    scanned_posts: int = 0
    new_comments: int = 0
    skipped_posts: int = 0
    errors: int = 0
    last_run_at: datetime
    next_allowed_at: datetime
    cooldown_remaining_seconds: int
    delay_seconds: int


class DevInstagramCommentCreate(BaseModel):
    author_username: str = Field(default="dev_visitor", max_length=100)
    text: str = Field(..., min_length=1, max_length=2200)

    @field_validator("author_username")
    @classmethod
    def clean_username(cls, v: str) -> str:
        cleaned = (v or "").strip().lstrip("@")
        return cleaned or "dev_visitor"

    @field_validator("text")
    @classmethod
    def strip_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Comment text cannot be empty.")
        return cleaned


class DevInstagramPostResponse(BaseModel):
    id: str
    account_id: str
    account_handle: str
    caption: str
    media_asset_id: str
    ig_media_id: str
    published_at: datetime | None = None
    auto_reply_mode: AutoReplyMode
    auto_reply_keywords: str
    auto_reply_message: str
    comments: list[CommentResponse] = Field(default_factory=list)
