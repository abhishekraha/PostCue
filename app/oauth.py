from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import uuid4

import httpx

from app.config import Settings
from app.security import TokenCipher

MAX_META_TOKEN_DAYS = 60
_DEFAULT_SECONDS_PER_DAY = 86400


class OAuthError(Exception):
    """Raised when Instagram OAuth authorization, validation, or token refresh fails."""


@dataclass(frozen=True)
class OAuthTokenResult:
    access_token: str
    expires_in_seconds: int


@dataclass(frozen=True)
class InstagramProfile:
    ig_user_id: str
    username: str


def encode_oauth_state(
    cipher: TokenCipher,
    *,
    token_validity_days: int,
    auto_renew_token: bool,
) -> str:
    """Create a Fernet-encrypted CSRF state token carrying user token preferences."""
    payload = {
        "nonce": uuid4().hex,
        "iat": int(time.time()),
        "token_validity_days": max(1, min(MAX_META_TOKEN_DAYS, int(token_validity_days))),
        "auto_renew_token": bool(auto_renew_token),
    }
    encrypted = cipher.encrypt(json.dumps(payload))
    if encrypted is None:
        raise OAuthError("Failed to generate OAuth state token.")
    return encrypted


def decode_oauth_state(cipher: TokenCipher, state: str, *, max_age_seconds: int = 600) -> dict:
    """Decrypt and validate an OAuth CSRF state token."""
    if not state:
        raise OAuthError("Missing OAuth state parameter.")
    try:
        raw = cipher.decrypt(state)
        payload = json.loads(raw or "")
    except (ValueError, json.JSONDecodeError) as exc:
        raise OAuthError("Invalid OAuth state parameter.") from exc

    iat = payload.get("iat")
    if not isinstance(iat, int) or (int(time.time()) - iat) > max_age_seconds:
        raise OAuthError("OAuth state expired. Please start the login flow again.")
    return payload


def compute_token_expiry(
    now: datetime,
    *,
    requested_days: int,
    provider_expires_in_seconds: int,
) -> datetime:
    """Cap expiry to the lesser of the user's requested days and Meta's returned lifetime."""
    now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    requested_seconds = max(1, min(MAX_META_TOKEN_DAYS, requested_days)) * _DEFAULT_SECONDS_PER_DAY
    effective_seconds = min(requested_seconds, max(60, provider_expires_in_seconds))
    return now_utc + timedelta(seconds=effective_seconds)


def should_refresh_token(
    expires_at: datetime | None,
    *,
    now: datetime,
    token_validity_days: int | None,
    refresh_window_days: int,
) -> bool:
    """Return True when an auto-renewable token is within its renewal window."""
    if expires_at is None:
        return False
    now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    now_utc = now_utc.astimezone(timezone.utc)
    exp_utc = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
    exp_utc = exp_utc.astimezone(timezone.utc)

    validity_days = max(1, token_validity_days or MAX_META_TOKEN_DAYS)
    # For short custom validity windows (e.g. 1-7 days), renew when <= 25% remains.
    window_seconds = min(
        refresh_window_days * _DEFAULT_SECONDS_PER_DAY,
        int(validity_days * _DEFAULT_SECONDS_PER_DAY * 0.25),
    )
    if validity_days > refresh_window_days:
        window_seconds = refresh_window_days * _DEFAULT_SECONDS_PER_DAY
    return exp_utc <= now_utc + timedelta(seconds=max(3600, window_seconds))


