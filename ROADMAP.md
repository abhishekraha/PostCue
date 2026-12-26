# PostCue Roadmap

This document tracks work that is still planned beyond the self-hosted MVP. Some capabilities once listed here have shipped; they are recorded below so the remaining work is clear.

## Already shipped

- **Background token refresh**: The worker renews expiring long-lived Meta tokens within the configured refresh window.
- **Comment inbox and smart replies**: Professional API comments can be synced and replied to manually or by per-post `OFF`, `KEYWORDS`, and `ALL` rules. This is polling-based; webhook delivery is still planned.
- **Browser-based publishing**: An optional local Playwright publisher supports personal accounts. An isolated browser-publishing container is still planned.
- **Current dashboard and secret injection**: PostCue has a built-in dashboard, and operators can inject `FERNET_KEY` through the environment or a wrapper. A separate frontend and an application-managed secret-retrieval hook are not implemented.

## Phase 2 — Creator & AI Features

- **AI caption & hashtag suggestions**: Add `/api/ai/suggest` backed by a separate `ai_drafts` table so generated options stay decoupled from scheduled posts.
- **Comment webhooks**: Add `POST /webhooks/instagram` with Meta signature verification and a draft-for-approval workflow. This complements the existing polling-based inbox and auto-reply rules.

## Phase 3 — Media & Publishing Formats

- **Cloud object storage**: Add S3, Cloudflare R2, and GCS implementations behind `StorageProvider` (`app/storage.py`), along with automated post-publish cleanup.
- **Additional publishing formats**: Support Carousels, Reels, and Stories via `Publisher` (`app/publishers/base.py`), with optional `ffmpeg` media validation and transcoding.

## Phase 4 — Private / Personal Accounts

- **Notification / reminder mode**: Prepare media and captions on schedule and alert the user for manual posting on accounts without Graph API publishing support.
- **Isolated browser-publishing worker**: Move the existing optional Playwright publishing capability into an isolated Playwright/Rustwright container implementing the `Publisher` interface.

## Phase 5 — Production & UI

- **Dedicated frontend**: Build a separate full-featured UI against the OpenAPI schema exposed at `/docs`; the current UI is served directly by the FastAPI app.
- **Multi-user & scale**: Add multi-user authentication, billing, and an optional Postgres migration (`DATABASE_URL` swap with `FOR UPDATE SKIP LOCKED` job claiming).
- **Custom secret retrieval**: Add an optional hook for fetching `FERNET_KEY` from a secret manager or external API. Environment-based injection and wrapper scripts can already provide the key.
