from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx

from app.publishers.base import (
    ContainerResult,
    ContainerStatus,
    Publisher,
    PublishResult,
    TerminalPublishError,
    TransientPublishError,
)


class GraphApiPublisher(Publisher):
    """Instagram Graph API v27.0 publisher with local mock mode support."""

    def __init__(
        self,
        *,
        mock_publish: bool = True,
        api_version: str = "v27.0",
        base_url: str = "https://graph.instagram.com",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.mock_publish = mock_publish
        self.api_version = api_version.strip("/")
        self.base_url = base_url.rstrip("/")
        self._http_client = http_client
        self.publisher_type = "graph_api_mock" if mock_publish else "graph_api"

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
        if self.mock_publish:
            container_id = f"mock_container_{uuid4().hex[:12]}"
            return ContainerResult(
                container_id=container_id,
                raw_payload={"id": container_id, "mock": True, "image_url": image_url},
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
        if self.mock_publish:
            return ContainerStatus(
                status_code="FINISHED",
                raw_payload={"id": container_id, "status_code": "FINISHED", "mock": True},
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
        if self.mock_publish:
            media_id = f"mock_media_{uuid4().hex[:12]}"
            return PublishResult(
                media_id=media_id,
                raw_payload={"id": media_id, "creation_id": creation_id, "mock": True},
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
