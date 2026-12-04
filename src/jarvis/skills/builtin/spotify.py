"""Spotify: play songs, albums, artists and playlists, control playback, say what's playing.

Uses Spotify's Web API (jarvis.spotify; Premium). If Spotify isn't open anywhere, JARVIS
opens it on sir's PC first. Small things, so no yes needed.
"""

import asyncio
from typing import Any, Literal

from pydantic import BaseModel, Field

from jarvis.pc import PCError, PCUnavailableError
from jarvis.skills import NoParams, Skill, SkillContext
from jarvis.spotify import NO_DEVICE, Spotify, SpotifyError

DEVICE_WAIT_SECONDS = 15


def _artists(item: dict[str, Any]) -> str:
    return ", ".join(a["name"] for a in item.get("artists", [])[:2])


class SpotifySkill(Skill):
    @classmethod
    def is_enabled(cls, ctx: SkillContext) -> bool:
        return ctx.spotify is not None

    @property
    def spotify(self) -> Spotify:
        assert self.ctx.spotify is not None
        return self.ctx.spotify

    async def device(self) -> str:
        """Where to play: an open Spotify, or Spotify opened on sir's PC for the purpose."""
        device = await self.spotify.target_device()
        if device:
            return device
        if self.ctx.pc is None or not self.ctx.pc.connected:
            raise SpotifyError("Spotify isn't open on any device, and I can't reach the PC.")
        try:
            await self.ctx.pc.call("open_app", name="Spotify")
        except (PCError, PCUnavailableError) as exc:
            raise SpotifyError(f"Spotify isn't open, and opening it failed: {exc}") from exc
        for _ in range(DEVICE_WAIT_SECONDS):
            await asyncio.sleep(1)
            device = await self.spotify.target_device()
            if device:
                return device
        raise SpotifyError("I opened Spotify on the PC, but it didn't show up in time. Try again.")

    async def player(self, method: str, path: str, **params: Any) -> None:
        """A playback command, on the right device."""
        device = await self.device()
        body = params.pop("json", None)
        await self.spotify.api(method, path, params={"device_id": device, **params}, json=body)


class ConnectSpotify(SpotifySkill):
    name = "connect_spotify"
    description = "Log JARVIS in to sir's Spotify (once): opens Spotify's login page on the PC."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        url = self.spotify.login_url()
        if self.ctx.pc and self.ctx.pc.connected:
            try:
                await self.ctx.pc.call("open_url", url=url)
                return "Opened Spotify's login page on the PC. Tell sir to approve it there."
            except (PCError, PCUnavailableError):
                pass
        return f"Ask sir to open this link to connect Spotify (valid 10 minutes): {url}"


Kind = Literal["song", "album", "latest_album", "artist", "playlist", "my_playlist", "liked_songs"]


class PlayParams(BaseModel):
    what: str = Field(
        "",
        description="What to search for: a song/album/playlist name, optionally with the "
        "artist ('Me Porto Bonito Bad Bunny'), or the artist for artist/latest_album. "
        "Empty for liked_songs.",
    )
    kind: Kind = Field(
        description="song, album, latest_album (an artist's newest release), artist (their "
        "top songs), playlist (any public one), my_playlist (one of sir's own), liked_songs."
    )
    shuffle: bool | None = Field(None, description="Turn shuffle on/off before playing.")


