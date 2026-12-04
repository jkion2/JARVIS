"""Spotify playback for JARVIS, through Spotify's official Web API (needs Premium).

Login is Authorization Code with PKCE: only the app's public client ID is needed, no client
secret. Sir says "connect Spotify"; JARVIS opens Spotify's login page on the PC; Spotify
sends the browser back to the hub's /hub/spotify/callback (on the tailnet), which finishes
the login. The refresh token is kept in secrets/spotify_token.json (gitignored, owner-only).

Set up once at https://developer.spotify.com/dashboard: create an app, tick "Web API", and
add the redirect URI <HUB_PUBLIC_URL>/hub/spotify/callback. Then SPOTIFY_CLIENT_ID and
HUB_PUBLIC_URL go in .env.
"""

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = (
    "user-read-playback-state user-modify-playback-state user-read-currently-playing "
    "playlist-read-private playlist-read-collaborative user-library-read"
)
LOGIN_SECONDS = 600
NO_DEVICE = "Spotify isn't open on any device."


class SpotifyError(Exception):
    """Something sir should hear about (the message is safe to say aloud)."""


class Spotify:
    def __init__(
        self, http: httpx.AsyncClient, client_id: str, redirect_uri: str, token_file: Path
    ) -> None:
        self.http = http
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.token_file = token_file
        self._logins: dict[str, tuple[str, float]] = {}  # state -> (PKCE verifier, started)
        self._access: tuple[str, float] | None = None  # (token, expires at)

    # --- login --------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self.token_file.exists()

    def login_url(self) -> str:
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        state = secrets.token_urlsafe(24)
        now = time.monotonic()
        self._logins = {s: v for s, v in self._logins.items() if now - v[1] < LOGIN_SECONDS}
        self._logins[state] = (verifier, now)
        query = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "scope": SCOPES,
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(query)}"

    async def finish_login(self, code: str, state: str) -> None:
        """The callback: swap the one-time code for tokens. Only for a login JARVIS started."""
        login = self._logins.pop(state, None)
        if login is None or time.monotonic() - login[1] > LOGIN_SECONDS:
            raise SpotifyError("That login link has expired. Ask JARVIS to connect Spotify again.")
        await self._token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": login[0],
        })  # fmt: skip
        log.info("Spotify connected")

    async def _token_request(self, form: dict[str, str]) -> None:
        resp = await self.http.post(TOKEN_URL, data=form)
        if resp.status_code != 200:
            log.warning("Spotify token request failed: %s %s", resp.status_code, resp.text[:200])
            if form["grant_type"] == "refresh_token" and resp.status_code == 400:
                raise SpotifyError("Spotify needs logging in again: say 'connect Spotify'.")
            raise SpotifyError("Spotify refused the login.")
        data = resp.json()
        self._access = (data["access_token"], time.monotonic() + data["expires_in"] - 60)
        refresh = data.get("refresh_token") or self._saved().get("refresh_token")
        self._save({"refresh_token": refresh})

    def _saved(self) -> dict[str, Any]:
        try:
            return dict(json.loads(self.token_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.token_file)

    async def _token(self) -> str:
        if self._access and time.monotonic() < self._access[1]:
            return self._access[0]
        refresh = self._saved().get("refresh_token")
        if not refresh:
            raise SpotifyError("Spotify isn't connected yet: say 'connect Spotify'.")
        await self._token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": self.client_id}
        )
        assert self._access
        return self._access[0]

    # --- API ----------------------------------------------------------------------------------

    async def api(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {await self._token()}"}
        resp = await self.http.request(method, f"{API}{path}", headers=headers, **kwargs)
        if resp.status_code == 204 or not resp.content:
            return None
        if resp.status_code >= 400:
            try:
                err = resp.json().get("error", {})
            except ValueError:
                err = {}
            reason = err.get("reason") if isinstance(err, dict) else None
            message = err.get("message") if isinstance(err, dict) else str(err)
            if reason == "NO_ACTIVE_DEVICE" or resp.status_code == 404:
                raise SpotifyError(NO_DEVICE)
            if reason == "PREMIUM_REQUIRED":
                raise SpotifyError("Spotify says that needs Premium.")
            raise SpotifyError(f"Spotify said: {message or resp.status_code}")
        return resp.json()

    async def search(self, query: str, kind: str) -> dict[str, Any] | None:
        found = await self.api("GET", "/search", params={"q": query, "type": kind, "limit": 5})
        items = [i for i in (found or {}).get(f"{kind}s", {}).get("items", []) if i]
        return items[0] if items else None

    async def latest_album(self, artist_query: str) -> dict[str, Any] | None:
        artist = await self.search(artist_query, "artist")
        if not artist:
            return None
        albums = await self.api(
            "GET",
            f"/artists/{artist['id']}/albums",
            params={"include_groups": "album,single", "limit": 20},
        )
        items = sorted(albums.get("items", []), key=lambda a: a.get("release_date", ""))
        return items[-1] if items else None

    async def my_playlist(self, name: str) -> dict[str, Any] | None:
        wanted = name.lower().strip()
        mine = await self.api("GET", "/me/playlists", params={"limit": 50})
        items = [p for p in mine.get("items", []) if p]
        for test in (lambda n: n == wanted, lambda n: n.startswith(wanted), lambda n: wanted in n):
            hits = [p for p in items if test(p["name"].lower())]
            if hits:
                return hits[0]
        return None

    async def devices(self) -> list[dict[str, Any]]:
        return (await self.api("GET", "/me/player/devices") or {}).get("devices", [])

    async def target_device(self) -> str | None:
        """The active device; else the PC (a Computer); else any. None if Spotify is closed."""
        devices = await self.devices()
        for test in (
            lambda d: d.get("is_active"),
            lambda d: d.get("type") == "Computer",
            lambda d: True,
        ):
            hits = [d for d in devices if test(d) and not d.get("is_restricted")]
            if hits:
                return hits[0]["id"]
        return None
