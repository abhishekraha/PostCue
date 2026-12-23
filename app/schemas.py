from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import AccountType, PostStatus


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
    mock_publish: bool


class AccountCreate(BaseModel):
    handle: str = Field(..., min_length=1, max_length=255)
    account_type: AccountType = AccountType.PROFESSIONAL_API
    ig_user_id: str | None = Field(default=None, max_length=128)
    access_token: str | None = None
    token_expires_at: datetime | None = None
    token_validity_days: int = Field(default=60, ge=1, le=60)
    auto_renew_token: bool = True


class AccountUpdate(BaseModel):
    token_validity_days: int | None = Field(default=None, ge=1, le=60)
    auto_renew_token: bool | None = None


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    handle: str
    account_type: str
    ig_user_id: str | None
    token_expires_at: datetime | None
    token_validity_days: int
    auto_renew_token: bool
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


class PostCreate(BaseModel):
    account_id: str
    media_asset_id: str
    caption: str = Field(default="", max_length=2200)
    scheduled_at: datetime
    user_timezone: str = Field(default="UTC", min_length=1, max_length=100)

    @field_validator("user_timezone")
    @classmethod
    def check_timezone(cls, v: str) -> str:
        return _validate_tz(v)


class PostUpdate(BaseModel):
    caption: str | None = Field(default=None, max_length=2200)
    scheduled_at: datetime | None = None
    user_timezone: str | None = Field(default=None, min_length=1, max_length=100)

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
    retry_count: int
    next_retry_at: datetime | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class PostDetailResponse(PostResponse):
    attempts: list[PublishAttemptResponse] = Field(default_factory=list)