class SpotifyPlay(SpotifySkill):
    name = "spotify_play"
    description = (
        "Play something on Spotify: a song, an album, an artist, a playlist, one of sir's "
        "playlists, or their Liked Songs. Opens Spotify on the PC if needed."
    )
    Params = PlayParams

    async def run(self, params: PlayParams) -> str:
        try:
            return await self._play(params)
        except SpotifyError as exc:
            return str(exc)

    async def _play(self, params: PlayParams) -> str:
        sp = self.spotify
        body: dict[str, Any]
        if params.kind == "liked_songs":
            saved = await sp.api("GET", "/me/tracks", params={"limit": 50})
            uris = [i["track"]["uri"] for i in saved.get("items", []) if i.get("track")]
            if not uris:
                return "Sir's Liked Songs are empty."
            body, label = {"uris": uris}, "your Liked Songs"
        else:
            if not params.what.strip():
                return f"Say what {params.kind} to play."
            if params.kind == "latest_album":
                item = await sp.latest_album(params.what)
            elif params.kind == "my_playlist":
                item = await sp.my_playlist(params.what)
            else:
                kind = {"song": "track"}.get(params.kind, params.kind)
                item = await sp.search(params.what, kind)
            if not item:
                return f"Spotify found no {params.kind.replace('_', ' ')} matching {params.what!r}."
            if params.kind == "song":
                body = {"uris": [item["uri"]]}
            else:
                body = {"context_uri": item["uri"]}
            by = _artists(item)
            label = f"{item['name']}{f' by {by}' if by else ''}"
            if params.kind == "latest_album":
                label += f" ({item.get('release_date', '')[:4]})"
        if params.shuffle is not None:
            await self.player("PUT", "/me/player/shuffle", state=str(params.shuffle).lower())
        await self.player("PUT", "/me/player/play", json=body)
        return f"Playing {label}."


class ControlParams(BaseModel):
    action: Literal[
        "pause", "resume", "next", "previous", "shuffle_on", "shuffle_off",
        "repeat_off", "repeat_song", "repeat_all", "volume",
    ]  # fmt: skip
    volume_percent: int | None = Field(None, ge=0, le=100, description="For volume.")


class SpotifyControl(SpotifySkill):
    name = "spotify_control"
    description = (
        "Control Spotify: pause, resume, next, previous, shuffle on/off, repeat, or set the "
        "volume (0-100)."
    )
    Params = ControlParams

    async def run(self, params: ControlParams) -> str:
        a = params.action
        calls: dict[str, tuple[str, str, dict[str, Any]]] = {
            "pause": ("PUT", "/me/player/pause", {}),
            "resume": ("PUT", "/me/player/play", {}),
            "next": ("POST", "/me/player/next", {}),
            "previous": ("POST", "/me/player/previous", {}),
            "shuffle_on": ("PUT", "/me/player/shuffle", {"state": "true"}),
            "shuffle_off": ("PUT", "/me/player/shuffle", {"state": "false"}),
            "repeat_off": ("PUT", "/me/player/repeat", {"state": "off"}),
            "repeat_song": ("PUT", "/me/player/repeat", {"state": "track"}),
            "repeat_all": ("PUT", "/me/player/repeat", {"state": "context"}),
        }
        if a == "volume":
            if params.volume_percent is None:
                return "Say what volume (0 to 100)."
            calls["volume"] = (
                "PUT", "/me/player/volume", {"volume_percent": params.volume_percent}
            )  # fmt: skip
        method, path, query = calls[a]
        try:
            await self.player(method, path, **query)
        except SpotifyError as exc:
            return str(exc)
        return f"Done: {a.replace('_', ' ')}."


class SpotifyNowPlaying(SpotifySkill):
    name = "spotify_now_playing"
    description = "What's playing on Spotify right now, and on which device."
    Params = NoParams

    async def run(self, params: NoParams) -> str:
        try:
            now = await self.spotify.api("GET", "/me/player")
        except SpotifyError as exc:
            return "Nothing is playing." if str(exc) == NO_DEVICE else str(exc)
        if not now or not now.get("item"):
            return "Nothing is playing."
        item = now["item"]
        state = "playing" if now.get("is_playing") else "paused"
        device = now.get("device", {}).get("name", "?")
        return f"{state}: {item['name']} by {_artists(item)} on {device}."


class QueueParams(BaseModel):
    song: str = Field(min_length=1, description="Song name, optionally with the artist.")


class SpotifyQueue(SpotifySkill):
    name = "spotify_queue"
    description = "Add a song to the Spotify queue (plays after the current one)."
    Params = QueueParams

    async def run(self, params: QueueParams) -> str:
        try:
            item = await self.spotify.search(params.song, "track")
            if not item:
                return f"Spotify found no song matching {params.song!r}."
            await self.player("POST", "/me/player/queue", uri=item["uri"])
        except SpotifyError as exc:
            return str(exc)
        return f"Queued {item['name']} by {_artists(item)}."
