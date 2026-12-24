from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import (
    AccountType,
    AutoReplyMode,
    CommentReply,
    CommentReplyStatus,
    CommentReplyTrigger,
    IgComment,
    PostStatus,
    ScheduledPost,
    SocialAccount,
    new_uuid,
    utcnow,
)
from app.publishers.base import Publisher, TerminalPublishError, TransientPublishError
from app.security import TokenCipher

logger = logging.getLogger(__name__)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_keywords(raw: str | None) -> list[str]:
    """Split comma-separated keywords into normalized, de-duplicated substrings."""
    keywords: list[str] = []
    for piece in (raw or "").split(","):
        cleaned = piece.strip().lower()
        if cleaned and cleaned not in keywords:
            keywords.append(cleaned)
    return keywords


def matches_keywords(text: str | None, keywords: list[str]) -> bool:
    haystack = (text or "").lower()
    return any(keyword in haystack for keyword in keywords if keyword)


def validate_auto_reply_settings(mode: str, keywords: str, message: str) -> None:
    """Validate per-post auto-reply configuration, raising ValueError on invalid input."""
    normalized_mode = (mode or AutoReplyMode.OFF.value).upper()
    if normalized_mode not in {m.value for m in AutoReplyMode}:
        raise ValueError(f"Unknown auto-reply mode: {mode}")
    if normalized_mode == AutoReplyMode.OFF.value:
        return
    if not (message or "").strip():
        raise ValueError("An auto-reply message is required when auto-reply is enabled.")
    if normalized_mode == AutoReplyMode.KEYWORDS.value and not parse_keywords(keywords):
        raise ValueError("Add at least one keyword when using keyword auto-replies.")


def is_own_author(comment: IgComment, account: SocialAccount) -> bool:
    if comment.author_ig_user_id and account.ig_user_id:
        return comment.author_ig_user_id == account.ig_user_id
    handle = (account.handle or "").strip().lstrip("@").lower()
    username = (comment.author_username or "").strip().lstrip("@").lower()
    return bool(handle and username and handle == username)


def _parse_ig_timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            raw = str(value).strip()
            if raw.endswith("Z"):
                raw = f"{raw[:-1]}+00:00"
            parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OSError, TypeError, OverflowError):
        return None


def _author_fields(raw: dict[str, Any]) -> tuple[str, str | None]:
    from_data = raw.get("from") if isinstance(raw.get("from"), dict) else {}
    username = str(raw.get("username") or from_data.get("username") or "").strip().lstrip("@")
    author_id = str(from_data.get("id") or raw.get("from_id") or raw.get("author_id") or "").strip() or None
    return username or "instagram_user", author_id


def _is_raw_own_author(raw: dict[str, Any], account: SocialAccount) -> bool:
    _, author_id = _author_fields(raw)
    if author_id and account.ig_user_id:
        return author_id == account.ig_user_id
    username, _ = _author_fields(raw)
    handle = (account.handle or "").strip().lstrip("@").lower()
    return bool(handle and username and username.lower() == handle)


def friendly_comment_error(exc: Exception) -> str:
    payload = getattr(exc, "payload", None)
    error_obj = payload.get("error") if isinstance(payload, dict) else None
    message = str(exc)
    code: Any = None
    if isinstance(error_obj, dict):
        code = error_obj.get("code")
        message = str(error_obj.get("message") or message)
    elif isinstance(error_obj, str):
        message = error_obj
    lowered = message.lower()
    if code in {10, 200} or "permission" in lowered or "scope" in lowered:
        return (
            "Instagram comment permission missing. Reconnect this account to grant "
            "instagram_business_manage_comments."
        )
    if code == 190 or "access token" in lowered or "session has expired" in lowered:
        return "Instagram access token is invalid or expired. Reconnect this account."
    return message or str(exc)


