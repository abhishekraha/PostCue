from io import BytesIO
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select

from app.comments import matches_keywords, parse_keywords, validate_auto_reply_settings
from app.config import Settings
from app.main import create_app
from app.models import CommentReply
from app.publishers.base import TerminalPublishError
from app.publishers.graph_api import GraphApiPublisher
from app.security import generate_fernet_key


def _make_jpeg_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 64), color=(120, 170, 220)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        data_dir=data_dir,
        media_dir=data_dir / "media",
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'comments.db').as_posix()}",
        enable_embedded_worker=False,
        dev_mode=True,
        fernet_key=generate_fernet_key(),
    )


async def _create_account(client: AsyncClient, handle: str = "@creator", password: str | None = "pw1234") -> dict:
    payload: dict = {"handle": handle}
    if password:
        payload["local_password"] = password
    res = await client.post("/api/accounts", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


async def _upload_media(client: AsyncClient) -> dict:
    res = await client.post(
        "/api/media",
        files={"file": ("shot.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _create_post(client: AsyncClient, account_id: str, media_id: str, password: str, **extra) -> dict:
    payload = {
        "account_id": account_id,
        "media_asset_id": media_id,
        "caption": "Launch post",
        "scheduled_at": "2026-12-25T10:00:00",
        "user_timezone": "UTC",
    }
    payload.update(extra)
    res = await client.post("/api/posts", json=payload, headers={"X-Account-Password": password})
    assert res.status_code == 201, res.text
    return res.json()


@pytest.mark.asyncio
async def test_dev_comment_inbox_filters_manual_reply_and_password(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    headers = {"X-Account-Password": "pw1234"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            account = await _create_account(client)
            media = await _upload_media(client)
            post = await _create_post(client, account["id"], media["id"], "pw1234", auto_reply_mode="OFF")

            pub = await client.post(f"/api/posts/{post['id']}/publish-now", headers=headers)
            assert pub.status_code == 200
            assert pub.json()["status"] == "PUBLISHED"

            unanswered = (await client.get("/api/comments")).json()
            assert len(unanswered) == 3
            assert all(not item["is_answered"] for item in unanswered)
            thread_root = next(item for item in unanswered if item["thread_replies"])
            assert len(thread_root["thread_replies"]) == 1
            assert thread_root["account_handle"] == "@creator"

            counts = (await client.get("/api/comments/counts")).json()
            assert counts == {"total": 3, "unanswered": 3, "unread": 3}

            assert len((await client.get("/api/comments?filter=all")).json()) == 3
            assert len((await client.get("/api/comments?filter=unread")).json()) == 3
            searched = (await client.get("/api/comments?filter=all&search=price")).json()
            assert len(searched) == 1
            assert "price" in searched[0]["text"].lower()

            nested_id = thread_root["thread_replies"][0]["id"]
            nested_reply = await client.post(
                f"/api/comments/{nested_id}/reply",
                json={"text": "Nested"},
                headers=headers,
            )
            assert nested_reply.status_code == 409

            target = unanswered[1]
            assert (await client.post(f"/api/comments/{target['id']}/reply", json={"text": "Hi"})).status_code == 401
            replied = await client.post(
                f"/api/comments/{target['id']}/reply",
                json={"text": "Thanks for asking!"},
                headers=headers,
            )
            assert replied.status_code == 201, replied.text
            replied_body = replied.json()
            assert replied_body["is_answered"] is True
            assert replied_body["is_read"] is True
            assert replied_body["account_reply"]["trigger"] == "MANUAL"
            assert replied_body["account_reply"]["status"] == "SENT"
            assert replied_body["account_reply"]["ig_reply_id"].startswith("dev_reply_")

            duplicate = await client.post(
                f"/api/comments/{target['id']}/reply",
                json={"text": "Second attempt"},
                headers=headers,
            )
            assert duplicate.status_code == 409

            assert len((await client.get("/api/comments")).json()) == 2
            counts = (await client.get("/api/comments/counts")).json()
            assert counts == {"total": 3, "unanswered": 2, "unread": 2}

            second = next(item for item in unanswered if item["id"] != target["id"])
            assert (await client.patch(f"/api/comments/{second['id']}", json={"is_read": True})).status_code == 401
            marked = await client.patch(
                f"/api/comments/{second['id']}",
                json={"is_read": True},
                headers=headers,
            )
            assert marked.status_code == 200
            assert marked.json()["is_read"] is True

            # Protected accounts need a password for sync; global sync without a password skips them.
            skipped = await client.post("/api/comments/sync")
            assert skipped.status_code == 200
            assert skipped.json()["synced_posts"] == 0
            assert (await client.post(f"/api/comments/sync?account_id={account['id']}")).status_code == 401
            synced = await client.post(f"/api/comments/sync?account_id={account['id']}", headers=headers)
            assert synced.status_code == 200
            sync_body = synced.json()
            assert sync_body == {
                "synced_posts": 1,
                "new_comments": 0,
                "auto_replies_sent": 0,
                "errors": [],
            }
            accounts = (await client.get("/api/accounts")).json()
            assert accounts[0]["comments_last_synced_at"] is not None
            assert accounts[0]["comments_last_error"] is None


@pytest.mark.asyncio
async def test_per_post_auto_reply_keywords_all_and_validation(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    headers = {"X-Account-Password": "pw1234"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            account = await _create_account(client)
            media = await _upload_media(client)

            invalid_keywords = await client.post(
                "/api/posts",
                json={
                    "account_id": account["id"],
                    "media_asset_id": media["id"],
                    "caption": "Bad",
                    "scheduled_at": "2026-12-25T10:00:00",
                    "user_timezone": "UTC",
                    "auto_reply_mode": "KEYWORDS",
                    "auto_reply_keywords": "",
                    "auto_reply_message": "Hello",
                },
                headers=headers,
            )
            assert invalid_keywords.status_code == 422

            invalid_message = await client.post(
                "/api/posts",
                json={
                    "account_id": account["id"],
                    "media_asset_id": media["id"],
                    "caption": "Bad",
                    "scheduled_at": "2026-12-25T10:00:00",
                    "user_timezone": "UTC",
                    "auto_reply_mode": "ALL",
                    "auto_reply_message": "   ",
                },
                headers=headers,
            )
            assert invalid_message.status_code == 422

            post = await _create_post(
                client,
                account["id"],
                media["id"],
                "pw1234",
                auto_reply_mode="KEYWORDS",
                auto_reply_keywords="price, LINK",
                auto_reply_message="See link in bio!",
            )
            assert post["auto_reply_mode"] == "KEYWORDS"
            assert post["auto_reply_keywords"] == "price, LINK"

            pub = await client.post(f"/api/posts/{post['id']}/publish-now", headers=headers)
            assert pub.status_code == 200
            comments = (await client.get("/api/comments?filter=all")).json()
            assert len(comments) == 3
            answered = [item for item in comments if item["is_answered"]]
            assert len(answered) == 2
            for item in answered:
                assert item["account_reply"]["trigger"] == "AUTO_KEYWORD"
                assert item["account_reply"]["status"] == "SENT"
                assert item["account_reply"]["text"] == "See link in bio!"
            remaining = next(item for item in comments if not item["is_answered"])
            assert "love this post" in remaining["text"].lower()

            # Password is required to update auto-reply configuration on a published post.
            assert (
                await client.patch(
                    f"/api/posts/{post['id']}",
                    json={"auto_reply_mode": "ALL", "auto_reply_message": "Thanks everyone!"},
                )
            ).status_code == 401

            switched = await client.patch(
                f"/api/posts/{post['id']}",
                json={"auto_reply_mode": "ALL", "auto_reply_message": "Thanks everyone!"},
                headers=headers,
            )
            assert switched.status_code == 200
            assert switched.json()["auto_reply_mode"] == "ALL"

            comments = (await client.get("/api/comments?filter=all")).json()
            assert all(item["is_answered"] for item in comments)
            by_id = {item["id"]: item for item in comments}
            remaining_after = by_id[remaining["id"]]
            assert remaining_after["account_reply"]["trigger"] == "AUTO_ALL"
            assert remaining_after["account_reply"]["text"] == "Thanks everyone!"

            # Changing auto-reply settings again must not add a second reply.
            again = await client.patch(
                f"/api/posts/{post['id']}",
                json={"auto_reply_mode": "ALL", "auto_reply_message": "One reply max"},
                headers=headers,
            )
            assert again.status_code == 200
            comments_again = {item["id"]: item for item in (await client.get("/api/comments?filter=all")).json()}
            assert comments_again[remaining["id"]]["account_reply"]["text"] == "Thanks everyone!"

            manual_on_answered = await client.post(
                f"/api/comments/{remaining['id']}/reply",
                json={"text": "Manual override"},
                headers=headers,
            )
            assert manual_on_answered.status_code == 409

            async with app.state.session_maker() as session:
                reply_count = (
                    await session.execute(select(func.count()).select_from(CommentReply))
                ).scalar_one()
            assert reply_count == 3


@pytest.mark.asyncio
async def test_failed_manual_reply_can_be_retried_without_duplicate_row(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    headers = {"X-Account-Password": "pw1234"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            account = await _create_account(client)
            media = await _upload_media(client)
            post = await _create_post(client, account["id"], media["id"], "pw1234", auto_reply_mode="OFF")
            assert (await client.post(f"/api/posts/{post['id']}/publish-now", headers=headers)).status_code == 200
            comments = (await client.get("/api/comments")).json()
            target = comments[0]

            publisher = app.state.publisher
            original_reply = publisher.reply_to_comment

            async def deny(**kwargs):
                raise TerminalPublishError(
                    "Instagram API error (403)",
                    payload={"error": {"code": 10, "message": "Application does not have permission"}},
                )

            publisher.reply_to_comment = deny
            failed = await client.post(
                f"/api/comments/{target['id']}/reply",
                json={"text": "First try"},
                headers=headers,
            )
            assert failed.status_code == 502
            assert "instagram_business_manage_comments" in failed.json()["detail"]

            after_fail = {
                item["id"]: item for item in (await client.get("/api/comments?filter=all")).json()
            }[target["id"]]
            assert after_fail["is_answered"] is False
            assert after_fail["account_reply"]["status"] == "FAILED"
            failed_reply_id = after_fail["account_reply"]["id"]

            publisher.reply_to_comment = original_reply
            retried = await client.post(
                f"/api/comments/{target['id']}/reply",
                json={"text": "Second try"},
                headers=headers,
            )
            assert retried.status_code == 201, retried.text
            body = retried.json()
            assert body["is_answered"] is True
            assert body["account_reply"]["id"] == failed_reply_id
            assert body["account_reply"]["status"] == "SENT"
            assert body["account_reply"]["text"] == "Second try"

            async with app.state.session_maker() as session:
                reply_count = (
                    await session.execute(select(func.count()).select_from(CommentReply))
                ).scalar_one()
            assert reply_count == 1


def test_keyword_parsing_and_validation_helpers():
    assert parse_keywords(" Price, link ,, PRICE ") == ["price", "link"]
    assert parse_keywords(None) == []
    assert matches_keywords("What is the PRICE for this?", ["price"])
    assert matches_keywords("Please share the LINK in bio", ["link"])
    assert not matches_keywords("Love this post", ["price", "link"])
    validate_auto_reply_settings("OFF", "", "")
    validate_auto_reply_settings("KEYWORDS", "price", "Thanks")
    validate_auto_reply_settings("ALL", "", "Thanks")
    with pytest.raises(ValueError):
        validate_auto_reply_settings("KEYWORDS", " , ", "Thanks")
    with pytest.raises(ValueError):
        validate_auto_reply_settings("ALL", "", " ")
    with pytest.raises(ValueError):
        validate_auto_reply_settings("UNKNOWN", "", "Thanks")


@pytest.mark.asyncio
async def test_dev_instagram_feed_add_comment_and_reply_there(tmp_path: Path):
    app = create_app(_make_settings(tmp_path))
    headers = {"X-Account-Password": "pw1234"}
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            account = await _create_account(client, handle="@devbrand")
            media = await _upload_media(client)
            post = await _create_post(client, account["id"], media["id"], "pw1234", auto_reply_mode="OFF")
            assert (await client.post(f"/api/posts/{post['id']}/publish-now", headers=headers)).status_code == 200

            feed = (await client.get("/api/dev/instagram/posts")).json()
            assert len(feed) == 1
            feed_post = feed[0]
            assert feed_post["id"] == post["id"]
            assert feed_post["account_handle"] == "@devbrand"
            assert feed_post["media_asset_id"] == media["id"]
            assert len(feed_post["comments"]) == 3
            assert any(item["thread_replies"] for item in feed_post["comments"])

            added = await client.post(
                f"/api/dev/instagram/posts/{post['id']}/comments",
                json={"author_username": "@fan_user", "text": "Is this available?"},
            )
            assert added.status_code == 201, added.text
            added_body = added.json()
            assert added_body["author_username"] == "fan_user"
            assert added_body["source"] == "dev_instagram"

            feed = (await client.get("/api/dev/instagram/posts")).json()
            assert len(feed[0]["comments"]) == 4
            assert len((await client.get("/api/comments")).json()) == 4

            replied = await client.post(
                f"/api/comments/{added_body['id']}/reply",
                json={"text": "Yes, it is available!"},
                headers=headers,
            )
            assert replied.status_code == 201, replied.text
            feed = (await client.get("/api/dev/instagram/posts")).json()
            added_in_feed = next(item for item in feed[0]["comments"] if item["id"] == added_body["id"])
            assert added_in_feed["is_answered"] is True
            assert added_in_feed["account_reply"]["text"] == "Yes, it is available!"
            assert added_in_feed["account_reply"]["trigger"] == "MANUAL"

            # A normal dev sync preserves the interactive comment and does not duplicate it.
            synced = await client.post(f"/api/comments/sync?account_id={account['id']}", headers=headers)
            assert synced.status_code == 200
            assert synced.json()["new_comments"] == 0
            feed = (await client.get("/api/dev/instagram/posts")).json()
            assert len(feed[0]["comments"]) == 4

            # New dev comments become eligible for configured auto-replies on the next sync.
            updated = await client.patch(
                f"/api/posts/{post['id']}",
                json={
                    "auto_reply_mode": "KEYWORDS",
                    "auto_reply_keywords": "delivery",
                    "auto_reply_message": "We ship worldwide!",
                },
                headers=headers,
            )
            assert updated.status_code == 200
            delivery_comment = await client.post(
                f"/api/dev/instagram/posts/{post['id']}/comments",
                json={"author_username": "shopper", "text": "Do you offer delivery?"},
            )
            assert delivery_comment.status_code == 201
            delivery_id = delivery_comment.json()["id"]
            feed = (await client.get("/api/dev/instagram/posts")).json()
            before_sync = next(item for item in feed[0]["comments"] if item["id"] == delivery_id)
            assert before_sync["is_answered"] is False

            synced = await client.post(f"/api/comments/sync?account_id={account['id']}", headers=headers)
            assert synced.status_code == 200
            assert synced.json()["auto_replies_sent"] == 1
            feed = (await client.get("/api/dev/instagram/posts")).json()
            after_sync = next(item for item in feed[0]["comments"] if item["id"] == delivery_id)
            assert after_sync["is_answered"] is True
            assert after_sync["account_reply"]["trigger"] == "AUTO_KEYWORD"
            assert after_sync["account_reply"]["text"] == "We ship worldwide!"


@pytest.mark.asyncio
async def test_dev_instagram_requires_dev_mode(tmp_path: Path):
    settings = _make_settings(tmp_path)
    settings.dev_mode = False
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            listed = await client.get("/api/dev/instagram/posts")
            assert listed.status_code == 409
            assert "Developer Mode" in listed.json()["detail"]
            added = await client.post(
                "/api/dev/instagram/posts/whatever/comments",
                json={"text": "hello"},
            )
            assert added.status_code == 409


@pytest.mark.asyncio
async def test_dev_publisher_comments_and_replies():
    publisher = GraphApiPublisher(dev_mode=True)
    first = await publisher.list_comments(ig_media_id="dev_media_123", access_token=None)
    second = await publisher.list_comments(ig_media_id="dev_media_123", access_token=None)
    assert [item["id"] for item in first] == [item["id"] for item in second]
    assert len(first) == 3
    assert first[0]["replies"]["data"][0]["text"] == "Agreed, so good!"
    reply = await publisher.reply_to_comment(ig_comment_id=first[0]["id"], access_token=None, message="Thanks")
    assert reply.reply_id.startswith("dev_reply_")
    assert reply.raw_payload["parent_id"] == first[0]["id"]


@pytest.mark.asyncio
async def test_live_publisher_comments_and_replies_use_v27_endpoints():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8")
        calls.append((request.method, str(request.url), body))
        if request.method == "GET" and request.url.path.endswith("/m_1/comments"):
            if request.url.params.get("after") == "next_cursor":
                return httpx.Response(200, json={"data": [{"id": "c_2", "text": "Second"}], "paging": {}})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "c_1",
                            "text": "First",
                            "username": "reader",
                            "from": {"id": "u_1", "username": "reader"},
                            "timestamp": "2026-12-24T10:00:00+0000",
                            "like_count": 1,
                            "replies": {
                                "data": [
                                    {
                                        "id": "c_1_r1",
                                        "text": "Nested",
                                        "username": "other",
                                        "from": {"id": "u_2", "username": "other"},
                                        "timestamp": "2026-12-24T10:05:00+0000",
                                        "like_count": 0,
                                    }
                                ]
                            },
                        }
                    ],
                    "paging": {"cursors": {"after": "next_cursor"}, "next": "https://graph.instagram.com/next"},
                },
            )
        if request.method == "POST" and request.url.path.endswith("/c_1/replies"):
            return httpx.Response(200, json={"id": "reply_1"})
        return httpx.Response(404, json={"error": {"message": "not found"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        publisher = GraphApiPublisher(dev_mode=False, api_version="v27.0", http_client=client)
        comments = await publisher.list_comments(ig_media_id="m_1", access_token="tok")
        reply = await publisher.reply_to_comment(ig_comment_id="c_1", access_token="tok", message="Hello there")

    assert [item["id"] for item in comments] == ["c_1", "c_2"]
    assert comments[0]["replies"]["data"][0]["id"] == "c_1_r1"
    assert reply.reply_id == "reply_1"
    assert calls[0][0] == "GET"
    assert "/v27.0/m_1/comments" in calls[0][1]
    assert "replies%7B" in calls[0][1] or "replies{" in calls[0][1]
    assert "access_token=tok" in calls[0][1]
    assert "after=next_cursor" in calls[1][1]
    assert calls[2][0] == "POST"
    assert "/v27.0/c_1/replies" in calls[2][1]
    assert "message=Hello" in calls[2][2]
    assert "access_token=tok" in calls[2][2]
