from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

from app.publishers.base import (
    CommentReplyResult,
    ContainerResult,
    ContainerStatus,
    Publisher,
    PublishResult,
    TerminalPublishError,
    TransientPublishError,
    finish_publish_activity,
    start_publish_activity,
    update_publish_activity,
)


class BrowserPublisherUnavailableError(TerminalPublishError):
    """Raised when optional Playwright dependency is not installed."""


class PostDeletedError(TerminalPublishError):
    """Raised when an Instagram post URL no longer exists (deleted/removed)."""


def _is_deleted_post_text(body_text: str) -> bool:
    lowered = (body_text or "").lower()
    return (
        "sorry, this page isn't available" in lowered
        or "the link you followed may be broken" in lowered
        or "page may have been removed" in lowered
    )


@dataclass(frozen=True)
class BrowserLoginResult:
    ig_user_id: str
    username: str
    storage_state_json: str


def make_browser_comment_id(post_id: str, username: str, text: str, timestamp: str = "") -> str:
    """Return a deterministic synthetic comment ID so repeated browser scans deduplicate cleanly."""
    normalized = f"{post_id}|{(username or '').strip().lstrip('@').lower()}|{' '.join((text or '').split())}|{timestamp.strip()}"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"br_{digest}"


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


logger = logging.getLogger(__name__)
_T = TypeVar("_T")


