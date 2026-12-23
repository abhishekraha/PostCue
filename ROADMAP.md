# PostCue Roadmap

This document tracks features intentionally deferred beyond the self-hosted MVP.

## Phase 2 — Creator & AI Features

- **AI caption & hashtag suggestions**: Add `/api/ai/suggest` backed by a separate `ai_drafts` table so generated options stay decoupled from scheduled posts.
- **Comment webhooks & smart replies**: Add `POST /webhooks/instagram` with Meta signature verification, starting with a draft-for-approval workflow and optionally evolving into configurable auto-reply rules.

## Phase 3 — Media & Publishing Formats

- **Cloud object storage**: Add S3, Cloudflare R2, and GCS implementations behind `StorageProvider` (`app/storage.py`), along with automated post-publish cleanup.
- **Additional publishing formats**: Support Carousels, Reels, and Stories via `Publisher` (`app/publishers/base.py`), with optional `ffmpeg` media validation and transcoding.
- **Background token refresh**: Add a scheduled job to refresh long-lived (~60-day) Meta access tokens before expiration.

## Phase 4 — Private / Personal Accounts

- **Notification / reminder mode**: Prepare media and captions on schedule and alert the user for manual posting on accounts without Graph API publishing support.
- **Experimental browser-automation worker**: Provide an optional isolated Playwright/Rustwright container implementing the `Publisher` interface.

## Phase 5 — Production & UI

- **Dedicated frontend**: Build a full-featured UI against the OpenAPI schema exposed at `/docs`.
- **Multi-user & scale**: Add multi-user authentication, billing, and an optional Postgres migration (`DATABASE_URL` swap with `FOR UPDATE SKIP LOCKED` job claiming).
- **Custom secret retrieval**: Add an optional hook for fetching `FERNET_KEY` from a secret manager or external API.