async def upsert_comments(
    session: AsyncSession,
    *,
    post: ScheduledPost,
    account: SocialAccount,
    raw_comments: list[dict[str, Any]],
    source: str,
    now: datetime | None = None,
) -> int:
    """Upsert fetched root comments and nested replies; return the number of new rows."""
    current = _ensure_utc(now or utcnow())
    entries: list[tuple[dict[str, Any], str | None]] = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        root_id = str(item.get("id") or "").strip()
        if not root_id:
            continue
        entries.append((item, None))
        replies_container = item.get("replies")
        if isinstance(replies_container, dict):
            nested = replies_container.get("data") or []
        elif isinstance(replies_container, list):
            nested = replies_container
        else:
            nested = []
        for nested_item in nested:
            if not isinstance(nested_item, dict):
                continue
            nested_id = str(nested_item.get("id") or "").strip()
            if nested_id:
                entries.append((nested_item, root_id))

    all_ids = [str(raw.get("id")).strip() for raw, _ in entries]
    existing: dict[str, IgComment] = {}
    if all_ids:
        existing = {
            row.ig_comment_id: row
            for row in (
                await session.execute(select(IgComment).where(IgComment.ig_comment_id.in_(all_ids)))
            )
            .scalars()
            .all()
        }

    new_count = 0
    for raw, parent_ig_comment_id in entries:
        ig_comment_id = str(raw.get("id")).strip()
        username, author_id = _author_fields(raw)
        text = str(raw.get("text") or "")
        try:
            like_count = int(raw.get("like_count") or 0)
        except (TypeError, ValueError):
            like_count = 0
        ig_created_at = _parse_ig_timestamp(raw.get("timestamp"))
        raw_json = json.dumps(raw, default=str)
        comment = existing.get(ig_comment_id)
        if comment is None:
            comment = IgComment(
                id=new_uuid(),
                account_id=account.id,
                post_id=post.id,
                ig_media_id=post.ig_media_id,
                ig_comment_id=ig_comment_id,
                parent_ig_comment_id=parent_ig_comment_id,
                author_username=username,
                author_ig_user_id=author_id,
                text=text,
                like_count=like_count,
                ig_created_at=ig_created_at,
                fetched_at=current,
                is_read=False,
                source=source,
                raw_payload=raw_json,
            )
            session.add(comment)
            existing[ig_comment_id] = comment
            new_count += 1
        else:
            comment.account_id = account.id
            comment.post_id = post.id
            comment.ig_media_id = post.ig_media_id
            comment.parent_ig_comment_id = parent_ig_comment_id
            comment.author_username = username
            comment.author_ig_user_id = author_id
            comment.text = text
            comment.like_count = like_count
            if ig_created_at is not None:
                comment.ig_created_at = ig_created_at
            comment.fetched_at = current
            comment.source = source
            comment.raw_payload = raw_json

    await session.flush()

    # Reflect replies already made by the connected account so unanswered detection stays accurate.
    root_comments = {
        ig_comment_id: comment
        for ig_comment_id, comment in existing.items()
        if comment.parent_ig_comment_id is None
    }
    root_db_ids = [comment.id for comment in root_comments.values()]
    existing_replies: dict[str, CommentReply] = {}
    if root_db_ids:
        existing_replies = {
            reply.comment_id: reply
            for reply in (
                await session.execute(
                    select(CommentReply).where(CommentReply.comment_id.in_(root_db_ids))
                )
            )
            .scalars()
            .all()
        }

    for raw, parent_ig_comment_id in entries:
        if parent_ig_comment_id is None:
            continue
        if not _is_raw_own_author(raw, account):
            continue
        root_comment = root_comments.get(parent_ig_comment_id)
        if root_comment is None:
            continue
        reply_id_text = str(raw.get("id") or "").strip()
        sent_at = _parse_ig_timestamp(raw.get("timestamp")) or current
        reply_text = str(raw.get("text") or "")
        existing_reply = existing_replies.get(root_comment.id)
        if existing_reply is None:
            reply = CommentReply(
                id=new_uuid(),
                comment_id=root_comment.id,
                account_id=account.id,
                text=reply_text,
                trigger=CommentReplyTrigger.SYNCED.value,
                status=CommentReplyStatus.SENT.value,
                ig_reply_id=reply_id_text,
                error_message=None,
                created_at=sent_at,
                sent_at=sent_at,
            )
            session.add(reply)
            existing_replies[root_comment.id] = reply
        elif existing_reply.status == CommentReplyStatus.FAILED.value:
            existing_reply.status = CommentReplyStatus.SENT.value
            existing_reply.ig_reply_id = existing_reply.ig_reply_id or reply_id_text
            existing_reply.error_message = None
            existing_reply.sent_at = sent_at
        elif not existing_reply.ig_reply_id:
            existing_reply.ig_reply_id = reply_id_text

    return new_count


async def _record_account_sync_result(
    session_maker: async_sessionmaker[AsyncSession],
    account_id: str,
    *,
    synced_at: datetime | None,
    error: str | None,
) -> None:
    async with session_maker() as session:
        account = await session.get(SocialAccount, account_id)
        if account is None:
            return
        if synced_at is not None:
            account.comments_last_synced_at = synced_at
        account.comments_last_error = error
        await session.commit()