async def _run_with_subprocess_support(coro_factory: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Run an async Playwright coroutine on a loop that supports subprocesses.

    On Windows, `uvicorn --reload` uses SelectorEventLoop, which raises
    NotImplementedError on asyncio.create_subprocess_exec (required by Playwright).
    Running in a worker thread with an explicit ProactorEventLoop avoids that error
    even if a global SelectorEventLoop policy was installed.
    """
    loop = asyncio.get_running_loop()
    if sys.platform == "win32" and isinstance(loop, asyncio.SelectorEventLoop):
        def _runner() -> _T:
            proactor_loop = asyncio.ProactorEventLoop()
            try:
                return proactor_loop.run_until_complete(coro_factory())
            finally:
                proactor_loop.close()

        return await asyncio.to_thread(_runner)
    return await coro_factory()


def _format_browser_error(exc: Exception) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    if "Executable doesn't exist" in msg:
        return "Playwright Chromium browser is missing or outdated. Run: playwright install chromium"
    return f"Browser login failed: {msg}"


class BrowserPublisher(Publisher):
    """Optional local Playwright publisher for personal/creator Instagram accounts.

    Requires NO Meta App ID/Secret and NO public image URL. First-time login opens
    a visible browser window once; subsequent scheduled posts run headless using
    the Fernet-encrypted Playwright `storage_state` stored in SQLite.
    """

    publisher_type = "playwright_browser"

    def __init__(self, *, dev_mode: bool = False) -> None:
        self.dev_mode = dev_mode

    async def capture_login_session(
        self,
        *,
        handle_hint: str | None = None,
        timeout_seconds: int = 300,
    ) -> BrowserLoginResult:
        """Open a visible Chromium window so the user logs into Instagram once."""
        if self.dev_mode:
            suffix = uuid4().hex[:6]
            username = (handle_hint or f"local_creator_{suffix}").lstrip("@")
            user_id = f"browser_ig_{suffix}"
            dev_state = {
                "cookies": [
                    {"name": "sessionid", "value": f"dev_session_{uuid4().hex}", "domain": ".instagram.com", "path": "/"},
                    {"name": "ds_user_id", "value": user_id, "domain": ".instagram.com", "path": "/"},
                ],
                "origins": [],
            }
            return BrowserLoginResult(
                ig_user_id=user_id,
                username=username,
                storage_state_json=json.dumps(dev_state),
            )

        async_playwright = _import_playwright()

        async def _capture() -> BrowserLoginResult:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=False)
                context = await browser.new_context()
                page = await context.new_page()

                def _on_ig_response(resp) -> None:
                    url = resp.url
                    if "instagram.com" not in url:
                        return
                    is_interesting = any(
                        token in url for token in ("rupload", "configure", "media/upload", "create/", "web_create")
                    )
                    if is_interesting or resp.status >= 400:
                        short_url = url.split("?", 1)[0]
                        log_fn = logger.warning if resp.status >= 400 else logger.info
                        log_fn("Browser IG HTTP %s %s -> %d", resp.request.method, short_url, resp.status)

                page.on("response", _on_ig_response)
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

        try:
            return await _run_with_subprocess_support(_capture)
        except TerminalPublishError:
            raise
        except Exception as exc:
            raise TerminalPublishError(_format_browser_error(exc)) from exc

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
        account_handle: str | None = None,
    ) -> PublishResult:
        if self.dev_mode:
            media_id = f"browser_media_{uuid4().hex[:12]}"
            return PublishResult(
                media_id=media_id,
                raw_payload={"id": media_id, "creation_id": creation_id, "dev": True},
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

        async def _publish() -> PublishResult:
            start_publish_activity(ig_user_id=ig_user_id, step="Launching headless browser…")
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(storage_state=state, viewport={"width": 1280, "height": 900})
                page = await context.new_page()

                def _on_ig_response(resp) -> None:
                    url = resp.url
                    if "instagram.com" not in url:
                        return
                    is_interesting = any(
                        token in url for token in ("rupload", "configure", "media/upload", "create/", "web_create")
                    )
                    if is_interesting or resp.status >= 400:
                        short_url = url.split("?", 1)[0]
                        log_fn = logger.warning if resp.status >= 400 else logger.info
                        log_fn("Browser IG HTTP %s %s -> %d", resp.request.method, short_url, resp.status)

                page.on("response", _on_ig_response)
                try:
                    logger.info("Browser publish: opening Instagram home for ig_user_id=%s", ig_user_id)
                    update_publish_activity("Opening Instagram…")
                    await page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=45000)
                    if "/accounts/login" in page.url:
                        raise TerminalPublishError(
                            "Instagram browser session expired. Please reconnect your account in the UI."
                        )

                    # Open the Create post modal and attach the local JPEG file.
                    # Instagram's desktop sidebar uses svg[aria-label='Post'] on newer layouts
                    # and Create / New post links or icons on older layouts.
                    create_btn = (
                        page.locator("svg[aria-label='Post']")
                        .or_(page.locator("svg[aria-label='New post']"))
                        .or_(page.get_by_role("link", name="Create"))
                        .or_(page.get_by_role("button", name="New post"))
                    )
                    update_publish_activity("Opening Create post modal…")
                    await create_btn.first.click(timeout=15000)
                    logger.info("Browser publish: opened Create post modal")
                    file_input = page.locator("input[type='file']").first
                    update_publish_activity(f"Attaching image ({Path(local_media_path).name})…")
                    await file_input.set_input_files(str(local_media_path), timeout=15000)
                    logger.info("Browser publish: attached media file=%s", Path(local_media_path).name)

                    dialog = page.locator("div[role='dialog']").first
                    # Advance through crop & filter steps inside the Create modal.
                    for step in range(1, 3):
                        next_btn = dialog.get_by_role("button", name="Next", exact=True).first
                        update_publish_activity(f"Advancing editor ({step}/2)…")
                        await next_btn.click(timeout=15000)
                        logger.info("Browser publish: clicked Next (%d/2)", step)

                    if caption:
                        caption_box = (
                            dialog.get_by_role("textbox", name="Add a caption...")
                            .or_(dialog.get_by_role("textbox", name="Write a caption..."))
                            .or_(dialog.locator("[contenteditable='true']"))
                        ).first
                        update_publish_activity("Filling caption…")
                        await caption_box.click(timeout=15000)
                        await caption_box.fill(caption, timeout=15000)
                        logger.info("Browser publish: filled caption (%d chars)", len(caption))

                    share_btn = dialog.get_by_role("button", name="Share", exact=True).first
                    update_publish_activity("Clicking Share…")
                    await share_btn.click(timeout=15000)
                    logger.info("Browser publish: clicked Share inside Create modal; waiting for confirmation")
                    update_publish_activity("Waiting for Instagram confirmation…")

                    confirmation = dialog.get_by_text(
                        re.compile(r"(your post has been shared|post shared)", re.IGNORECASE)
                    ).first
                    try:
                        await confirmation.wait_for(state="visible", timeout=60000)
                    except Exception:
                        try:
                            dialog_text = " ".join((await dialog.inner_text(timeout=3000)).split())[:300]
                        except Exception:
                            dialog_text = "<unavailable>"
                        logger.warning(
                            "Browser publish confirmation not seen (url=%s, dialog=%r)",
                            page.url,
                            dialog_text,
                        )
                        raise
                    logger.info("Browser publish: confirmed post shared by Instagram")

                    permalink: str | None = None
                    try:
                        link_el = dialog.locator("a[href*='/p/'], a[href*='/reel/']").first
                        try:
                            await link_el.wait_for(state="attached", timeout=4000)
                        except Exception:
                            pass
                        if await link_el.count() > 0:
                            href = await link_el.get_attribute("href", timeout=3000)
                            if href:
                                permalink = href if href.startswith("http") else f"https://www.instagram.com{href}"
                    except Exception:
                        permalink = None

                    if not permalink and re.search(r"/(?:p|reel)/([^/?#]+)/?", page.url or ""):
                        permalink = page.url

                    if not permalink and account_handle:
                        clean_handle = account_handle.strip().lstrip("@")
                        if clean_handle:
                            try:
                                profile_url = f"https://www.instagram.com/{clean_handle}/"
                                logger.info("Browser publish: checking profile %s for new post permalink", profile_url)
                                await page.goto(profile_url, wait_until="domcontentloaded", timeout=30000)
                                await page.wait_for_timeout(2000)
                                profile_link = page.locator("main a[href*='/p/'], main a[href*='/reel/']").first
                                if await profile_link.count() > 0:
                                    href = await profile_link.get_attribute("href", timeout=3000)
                                    if href:
                                        permalink = href if href.startswith("http") else f"https://www.instagram.com{href}"
                            except Exception:
                                permalink = None

                    media_id = f"browser_media_{uuid4().hex[:12]}"
                    if permalink:
                        match = re.search(r"/(?:p|reel)/([^/?#]+)/?", permalink)
                        if match:
                            media_id = f"ig_post_{match.group(1)}"
                    logger.info("Browser publish: completed media_id=%s permalink=%s", media_id, permalink)
                    finish_publish_activity(step="Post shared on Instagram!")
                    raw_payload: dict[str, Any] = {
                        "id": media_id,
                        "creation_id": creation_id,
                        "mode": "headless_playwright",
                    }
                    if permalink:
                        raw_payload["permalink"] = permalink
                    return PublishResult(
                        media_id=media_id,
                        raw_payload=raw_payload,
                    )
                except TerminalPublishError as exc:
                    finish_publish_activity(step="Publish failed", error=str(exc))
                    raise
                except Exception as exc:
                    msg = str(exc).strip() or exc.__class__.__name__
                    finish_publish_activity(step="Publish failed", error=msg)
                    raise TransientPublishError(f"Playwright publish error: {msg}") from exc
                finally:
                    await browser.close()

        return await _run_with_subprocess_support(_publish)

    async def list_comments(
        self,
        *,
        ig_post_url: str,
        access_token: str | None,
        post_id: str,
    ) -> list[dict[str, Any]]:
        """Read-only Playwright scan of visible root comments on a published Instagram post URL."""
        if self.dev_mode:
            return []
        if not access_token:
            raise TerminalPublishError(
                "Browser session missing. Reconnect your Instagram account in the UI."
            )
        if not ig_post_url or not ig_post_url.startswith("http"):
            raise TerminalPublishError("Valid Instagram post URL is required for browser comment scanning.")

        try:
            state, _ = validate_storage_state_json(access_token)
        except ValueError as exc:
            raise TerminalPublishError(
                f"Invalid saved browser session; please reconnect your account. ({exc})"
            ) from exc

        async_playwright = _import_playwright()

        async def _scan() -> list[dict[str, Any]]:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(storage_state=state, viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                try:
                    logger.info("Browser comment scan: opening %s", ig_post_url.split("?", 1)[0])
                    await page.goto(ig_post_url, wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(2500)
                    if "/accounts/login" in page.url or "/challenge" in page.url:
                        raise TerminalPublishError(
                            "Instagram redirected to login or security checkpoint during comment scan. "
                            "Stopping scan safely; please reconnect or verify your account manually."
                        )

                    body_text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
                    if _is_deleted_post_text(body_text):
                        raise PostDeletedError(
                            f"Instagram post {ig_post_url} appears to have been deleted."
                        )

                    raw_items = await page.evaluate(
                        """() => {
                            const results = [];
                            const seen = new Set();
                            const replyLeaves = Array.from(document.querySelectorAll('button, span, div')).filter(
                                (el) => el.children.length === 0 && (el.textContent || '').trim() === 'Reply'
                            );
                            for (const replyEl of replyLeaves) {
                                // Walk up to the smallest ancestor that contains both a timestamp and a user link.
                                let container = replyEl.parentElement;
                                for (let depth = 0; depth < 8 && container; depth++) {
                                    if (
                                        container.querySelector('time[datetime]') &&
                                        container.querySelector('a[href^="/"]')
                                    ) {
                                        break;
                                    }
                                    container = container.parentElement;
                                }
                                if (!container) continue;
                                const timeEl = container.querySelector('time[datetime]');
                                const dt = timeEl ? (timeEl.getAttribute('datetime') || '') : '';
                                const timeText = timeEl ? (timeEl.textContent || '').trim() : '';

                                // Prefer a text user link (skip avatar-only <a><img></a> links).
                                const userLinks = Array.from(container.querySelectorAll('a[href^="/"]'));
                                const textUserLink = userLinks.find((a) => (a.textContent || '').trim().length > 0);
                                const username = textUserLink
                                    ? (textUserLink.textContent || '').trim().replace(/^@+/, '')
                                    : '';
                                if (!username) continue;

                                const ignored = new Set([
                                    username,
                                    timeText,
                                    'Reply',
                                    'See translation',
                                    'View replies',
                                    'Hide replies',
                                    'Edited',
                                    'Like',
                                    'Liked',
                                ]);
                                const leafSpans = Array.from(container.querySelectorAll('span'))
                                    .filter((s) => s.children.length === 0)
                                    .map((s) => (s.textContent || '').trim())
                                    .filter(
                                        (txt) =>
                                            txt &&
                                            txt !== '\\u00a0' &&
                                            !ignored.has(txt) &&
                                            !/^\\d+\\s*(?:[smhdw]|like|likes|reply|replies)$/i.test(txt) &&
                                            txt.length <= 2200
                                    );
                                const text = leafSpans[0] || '';
                                if (!text) continue;

                                const key = `${username}|${text}|${dt}`;
                                if (seen.has(key)) continue;
                                seen.add(key);
                                results.push({ username, text, timestamp: dt });
                            }
                            return results;
                        }"""
                    )
                    comments: list[dict[str, Any]] = []
                    for item in raw_items or []:
                        username = str(item.get("username") or "").strip().lstrip("@")
                        text = str(item.get("text") or "").strip()
                        ts = str(item.get("timestamp") or "").strip()
                        if not username or not text:
                            continue
                        comments.append(
                            {
                                "id": make_browser_comment_id(post_id, username, text, ts),
                                "username": username,
                                "text": text,
                                "timestamp": ts or None,
                                "replies": [],
                            }
                        )
                    logger.info("Browser comment scan: extracted %d comment(s) from post_id=%s", len(comments), post_id)
                    return comments
                except TerminalPublishError:
                    raise
                except Exception as exc:
                    msg = str(exc).strip() or exc.__class__.__name__
                    raise TransientPublishError(f"Browser comment scan error: {msg}") from exc
                finally:
                    await browser.close()

        return await _run_with_subprocess_support(_scan)

    async def reply_to_comment(
        self,
        *,
        ig_post_url: str,
        access_token: str | None,
        ig_comment_id: str,
        message: str,
        author_username: str | None = None,
        comment_text: str | None = None,
    ) -> CommentReplyResult:
        """Post a threaded comment reply via headless Playwright using the saved Instagram session."""
        clean_message = (message or "").strip()
        if not clean_message:
            raise TerminalPublishError("Reply text cannot be empty.")
        if self.dev_mode:
            reply_id = f"br_reply_dev_{uuid4().hex[:12]}"
            return CommentReplyResult(
                reply_id=reply_id,
                raw_payload={"id": reply_id, "dev": True, "mode": "browser", "comment_id": ig_comment_id},
            )
        if not access_token:
            raise TerminalPublishError(
                "Browser session missing. Reconnect your Instagram account in the UI."
            )
        if not ig_post_url or not ig_post_url.startswith("http"):
            raise TerminalPublishError(
                "Instagram post permalink is missing; cannot send a browser comment reply for this post."
            )

        try:
            state, _ = validate_storage_state_json(access_token)
        except ValueError as exc:
            raise TerminalPublishError(
                f"Invalid saved browser session; please reconnect your account. ({exc})"
            ) from exc

        mention = (author_username or "").strip().lstrip("@")
        target_text = (comment_text or "").strip()
        async_playwright = _import_playwright()

        async def _send_reply() -> CommentReplyResult:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                context = await browser.new_context(storage_state=state, viewport={"width": 1280, "height": 900})
                page = await context.new_page()
                try:
                    logger.info("Browser comment reply: opening %s", ig_post_url.split("?", 1)[0])
                    await page.goto(ig_post_url, wait_until="domcontentloaded", timeout=45000)
                    await page.wait_for_timeout(2500)
                    if "/accounts/login" in page.url or "/challenge" in page.url:
                        raise TerminalPublishError(
                            "Instagram redirected to login or security checkpoint while sending a comment reply. "
                            "Stopping safely; please reconnect or verify your account manually."
                        )

                    body_text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
                    if _is_deleted_post_text(body_text):
                        raise PostDeletedError(
                            f"Instagram post {ig_post_url} appears to have been deleted."
                        )

                    # Find and click the specific comment's Reply button so Instagram creates a threaded reply.
                    clicked_reply = await page.evaluate(
                        """({ targetUser, targetText }) => {
                            const normUser = (targetUser || '').trim().replace(/^@+/, '').toLowerCase();
                            const normText = (targetText || '').trim().toLowerCase();
                            const replyLeaves = Array.from(document.querySelectorAll('button, span, div')).filter(
                                (el) => el.children.length === 0 && (el.textContent || '').trim() === 'Reply'
                            );
                            let fallbackEl = null;
                            for (const replyEl of replyLeaves) {
                                let container = replyEl.parentElement;
                                for (let depth = 0; depth < 8 && container; depth++) {
                                    if (
                                        container.querySelector('time[datetime]') &&
                                        container.querySelector('a[href^="/"]')
                                    ) {
                                        break;
                                    }
                                    container = container.parentElement;
                                }
                                if (!container) continue;
                                const userLinks = Array.from(container.querySelectorAll('a[href^="/"]'));
                                const textUserLink = userLinks.find((a) => (a.textContent || '').trim().length > 0);
                                const username = textUserLink
                                    ? (textUserLink.textContent || '').trim().replace(/^@+/, '').toLowerCase()
                                    : '';
                                if (normUser && username !== normUser) continue;

                                const bodyText = (container.innerText || '').toLowerCase();
                                if (normText && bodyText.includes(normText)) {
                                    const btn = replyEl.closest('div[role="button"], button') || replyEl;
                                    btn.scrollIntoView({ block: 'center' });
                                    btn.click();
                                    return 'exact';
                                }
                                if (!fallbackEl) fallbackEl = replyEl;
                            }
                            if (fallbackEl) {
                                const btn = fallbackEl.closest('div[role="button"], button') || fallbackEl;
                                btn.scrollIntoView({ block: 'center' });
                                btn.click();
                                return 'user_only';
                            }
                            return '';
                        }""",
                        {"targetUser": mention, "targetText": target_text},
                    )
                    if not clicked_reply:
                        raise TerminalPublishError(
                            f"Could not find the Reply button for comment by @{mention or 'unknown'}. "
                            "Refusing to post a top-level comment instead."
                        )
                    await page.wait_for_timeout(500)

                    composer = page.locator(
                        "textarea[placeholder*='comment' i], textarea[aria-label*='comment' i], textarea"
                    ).first
                    await composer.wait_for(state="visible", timeout=15000)
                    await composer.click(timeout=5000)

                    # Instagram normally pre-fills '@username ' when Reply is clicked.
                    # Use keyboard typing to preserve Instagram's internal threaded reply state.
                    prefilled = (await composer.input_value(timeout=3000)) or ""
                    if mention and prefilled.strip().lower().startswith(f"@{mention.lower()}"):
                        to_append = clean_message
                        if clean_message.lower().startswith(f"@{mention.lower()}"):
                            to_append = clean_message[len(mention) + 1 :].lstrip()
                        if prefilled and not prefilled.endswith(" "):
                            to_append = f" {to_append}"
                        final_text = f"{prefilled}{to_append}"
                        await composer.press("End", timeout=3000)
                        await page.keyboard.type(to_append, delay=20)
                    elif mention and not clean_message.lower().startswith(f"@{mention.lower()}"):
                        final_text = f"@{mention} {clean_message}"
                        await composer.fill(final_text, timeout=5000)
                    else:
                        final_text = clean_message
                        await composer.fill(final_text, timeout=5000)

                    logger.info(
                        "Browser comment reply: prefilled=%r final_text=%r match=%s",
                        prefilled,
                        final_text,
                        clicked_reply,
                    )
                    post_btn = page.get_by_role("button", name=re.compile(r"^post$", re.IGNORECASE)).first
                    if await post_btn.count() > 0 and await post_btn.is_enabled():
                        await post_btn.click(timeout=5000)
                    else:
                        await composer.press("Enter", timeout=5000)

                    await page.wait_for_timeout(2000)
                    digest = hashlib.sha256(
                        f"{ig_comment_id}|{final_text}".encode("utf-8")
                    ).hexdigest()[:20]
                    reply_id = f"br_reply_{digest}"
                    logger.info(
                        "Browser comment reply: sent reply_id=%s comment_id=%s match=%s",
                        reply_id,
                        ig_comment_id,
                        clicked_reply,
                    )
                    return CommentReplyResult(
                        reply_id=reply_id,
                        raw_payload={
                            "id": reply_id,
                            "mode": "headless_playwright",
                            "comment_id": ig_comment_id,
                            "match": clicked_reply,
                        },
                    )
                except TerminalPublishError:
                    raise
                except Exception as exc:
                    msg = str(exc).strip() or exc.__class__.__name__
                    raise TransientPublishError(f"Browser comment reply error: {msg}") from exc
                finally:
                    await browser.close()

        return await _run_with_subprocess_support(_send_reply)