class InstagramOAuthClient:
    """Handles Instagram OAuth login, token exchange, profile lookup, and token refresh."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self._http_client = http_client

    @property
    def redirect_uri(self) -> str:
        if self.settings.meta_oauth_redirect_uri.strip():
            return self.settings.meta_oauth_redirect_uri.strip()
        return f"{self.settings.public_base_url.rstrip('/')}/api/accounts/oauth/callback"

    def build_authorize_url(self, *, state: str) -> str:
        if self.settings.mock_publish:
            params = urlencode({"code": f"mock_code_{uuid4().hex[:8]}", "state": state})
            return f"{self.redirect_uri}?{params}"

        if not self.settings.meta_app_id or not self.settings.meta_app_secret:
            raise OAuthError(
                "Instagram login is not configured yet. Open Settings in the UI to enter your "
                "Meta App ID & Secret, or switch to Mock Mode to test locally."
            )
        params = urlencode(
            {
                "client_id": self.settings.meta_app_id,
                "redirect_uri": self.redirect_uri,
                "scope": self.settings.ig_oauth_scopes,
                "response_type": "code",
                "state": state,
            }
        )
        return f"{self.settings.ig_oauth_authorize_url}?{params}"

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
    ) -> dict:
        try:
            if self._http_client is not None:
                response = await self._http_client.request(method, url, params=params, data=data)
            else:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.request(method, url, params=params, data=data)
        except httpx.RequestError as exc:
            raise OAuthError(f"Network error during Instagram OAuth: {exc}") from exc

        try:
            payload = response.json()
        except ValueError:
            payload = {"raw_text": response.text}

        if response.status_code >= 400:
            raise OAuthError(f"Instagram OAuth error ({response.status_code}): {payload}")
        return payload

    async def exchange_code_for_short_lived_token(self, code: str) -> OAuthTokenResult:
        if self.settings.mock_publish:
            return OAuthTokenResult(
                access_token=f"mock_short_{uuid4().hex[:12]}",
                expires_in_seconds=3600,
            )
        payload = await self._request_json(
            "POST",
            self.settings.ig_oauth_token_url,
            data={
                "client_id": self.settings.meta_app_id,
                "client_secret": self.settings.meta_app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": self.redirect_uri,
                "code": code,
            },
        )
        token = payload.get("access_token")
        if not token:
            raise OAuthError("Instagram OAuth response missing short-lived access_token.")
        return OAuthTokenResult(access_token=str(token), expires_in_seconds=3600)

    async def exchange_for_long_lived_token(self, short_lived_token: str) -> OAuthTokenResult:
        if self.settings.mock_publish:
            return OAuthTokenResult(
                access_token=f"mock_long_{uuid4().hex[:12]}",
                expires_in_seconds=MAX_META_TOKEN_DAYS * _DEFAULT_SECONDS_PER_DAY,
            )
        base = self.settings.ig_graph_api_base_url.rstrip("/")
        payload = await self._request_json(
            "GET",
            f"{base}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": self.settings.meta_app_secret,
                "access_token": short_lived_token,
            },
        )
        token = payload.get("access_token")
        if not token:
            raise OAuthError("Instagram OAuth response missing long-lived access_token.")
        expires_in = int(payload.get("expires_in", MAX_META_TOKEN_DAYS * _DEFAULT_SECONDS_PER_DAY))
        return OAuthTokenResult(access_token=str(token), expires_in_seconds=expires_in)

    async def refresh_long_lived_token(self, access_token: str) -> OAuthTokenResult:
        if self.settings.mock_publish:
            return OAuthTokenResult(
                access_token=f"mock_refreshed_{uuid4().hex[:12]}",
                expires_in_seconds=MAX_META_TOKEN_DAYS * _DEFAULT_SECONDS_PER_DAY,
            )
        base = self.settings.ig_graph_api_base_url.rstrip("/")
        payload = await self._request_json(
            "GET",
            f"{base}/refresh_access_token",
            params={
                "grant_type": "ig_refresh_token",
                "access_token": access_token,
            },
        )
        token = payload.get("access_token")
        if not token:
            raise OAuthError("Instagram token refresh response missing access_token.")
        expires_in = int(payload.get("expires_in", MAX_META_TOKEN_DAYS * _DEFAULT_SECONDS_PER_DAY))
        return OAuthTokenResult(access_token=str(token), expires_in_seconds=expires_in)

    async def fetch_profile(self, access_token: str) -> InstagramProfile:
        if self.settings.mock_publish:
            suffix = uuid4().hex[:6]
            return InstagramProfile(ig_user_id=f"mock_ig_{suffix}", username=f"mock_creator_{suffix}")
        base = self.settings.ig_graph_api_base_url.rstrip("/")
        version = self.settings.ig_graph_api_version.strip("/")
        payload = await self._request_json(
            "GET",
            f"{base}/{version}/me",
            params={"fields": "user_id,username", "access_token": access_token},
        )
        user_id = payload.get("user_id") or payload.get("id")
        username = payload.get("username")
        if not user_id or not username:
            raise OAuthError("Instagram profile response missing user_id or username.")
        return InstagramProfile(ig_user_id=str(user_id), username=str(username))
