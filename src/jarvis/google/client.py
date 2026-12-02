"""Minimal async client for the Google Calendar and Tasks REST APIs.

Both APIs are plain JSON over HTTPS, so a thin wrapper around httpx is enough. The official
google-api-python-client is large and synchronous, which suits neither the event loop nor
the 4 GB server.
"""

from typing import Any

import httpx

from jarvis.google.auth import GoogleAuth

CALENDAR_API_URL = "https://www.googleapis.com/calendar/v3"
TASKS_API_URL = "https://tasks.googleapis.com/tasks/v1"


class GoogleAPIError(Exception):
    pass


class GoogleClient:
    def __init__(self, http: httpx.AsyncClient, auth: GoogleAuth) -> None:
        self.http = http
        self.auth = auth

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self.auth.access_token(self.http)
        resp = await self.http.request(
            method, url, params=params, json=json, headers={"Authorization": f"Bearer {token}"}
        )
        if resp.status_code >= 400:
            try:
                message = resp.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = resp.text[:200]
            raise GoogleAPIError(f"Google API error {resp.status_code}: {message}")
        return resp.json() if resp.content else {}
