from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import httpx

from app.publishers.base import (
    CommentReplyResult,
    ContainerResult,
    ContainerStatus,
    Publisher,
    PublishResult,
    TerminalPublishError,
    TransientPublishError,
)


def _dev_comments_for_media(ig_media_id: str) -> list[dict[str, Any]]:
    """Return deterministic demo comment threads for a dev-published media item."""
    digest = hashlib.sha1(ig_media_id.encode("utf-8")).hexdigest()[:8]
    now = datetime.now(timezone.utc)

    def stamp(minutes_ago: int) -> str:
        return (now - timedelta(minutes=minutes_ago)).isoformat()

    root_1 = f"dev_comment_{digest}_1"
    root_2 = f"dev_comment_{digest}_2"
    root_3 = f"dev_comment_{digest}_3"
    return [
        {
            "id": root_1,
            "text": "Love this post! 🔥",
            "username": "dev_reader_a",
            "from": {"id": f"dev_user_{digest}_a", "username": "dev_reader_a"},
            "timestamp": stamp(40),
            "like_count": 2,
            "replies": {
                "data": [
                    {
                        "id": f"dev_comment_{digest}_1_r1",
                        "text": "Agreed, so good!",
                        "username": "dev_reader_c",
                        "from": {"id": f"dev_user_{digest}_c", "username": "dev_reader_c"},
                        "timestamp": stamp(30),
                        "like_count": 0,
                    }
                ]
            },
        },
        {
            "id": root_2,
            "text": "What is the price for this?",
            "username": "dev_reader_b",
            "from": {"id": f"dev_user_{digest}_b", "username": "dev_reader_b"},
            "timestamp": stamp(20),
            "like_count": 1,
            "replies": {"data": []},
        },
        {
            "id": root_3,
            "text": "Please share the link in bio",
            "username": "dev_reader_d",
            "from": {"id": f"dev_user_{digest}_d", "username": "dev_reader_d"},
            "timestamp": stamp(10),
            "like_count": 0,
            "replies": {"data": []},
        },
    ]


