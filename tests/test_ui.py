import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app
from app.security import generate_fernet_key


@pytest.mark.asyncio
async def test_root_serves_minimal_html_ui(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        media_dir=tmp_path / "data" / "media",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'data' / 'ui.db').as_posix()}",
        enable_embedded_worker=False,
        fernet_key=generate_fernet_key(),
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/")
    assert res.status_code == 200
    assert "text/html" in res.headers["content-type"]
    body = res.text
    assert "/api/accounts" in body
    assert "/api/media" in body
    assert "/api/posts" in body
    assert "Intl.DateTimeFormat().resolvedOptions().timeZone" in body
    assert "Cancel" in body
    # Admin page defaults to the calendar view, while List remains available as a toggle.
    assert 'id="view-cal-btn" class="filter-btn active"' in body
    assert 'id="posts-calendar-wrap"></div>' not in body
    assert 'id="posts-calendar-wrap" hidden' not in body
    assert 'id="posts-list-wrap" class="table-wrap" hidden' in body
    assert 'id="day-posts-modal"' in body
    assert "function openDayPosts(" in body
    assert "function renderDayPosts(" in body
    # Guard against 5s auto-refresh detaching active form inputs or overwriting open settings.
    assert "addAccountWidget.parentElement !== targetSlot" in body
    assert "if (!force && !settingsModal.hidden) return;" in body
    assert "syncSelectOptions(" in body
    # Comment inbox UI, per-post auto-reply controls, and polling-safe drafts/focus.
    assert "/api/comments" in body
    assert 'id="nav-comments-btn"' in body
    assert 'id="nav-comments-badge"' in body
    assert 'id="page-comments"' in body
    assert 'data-comment-filter="unanswered"' in body
    assert 'data-comment-filter="all"' in body
    assert 'data-comment-filter="unread"' in body
    assert 'id="post-auto-reply-mode"' in body
    assert 'id="edit-auto-reply-mode"' in body
    assert "instagram_business_manage_comments" in body
    assert "const commentDrafts = {};" in body
    assert "commentsListEl.contains(activeEl)" in body
    assert "if (!force && key === commentsRenderKey) return;" in body
    assert "function renderComments(" in body
    # Dev Instagram simulator page for interactive Developer Mode testing.
    assert 'id="nav-dev-ig-btn"' in body
    assert 'id="page-dev-ig"' in body
    assert "/api/dev/instagram/posts" in body
    assert "function renderDevInstagram(" in body
    assert "function addDevInstagramComment(" in body
    assert "function replyFromDevInstagram(" in body
    assert "devIgListEl.contains(activeEl)" in body
    assert "const devIgReplyDrafts = {};" in body
