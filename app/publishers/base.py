from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Any


_activity_lock = Lock()
_activity_state: dict[str, Any] = {
    "active": False,
    "ig_user_id": None,
    "step": "",
    "steps": [],
    "started_at": None,
    "updated_at": None,
    "error": None,
}


def start_publish_activity(*, ig_user_id: str, step: str = "Starting publish…") -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _activity_lock:
        _activity_state.clear()
        _activity_state.update(
            {
                "active": True,
                "ig_user_id": ig_user_id,
                "step": step,
                "steps": [{"step": step, "at": now}],
                "started_at": now,
                "updated_at": now,
                "error": None,
            }
        )


def update_publish_activity(step: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _activity_lock:
        _activity_state["step"] = step
        _activity_state["updated_at"] = now
        steps = list(_activity_state.get("steps") or [])
        steps.append({"step": step, "at": now})
        _activity_state["steps"] = steps[-20:]


def finish_publish_activity(*, step: str, error: str | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _activity_lock:
        _activity_state["active"] = False
        _activity_state["step"] = step
        _activity_state["updated_at"] = now
        _activity_state["error"] = error
        steps = list(_activity_state.get("steps") or [])
        steps.append({"step": step, "at": now})
        _activity_state["steps"] = steps[-20:]


def get_publish_activity() -> dict[str, Any]:
    with _activity_lock:
        return {
            **_activity_state,
            "steps": list(_activity_state.get("steps") or []),
        }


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