async def deliver_comment_reply(
    session_maker: async_sessionmaker[AsyncSession],
    reply_id: str,
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    now: datetime | None = None,
) -> bool:
    """Send a persisted PENDING reply through the publisher and update its status."""
    current = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        stmt = (
            select(CommentReply)
            .options(selectinload(CommentReply.comment).selectinload(IgComment.account))
            .where(CommentReply.id == reply_id)
        )
        reply = (await session.execute(stmt)).scalar_one_or_none()
        if reply is None or reply.comment is None:
            return False
        comment = reply.comment
        account = comment.account
        ig_comment_id = comment.ig_comment_id
        message = reply.text
        account_type = account.account_type
        token = cipher.decrypt(account.encrypted_access_token) if account.encrypted_access_token else None

    dev_mode = bool(getattr(publisher, "dev_mode", False))
    api_reply_id: str | None = None
    error: str | None = None
    if not dev_mode and account_type != AccountType.PROFESSIONAL_API.value:
        error = "Comment replies require a professional API account in live mode."
    elif not dev_mode and not token:
        error = "Instagram access token is missing. Reconnect this account."
    else:
        try:
            result = await publisher.reply_to_comment(  # type: ignore[attr-defined]
                ig_comment_id=ig_comment_id,
                access_token=token,
                message=message,
            )
            api_reply_id = result.reply_id
        except (TerminalPublishError, TransientPublishError) as exc:
            error = friendly_comment_error(exc)
            logger.warning("Comment reply failed comment_id=%s error=%s", ig_comment_id, error)
        except Exception as exc:  # pragma: no cover - defensive logging
            logger.exception("Unexpected error while replying to comment %s", ig_comment_id)
            error = str(exc)

    sent = error is None
    async with session_maker() as session:
        stored = await session.get(CommentReply, reply_id)
        if stored is None:
            return sent
        stored.status = CommentReplyStatus.SENT.value if sent else CommentReplyStatus.FAILED.value
        stored.ig_reply_id = api_reply_id if sent else None
        stored.error_message = error
        stored.sent_at = current if sent else None
        await session.commit()
    return sent


