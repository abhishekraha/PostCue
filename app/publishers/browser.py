from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.publishers.base import (
    ContainerResult,
    ContainerStatus,
    Publisher,
    PublishResult,
    TerminalPublishError,
    TransientPublishError,
)


class BrowserPublisherUnavailableError(TerminalPublishError):
    """Raised when optional Playwright dependency is not installed."""


@dataclass(frozen=True)
class BrowserLoginResult:
    ig_user_id: str
    username: str
    storage_state_json: str


def validate_storage_state_json(storage_state_json: str) -> tuple[dict[str, Any], str]:
    """Validate Playwright storage_state JSON and return (state_dict, ds_user_id)."""
    try:
        parsed = json.loads(storage_state_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid storage_state JSON: {exc}") from exc

    if not isinstance(parsed, dict) or not isinstance(parsed.get("cookies"), list):
        raise ValueError("storage_state JSON must be an object containing a 'cookies' array.")

    cookies = parsed["cookies"]
    session_cookie = next(
        (c for c in cookies if isinstance(c, dict) and c.get("name") == "sessionid" and c.get("value")),
        None,
    )
    if session_cookie is None:
        raise ValueError("storage_state JSON is missing an Instagram 'sessionid' cookie.")

    ds_user = next(
        (c.get("value") for c in cookies if isinstance(c, dict) and c.get("name") == "ds_user_id" and c.get("value")),
        "",
    )
    return parsed, str(ds_user)


def _import_playwright():
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrowserPublisherUnavailableError(
            "Playwright is not installed. Install optional browser dependencies with:\n"
            "  uv pip install -r requirements-browser.txt\n"
            "  playwright install chromium"
        ) from exc
    return async_playwright


class BrowserPublisher(Publisher):
    """Optional local Playwright publisher for personal/creator Instagram accounts.

    Requires NO Meta App ID/Secret and NO public image URL. First-time login opens
    a visible browser window once; subsequent scheduled posts run headless using
    the Fernet-encrypted Playwright `storage_state` stored in SQLite.
    """

    publisher_type = "playwright_browser"

    def __init__(self, *, mock_publish: bool = False) -> None:
        self.mock_publish = mock_publish

    async def capture_login_session(
        self,
        *,
        handle_hint: str | None = None,
        timeout_seconds: int = 300,
    ) -> BrowserLoginResult:
        """Open a visible Chromium window so the user logs into Instagram once."""
        if self.mock_publish:
            suffix = uuid4().hex[:6]
            username = (handle_hint or f"local_creator_{suffix}").lstrip("@")
            user_id = f"browser_ig_{suffix}"
            mock_state = {
                "cookies": [
                    {"name": "sessionid", "value": f"mock_session_{uuid4().hex}", "domain": ".instagram.com", "path": "/"},
                    {"name": "ds_user_id", "value": user_id, "domain": ".instagram.com", "path": "/"},
                ],
                "origins": [],
            }
            return BrowserLoginResult(
                ig_user_id=user_id,
                username=username,
                storage_state_json=json.dumps(mock_state),
            )

        async_playwright = _import_playwright()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False)
            context = await browser.new_context()
            page = await context.new_page()
            try:
                await page.goto("https://www.instagram.com/accounts/login/", wait_until="domcontentloaded")
                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    cookies = await context.cookies("https://www.instagram.com")
                    has_session = any(c.get("name") == "sessionid" and c.get("value") for c in cookies)
                    if has_session:
                        state = await context.storage_state()
                        state_json = json.dumps(state)
                        _, ds_user_id = validate_storage_state_json(state_json)
                        username = (handle_hint or f"ig_{ds_user_id or uuid4().hex[:6]}").lstrip("@")
                        return BrowserLoginResult(
                            ig_user_id=ds_user_id or f"browser_{uuid4().hex[:8]}",
                            username=username,
                            storage_state_json=state_json,
                        )
                    await page.wait_for_timeout(1000)
                raise TerminalPublishError(
                    "Instagram login timed out before a session was detected. Please try again."
                )
            finally:
                await browser.close()

    async def create_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        image_url: str,
        caption: str,
    ) -> ContainerResult:
        # Local browser publishing does not need a pre-created Graph API container.
        container_id = f"browser_container_{uuid4().hex[:12]}"
        return ContainerResult(
            container_id=container_id,
            raw_payload={"id": container_id, "local_path": image_url, "caption_length": len(caption)},
        )

    async def check_container_status(
        self,
        *,
        container_id: str,
        access_token: str | None,
    ) -> ContainerStatus:
        return ContainerStatus(
            status_code="FINISHED",
            raw_payload={"id": container_id, "status_code": "FINISHED"},
        )

    async def publish_container(
        self,
        *,
        ig_user_id: str,
        access_token: str | None,
        creation_id: str,
        local_media_path: str | None = None,
        caption: str = "",
    ) -> PublishResult:
        if self.mock_publish:
            media_id = f"browser_media_{uuid4().hex[:12]}"
            return PublishResult(
                media_id=media_id,
                raw_payload={"id": media_id, "creation_id": creation_id, "mock": True},
            )

        if not access_token:
            raise TerminalPublishError(
                "Browser session missing. Reconnect your Instagram account in the UI."
            )
        if not local_media_path or not Path(local_media_path).exists():
            raise TerminalPublishError("Local media file not found for browser publishing.")

        try:
            state, _ = validate_storage_state_json(access_token)
        except ValueError as exc:
            raise TerminalPublishError(
                f"Invalid saved browser session; please reconnect your account. ({exc})"
            ) from exc

        async_playwright = _import_playwright()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(storage_state=state)
            page = await context.new_page()
            try:
                await page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=45000)
                if "/accounts/login" in page.url:
                    raise TerminalPublishError(
                        "Instagram browser session expired. Please reconnect your account in the UI."
                    )

                # Open the Create post modal and attach the local JPEG file.
                create_btn = page.get_by_role("link", name="Create").or_(
                    page.get_by_role("button", name="New post")
                )
                await create_btn.first.click(timeout=15000)
                file_input = page.locator("input[type='file']").first
                await file_input.set_input_files(str(local_media_path), timeout=15000)

                # Advance through crop & filter steps.
                for _ in range(2):
                    next_btn = page.get_by_role("button", name="Next").first
                    await next_btn.click(timeout=15000)

                if caption:
                    caption_box = page.get_by_role("textbox", name="Write a caption...").first
                    await caption_box.fill(caption, timeout=15000)

                share_btn = page.get_by_role("button", name="Share").first
                await share_btn.click(timeout=15000)
                await page.wait_for_timeout(4000)

                media_id = f"browser_media_{uuid4().hex[:12]}"
                return PublishResult(
                    media_id=media_id,
                    raw_payload={"id": media_id, "creation_id": creation_id, "mode": "headless_playwright"},
                )
            except TerminalPublishError:
                raise
            except Exception as exc:
                raise TransientPublishError(f"Playwright publish error: {exc}") from exc
            finally:
                await browser.close()
