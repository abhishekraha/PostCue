from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid4())


class AccountType(str, Enum):
    PROFESSIONAL_API = "PROFESSIONAL_API"
    PERSONAL_BROWSER = "PERSONAL_BROWSER"


class AutoReplyMode(str, Enum):
    OFF = "OFF"
    KEYWORDS = "KEYWORDS"
    ALL = "ALL"


class CommentReplyStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"


class CommentReplyTrigger(str, Enum):
    MANUAL = "MANUAL"
    AUTO_KEYWORD = "AUTO_KEYWORD"
    AUTO_ALL = "AUTO_ALL"
    SYNCED = "SYNCED"


class PostStatus(str, Enum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    PROCESSING_CONTAINER = "PROCESSING_CONTAINER"
    CONTAINER_READY = "CONTAINER_READY"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    DELETED = "DELETED"
    CANCELLED = "CANCELLED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_TERMINAL = "FAILED_TERMINAL"


class Base(DeclarativeBase):
    pass


class SocialAccount(Base):
    __tablename__ = "social_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    handle: Mapped[str] = mapped_column(String(255), nullable=False)
    account_type: Mapped[str] = mapped_column(
        String(50), nullable=False, default=AccountType.PROFESSIONAL_API.value
    )
    ig_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    encrypted_access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    local_password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    token_validity_days: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    auto_renew_token: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    comments_last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    comments_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    posts: Mapped[list[ScheduledPost]] = relationship(back_populates="account")


class MediaAsset(Base):
    __tablename__ = "media_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    public_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ScheduledPost(Base):
    __tablename__ = "scheduled_posts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    account_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("social_accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    media_asset_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("media_assets.id", ondelete="RESTRICT"), nullable=False
    )
    caption: Mapped[str] = mapped_column(Text, nullable=False, default="")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    user_timezone: Mapped[str] = mapped_column(String(100), nullable=False, default="UTC")
    status: Mapped[str] = mapped_column(
        String(40), nullable=False, default=PostStatus.SCHEDULED.value, index=True
    )
    ig_container_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ig_media_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auto_reply_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AutoReplyMode.OFF.value
    )
    auto_reply_keywords: Mapped[str] = mapped_column(Text, nullable=False, default="")
    auto_reply_message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
    account: Mapped[SocialAccount] = relationship(back_populates="posts")
    media_asset: Mapped[MediaAsset] = relationship()
    attempts: Mapped[list[PublishAttempt]] = relationship(
        back_populates="post",
        order_by="PublishAttempt.attempt_number",
    )


class PublishAttempt(Base):
    __tablename__ = "publish_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    post_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("scheduled_posts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    publisher_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    response_payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    post: Mapped[ScheduledPost] = relationship(back_populates="attempts")


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class CaptionTemplate(Base):
    __tablename__ = "caption_templates"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class IgComment(Base):
    __tablename__ = "ig_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    account_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("social_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    post_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("scheduled_posts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    ig_media_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    ig_comment_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    parent_ig_comment_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    author_username: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    author_ig_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    like_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ig_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="graph_api")
    raw_payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    account: Mapped[SocialAccount] = relationship()
    post: Mapped[ScheduledPost | None] = relationship()
    replies: Mapped[list[CommentReply]] = relationship(
        back_populates="comment",
        order_by="CommentReply.created_at",
    )


class CommentReply(Base):
    __tablename__ = "comment_replies"
    __table_args__ = (UniqueConstraint("comment_id", name="uq_comment_replies_comment_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    comment_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ig_comments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("social_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, default=CommentReplyTrigger.MANUAL.value)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=CommentReplyStatus.PENDING.value)
    ig_reply_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    comment: Mapped[IgComment] = relationship(back_populates="replies")
    account: Mapped[SocialAccount] = relationship()
