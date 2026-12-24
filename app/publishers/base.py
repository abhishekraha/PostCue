from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ContainerResult:
    container_id: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class ContainerStatus:
    status_code: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class PublishResult:
    media_id: str
    raw_payload: dict[str, Any]


@dataclass(frozen=True)
class CommentReplyResult:
    reply_id: str
    raw_payload: dict[str, Any]


class TransientPublishError(Exception):
    """Raised for retryable errors (rate limits, network glitches, 5xx responses)."""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {"error": message}


class TerminalPublishError(Exception):
    """Raised for permanent errors that should not be retried."""

    def __init__(self, message: str, payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.payload = payload or {"error": message}


# TODO (see ROADMAP.md Phase 3 & Phase 4):
# - Extend Publisher with Carousel, Reel, and Story publishing formats.
# - Add an optional experimental browser-automation Publisher (isolated Playwright/Rustwright container)
#   and a notification/reminder Publisher for personal accounts.
class Publisher(ABC):
    """Abstract interface for publishing media to Instagram."""

    publisher_type: str

    @abstractmethod
    async def create_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        image_url: str,
        caption: str,
    ) -> ContainerResult:
        """Create a media container and return its container ID."""

    @abstractmethod
    async def check_container_status(
        self,
        *,
        container_id: str,
        access_token: str | None,
    ) -> ContainerStatus:
        """Check the processing status of an existing media container."""

    @abstractmethod
    async def publish_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        creation_id: str,
    ) -> PublishResult:
        """Publish a ready container and return the published media ID."""