class GraphApiPublisher(Publisher):
    """Instagram Graph API v27.0 publisher with local Developer Mode support."""

    def __init__(
        self,
        *,
        dev_mode: bool = False,
        api_version: str = "v27.0",
        base_url: str = "https://graph.instagram.com",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.dev_mode = dev_mode
        self.api_version = api_version.strip("/")
        self.base_url = base_url.rstrip("/")
        self._http_client = http_client
        self.publisher_type = "graph_api_dev" if dev_mode else "graph_api"

    def _endpoint(self, path: str) -> str:
        return f"{self.base_url}/{self.api_version}/{path.lstrip('/')}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            if self._http_client is not None:
                response = await self._http_client.request(method, url, params=params, data=data)
            else:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.request(method, url, params=params, data=data)
        except httpx.RequestError as exc:
            raise TransientPublishError(f"Network error calling Instagram API: {exc}") from exc

        try:
            payload: dict[str, Any] = response.json()
        except ValueError:
            payload = {"raw_text": response.text, "status_code": response.status_code}

        if response.status_code == 429 or response.status_code >= 500:
            raise TransientPublishError(
                f"Instagram API transient error ({response.status_code})",
                payload=payload,
            )
        if response.status_code >= 400:
            raise TerminalPublishError(
                f"Instagram API error ({response.status_code})",
                payload=payload,
            )
        return payload

    async def create_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        image_url: str,
        caption: str,
    ) -> ContainerResult:
        if self.dev_mode:
            container_id = f"dev_container_{uuid4().hex[:12]}"
            return ContainerResult(
                container_id=container_id,
                raw_payload={"id": container_id, "dev": True, "image_url": image_url},
            )

        if not ig_user_id:
            raise TerminalPublishError("Missing ig_user_id for live Graph API publishing.")
        if not access_token:
            raise TerminalPublishError("Missing access_token for live Graph API publishing.")

        payload = await self._request(
            "POST",
            self._endpoint(f"{ig_user_id}/media"),
            data={
                "image_url": image_url,
                "caption": caption,
                "access_token": access_token,
            },
        )
        container_id = payload.get("id")
        if not container_id:
            raise TerminalPublishError("Instagram API response missing container id.", payload=payload)
        return ContainerResult(container_id=str(container_id), raw_payload=payload)

    async def check_container_status(
        self,
        *,
        container_id: str,
        access_token: str | None,
    ) -> ContainerStatus:
        if self.dev_mode:
            return ContainerStatus(
                status_code="FINISHED",
                raw_payload={"id": container_id, "status_code": "FINISHED", "dev": True},
            )

        if not access_token:
            raise TerminalPublishError("Missing access_token for live Graph API publishing.")

        payload = await self._request(
            "GET",
            self._endpoint(container_id),
            params={"fields": "status_code", "access_token": access_token},
        )
        status_code = str(payload.get("status_code", "")).upper()
        if status_code in {"ERROR", "EXPIRED"}:
            raise TerminalPublishError(
                f"Container entered terminal status: {status_code}",
                payload=payload,
            )
        return ContainerStatus(status_code=status_code or "IN_PROGRESS", raw_payload=payload)

    async def publish_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        creation_id: str,
    ) -> PublishResult:
        if self.dev_mode:
            media_id = f"dev_media_{uuid4().hex[:12]}"
            return PublishResult(
                media_id=media_id,
                raw_payload={"id": media_id, "creation_id": creation_id, "dev": True},
            )

        if not ig_user_id:
            raise TerminalPublishError("Missing ig_user_id for live Graph API publishing.")
        if not access_token:
            raise TerminalPublishError("Missing access_token for live Graph API publishing.")

        payload = await self._request(
            "POST",
            self._endpoint(f"{ig_user_id}/media_publish"),
            data={
                "creation_id": creation_id,
                "access_token": access_token,
            },
        )
        media_id = payload.get("id")
        if not media_id:
            raise TerminalPublishError("Instagram API response missing media id.", payload=payload)
        return PublishResult(media_id=str(media_id), raw_payload=payload)

    async def list_comments(
        self,
        *,
        ig_media_id: str,
        access_token: str | None,
    ) -> list[dict[str, Any]]:
        """Fetch comments (including nested replies) for a media item."""
        if self.dev_mode:
            return _dev_comments_for_media(ig_media_id)

        if not ig_media_id:
            raise TerminalPublishError("Missing ig_media_id when fetching comments.")
        if not access_token:
            raise TerminalPublishError("Missing access_token when fetching comments.")

        fields = (
            "id,text,username,from,timestamp,like_count,"
            "replies{id,text,username,from,timestamp,like_count}"
        )
        comments: list[dict[str, Any]] = []
        after: str | None = None
        for _ in range(20):
            params: dict[str, Any] = {
                "fields": fields,
                "limit": 100,
                "access_token": access_token,
            }
            if after:
                params["after"] = after
            payload = await self._request(
                "GET",
                self._endpoint(f"{ig_media_id}/comments"),
                params=params,
            )
            data = payload.get("data") or []
            if isinstance(data, list):
                comments.extend(item for item in data if isinstance(item, dict))
            paging = payload.get("paging") or {}
            cursors = paging.get("cursors") or {}
            after = cursors.get("after")
            if not paging.get("next") or not after or not data:
                break
        return comments

    async def reply_to_comment(
        self,
        *,
        ig_comment_id: str,
        access_token: str | None,
        message: str,
    ) -> CommentReplyResult:
        """Post a public reply to a root-level Instagram comment."""
        if self.dev_mode:
            reply_id = f"dev_reply_{uuid4().hex[:12]}"
            return CommentReplyResult(
                reply_id=reply_id,
                raw_payload={
                    "id": reply_id,
                    "parent_id": ig_comment_id,
                    "message": message,
                    "dev": True,
                },
            )

        if not ig_comment_id:
            raise TerminalPublishError("Missing ig_comment_id when replying to a comment.")
        if not access_token:
            raise TerminalPublishError("Missing access_token when replying to a comment.")

        payload = await self._request(
            "POST",
            self._endpoint(f"{ig_comment_id}/replies"),
            data={
                "message": message,
                "access_token": access_token,
            },
        )
        reply_id = payload.get("id")
        if not reply_id:
            raise TerminalPublishError(
                "Instagram API response missing comment reply id.",
                payload=payload,
            )
        return CommentReplyResult(reply_id=str(reply_id), raw_payload=payload)
