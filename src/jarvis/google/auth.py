"""OAuth access tokens for Google APIs.

How Google OAuth works here:
  * One time, `python -m jarvis.google.login` opens a browser, you approve access, and Google
    returns a long-lived *refresh token*, saved (with a short-lived *access token*) to
    secrets/google_token.json.
  * Every API call needs a valid access token (they last ~1 hour). When it's about to expire
    we exchange the refresh token for a new one at Google's token endpoint and save it.

Refreshing is done with our async httpx client rather than google-auth's built-in refresh,
which is synchronous (it uses `requests`) and would block the bot's event loop.
"""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# Least privilege: events on your calendars + your task lists. No email, no Drive, no
# calendar sharing/settings.
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/tasks",
]

# Refresh a little early so a token can't expire mid-request.
EXPIRY_MARGIN = timedelta(minutes=2)


class GoogleAuthError(Exception):
    """The saved login is missing, revoked or expired; the user must log in again."""


class GoogleAuth:
    def __init__(self, token_file: Path) -> None:
        self.token_file = token_file
        self._lock = asyncio.Lock()  # avoid two concurrent refreshes

    def exists(self) -> bool:
        return self.token_file.is_file()

    async def access_token(self, http: httpx.AsyncClient) -> str:
        async with self._lock:
            data = self._load()
            expiry = _parse_expiry(data.get("expiry"))
            if data.get("token") and expiry and expiry - EXPIRY_MARGIN > datetime.now(UTC):
                return str(data["token"])
            return await self._refresh(http, data)

    async def _refresh(self, http: httpx.AsyncClient, data: dict[str, object]) -> str:
        log.info("Refreshing Google access token")
        resp = await http.post(
            str(data.get("token_uri") or "https://oauth2.googleapis.com/token"),
            data={
                "grant_type": "refresh_token",
                "refresh_token": data["refresh_token"],
                "client_id": data["client_id"],
                "client_secret": data["client_secret"],
            },
        )
        if resp.status_code in (400, 401):
            # Usually "invalid_grant": revoked access, password change, or a Testing-mode app
            # whose refresh tokens expire after 7 days.
            raise GoogleAuthError(
                f"Google login is no longer valid ({resp.json().get('error', resp.status_code)}). "
                "Run: uv run python -m jarvis.google.login"
            )
        resp.raise_for_status()
        body = resp.json()
        data["token"] = body["access_token"]
        expires = datetime.now(UTC) + timedelta(seconds=int(body.get("expires_in", 3600)))
        data["expiry"] = expires.replace(tzinfo=None).isoformat() + "Z"  # google-auth's format
        if "refresh_token" in body:  # Google occasionally rotates it
            data["refresh_token"] = body["refresh_token"]
        self._save(data)
        return str(body["access_token"])

    def _load(self) -> dict[str, object]:
        try:
            return dict(json.loads(self.token_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            raise GoogleAuthError(
                "Not logged in to Google. Run: uv run python -m jarvis.google.login"
            ) from None

    def _save(self, data: dict[str, object]) -> None:
        # Write to a temp file then rename, so a crash mid-write can't corrupt the token.
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.token_file)


def _parse_expiry(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