async def process_post_auto_replies(
    session_maker: async_sessionmaker[AsyncSession],
    post_id: str,
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    now: datetime | None = None,
) -> int:
    """Send configured auto-replies to unanswered root-level comments on a single post."""
    current = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.account))
            .where(ScheduledPost.id == post_id)
        )
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post is None or post.account is None:
            return 0
        mode = (post.auto_reply_mode or AutoReplyMode.OFF.value).upper()
        message = (post.auto_reply_message or "").strip()
        keywords = parse_keywords(post.auto_reply_keywords)
        account = post.account
        if mode == AutoReplyMode.OFF.value or not message:
            return 0
        if mode == AutoReplyMode.KEYWORDS.value and not keywords:
            return 0
        if not bool(getattr(publisher, "dev_mode", False)) and account.account_type != AccountType.PROFESSIONAL_API.value:
            return 0
        token = cipher.decrypt(account.encrypted_access_token) if account.encrypted_access_token else None
        if not bool(getattr(publisher, "dev_mode", False)) and not token:
            return 0
        roots = list(
            (
                await session.execute(
                    select(IgComment)
                    .where(
                        IgComment.post_id == post_id,
                        IgComment.parent_ig_comment_id.is_(None),
                    )
                    .order_by(IgComment.ig_created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        if not roots:
            return 0
        root_ids = [comment.id for comment in roots]
        existing_reply_comment_ids = set(
            (
                await session.execute(
                    select(CommentReply.comment_id).where(CommentReply.comment_id.in_(root_ids))
                )
            )
            .scalars()
            .all()
        )

    sent_count = 0
    for comment in roots:
        if comment.id in existing_reply_comment_ids:
            continue
        if is_own_author(comment, account):
            continue
        if mode == AutoReplyMode.KEYWORDS.value:
            if not matches_keywords(comment.text, keywords):
                continue
            trigger = CommentReplyTrigger.AUTO_KEYWORD.value
        elif mode == AutoReplyMode.ALL.value:
            trigger = CommentReplyTrigger.AUTO_ALL.value
        else:
            continue

        reply_id = new_uuid()
        reply = CommentReply(
            id=reply_id,
            comment_id=comment.id,
            account_id=account.id,
            text=message,
            trigger=trigger,
            status=CommentReplyStatus.PENDING.value,
            created_at=current,
        )
        async with session_maker() as claim_session:
            claim_session.add(reply)
            try:
                await claim_session.commit()
            except IntegrityError:
                await claim_session.rollback()
                continue
        existing_reply_comment_ids.add(comment.id)
        if await deliver_comment_reply(
            session_maker,
            reply_id,
            publisher=publisher,
            cipher=cipher,
            now=current,
        ):
            sent_count += 1
    return sent_count


async def sync_post_comments(
    session_maker: async_sessionmaker[AsyncSession],
    post_id: str,
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch and store comments for one published post, then run its auto-reply rules."""
    current = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        stmt = (
            select(ScheduledPost)
            .options(selectinload(ScheduledPost.account))
            .where(ScheduledPost.id == post_id)
        )
        post = (await session.execute(stmt)).scalar_one_or_none()
        if post is None or post.account is None:
            return {"synced": False, "new_comments": 0, "auto_replies_sent": 0}
        if post.status != PostStatus.PUBLISHED.value or not post.ig_media_id:
            return {"synced": False, "new_comments": 0, "auto_replies_sent": 0}
        account = post.account
        ig_media_id = post.ig_media_id
        account_id = account.id
        handle = account.handle
        dev_mode = bool(getattr(publisher, "dev_mode", False))
        if not dev_mode and account.account_type != AccountType.PROFESSIONAL_API.value:
            message = "Live comment sync requires a professional API account."
            await _record_account_sync_result(session_maker, account_id, synced_at=None, error=message)
            return {
                "synced": False,
                "new_comments": 0,
                "auto_replies_sent": 0,
                "account_id": account_id,
                "handle": handle,
                "error": message,
            }
        token = cipher.decrypt(account.encrypted_access_token) if account.encrypted_access_token else None

    list_comments = getattr(publisher, "list_comments", None)
    if list_comments is None:
        return {"synced": False, "new_comments": 0, "auto_replies_sent": 0}
    try:
        raw_comments = await list_comments(ig_media_id=ig_media_id, access_token=token)
    except (TerminalPublishError, TransientPublishError) as exc:
        message = friendly_comment_error(exc)
        logger.warning("Comment sync failed post_id=%s ig_media_id=%s error=%s", post_id, ig_media_id, message)
        await _record_account_sync_result(session_maker, account_id, synced_at=None, error=message)
        return {
            "synced": False,
            "new_comments": 0,
            "auto_replies_sent": 0,
            "account_id": account_id,
            "handle": handle,
            "error": message,
        }
    except Exception as exc:  # pragma: no cover - defensive logging
        logger.exception("Unexpected error syncing comments for post %s", post_id)
        message = str(exc)
        await _record_account_sync_result(session_maker, account_id, synced_at=None, error=message)
        return {
            "synced": False,
            "new_comments": 0,
            "auto_replies_sent": 0,
            "account_id": account_id,
            "handle": handle,
            "error": message,
        }

    source_text = "dev" if dev_mode else "graph_api"
    async with session_maker() as session:
        post_db = await session.get(ScheduledPost, post_id)
        account_db = await session.get(SocialAccount, account_id)
        if post_db is None or account_db is None:
            return {"synced": False, "new_comments": 0, "auto_replies_sent": 0}
        new_comments = await upsert_comments(
            session,
            post=post_db,
            account=account_db,
            raw_comments=raw_comments,
            source=source_text,
            now=current,
        )
        account_db.comments_last_synced_at = current
        account_db.comments_last_error = None
        await session.commit()

    auto_replies_sent = await process_post_auto_replies(
        session_maker,
        post_id,
        publisher=publisher,
        cipher=cipher,
        now=current,
    )
    return {
        "synced": True,
        "new_comments": new_comments,
        "auto_replies_sent": auto_replies_sent,
    }


async def sync_all_post_comments(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    publisher: Publisher,
    cipher: TokenCipher,
    settings: Settings | None = None,
    account_ids: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sync comments for all published posts with an Instagram media id."""
    current = _ensure_utc(now or utcnow())
    async with session_maker() as session:
        stmt = select(ScheduledPost).where(
            ScheduledPost.status == PostStatus.PUBLISHED.value,
            ScheduledPost.ig_media_id.is_not(None),
        )
        if account_ids is not None:
            if not account_ids:
                return {"synced_posts": 0, "new_comments": 0, "auto_replies_sent": 0, "errors": []}
            stmt = stmt.where(ScheduledPost.account_id.in_(account_ids))
        posts = list((await session.execute(stmt)).scalars().all())
        post_ids = [post.id for post in posts]

    summary: dict[str, Any] = {
        "synced_posts": 0,
        "new_comments": 0,
        "auto_replies_sent": 0,
        "errors": [],
    }
    seen_errors: set[tuple[str, str]] = set()
    for post_id in post_ids:
        result = await sync_post_comments(
            session_maker,
            post_id,
            publisher=publisher,
            cipher=cipher,
            now=current,
        )
        if result.get("synced"):
            summary["synced_posts"] += 1
            summary["new_comments"] += int(result.get("new_comments", 0))
            summary["auto_replies_sent"] += int(result.get("auto_replies_sent", 0))
        error = result.get("error")
        if error:
            account_id = str(result.get("account_id") or "")
            key = (account_id, str(error))
            if key not in seen_errors:
                seen_errors.add(key)
                summary["errors"].append(
                    {
                        "account_id": account_id,
                        "handle": str(result.get("handle") or ""),
                        "error": str(error),
                    }
                )
    return summary
