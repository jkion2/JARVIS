"""The hub's HTTP side, mounted on the laptop's brain API (published only to my tailnet).

    GET  /hub/                     the hub app (a page; the access code goes in the #fragment)
    GET  /hub/api/state            feed, desk list, and how to reach the PC's voice server
    GET  /hub/api/stream           live updates (Server-Sent Events): feed items, greetings
    POST /hub/api/chat             {"text"} -> {"reply"}         typed conversation
    POST /hub/api/presence         {"event": "resume|logon|unlock"} from the PC's scheduled tasks
    POST /hub/api/desk/{id}/done   tick off a desk-list item
    POST /hub/api/wake-pc          send the PC a Wake-on-LAN packet (JARVIS's own wake: no greeting)
    GET  /hub/api/pc               WebSocket: the PC agent dials in here (see jarvis.pc)
    GET  /hub/spotify/callback     where Spotify's login returns (checked by its one-time state)
    POST /api/events               {"source", "title", "body"?, "level"?: "info|alert"}
                                   for my other projects; accepts the owner code or the
                                   separate, post-only events code

Everything under /api needs `Authorization: Bearer <code>`; the static page doesn't.
"""

import asyncio
import hmac
import html
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from jarvis.brain import Brain
from jarvis.hub import PRESENCE_EVENTS, Hub
from jarvis.hub.wol import send_magic_packet
from jarvis.llm import LLMUnavailableError
from jarvis.spotify import SpotifyError

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
VOICE_STATIC = Path(__file__).parents[1] / "voice" / "static"  # shares the mic worklet
PING_SECONDS = 20  # keeps proxies from closing an idle event stream


@dataclass(frozen=True)
class HubWebConfig:
    voice_url: str | None = None  # the PC's voice server, e.g. https://pc.tailnet.ts.net
    voice_token: str | None = None
    events_token: str | None = None
    pc_mac: str | None = None


async def _revalidate_static(request: web.Request, response: web.StreamResponse) -> None:
    """The page's scripts and styles: always check for a newer copy (a cheap 304 if unchanged).
    Without this, the desktop app's web engine kept running an old hub.js after updates."""
    if request.path.startswith(("/hub/static/", "/hub/voice/")):
        response.headers["Cache-Control"] = "no-cache"


class HubWeb:
    def __init__(
        self,
        hub: Hub,
        brain: Brain,
        owner_id: int,
        authorized: Callable[[web.Request], bool],
        config: HubWebConfig,
    ) -> None:
        self.hub = hub
        self.brain = brain
        self.owner_id = owner_id
        self.authorized = authorized
        self.config = config
        self._events_expected = (
            f"Bearer {config.events_token}".encode() if config.events_token else None
        )

    def add_routes(self, app: web.Application) -> None:
        r = app.router
        r.add_get("/hub", self._to_hub)
        r.add_get("/hub/", self._file("index.html"))
        r.add_get("/hub/sw.js", self._file("sw.js"))  # served here so its scope is /hub/
        r.add_get("/hub/manifest.webmanifest", self._file("manifest.webmanifest"))
        r.add_static("/hub/static", STATIC)
        app.on_response_prepare.append(_revalidate_static)
        r.add_static("/hub/voice", VOICE_STATIC)
        r.add_get("/hub/api/state", self._guard(self._state))
        r.add_get("/hub/api/stream", self._guard(self._stream))
        r.add_post("/hub/api/chat", self._guard(self._chat))
        r.add_post("/hub/api/presence", self._guard(self._presence))
        r.add_post("/hub/api/desk/{id}/done", self._guard(self._desk_done))
        r.add_post("/hub/api/wake-pc", self._guard(self._wake_pc))
        r.add_get("/hub/api/pc", self._guard(self._pc_agent))
        r.add_get("/hub/spotify/callback", self._spotify_callback)
        r.add_post("/api/events", self._events)

    async def _spotify_callback(self, request: web.Request) -> web.Response:
        """No access code here (it's a browser redirect from Spotify): the login's random,
        single-use, 10-minute state is what proves JARVIS started it."""
        spotify = self.hub.spotify
        q = request.query
        if spotify is None:
            message = "Spotify isn't set up in JARVIS."
        elif q.get("error"):
            message = "Spotify login was cancelled."
        else:
            try:
                await spotify.finish_login(q.get("code", ""), q.get("state", ""))
                message = "Spotify is connected. You can close this tab, sir."
            except SpotifyError as exc:
                message = str(exc)
        page = (
            "<!doctype html><meta charset=utf-8><title>JARVIS</title>"
            "<body style='background:#05080c;color:#d6e6f2;font:18px Segoe UI,sans-serif;"
            "display:grid;place-items:center;height:90vh'>"
            f"<p>{html.escape(message)}</p></body>"
        )
        return web.Response(text=page, content_type="text/html")

    async def _pc_agent(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=16 * 2**20)  # screenshots
        await ws.prepare(request)
        await self.hub.pc.serve(ws)
        return ws

    @staticmethod
    async def _to_hub(request: web.Request) -> web.Response:
        raise web.HTTPFound("/hub/")

    # --- helpers ----------------------------------------------------------------------------

    @staticmethod
    def _file(name: str):
        types = {".js": "text/javascript", ".webmanifest": "application/manifest+json"}

        async def handler(request: web.Request) -> web.FileResponse:
            path = STATIC / name
            headers = {"Cache-Control": "no-cache"}
            if path.suffix in types:
                headers["Content-Type"] = types[path.suffix]
            return web.FileResponse(path, headers=headers)

        return handler

    def _guard(self, handler):
        async def guarded(request: web.Request) -> web.StreamResponse:
            if not self.authorized(request):
                return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)

        return guarded

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise web.HTTPBadRequest(text="expected a JSON body") from exc
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="expected a JSON object")
        return body

    # --- handlers ---------------------------------------------------------------------------

    async def _state(self, request: web.Request) -> web.Response:
        feed = await self.hub.db.recent_feed(30)
        desk = await self.hub.db.open_desk_tasks()
        voice = None
        if self.config.voice_url and self.config.voice_token:
            voice = {"url": self.config.voice_url.rstrip("/"), "token": self.config.voice_token}
        return web.json_response(
            {
                "feed": [i.to_json() for i in feed],
                "desk": [{"id": t.id, "text": t.text} for t in desk],
                "voice": voice,
            }
        )

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            }
        )
        await resp.prepare(request)
        queue = self.hub.subscribe()
        try:
            await resp.write(b": connected\n\n")
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), PING_SECONDS)
                    await resp.write(f"data: {json.dumps(event)}\n\n".encode())
                except TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.hub.unsubscribe(queue)
        return resp

    async def _chat(self, request: web.Request) -> web.Response:
        text = str((await self._body(request)).get("text", "")).strip()
        if not text:
            return web.json_response({"error": "empty text"}, status=400)
        try:
            reply = await self.brain.respond(self.owner_id, text)
        except LLMUnavailableError:
            return web.json_response({"error": "llm unavailable"}, status=503)
        return web.json_response({"reply": reply})

    async def _presence(self, request: web.Request) -> web.Response:
        event = str((await self._body(request)).get("event", ""))
        if event not in PRESENCE_EVENTS:
            return web.json_response(
                {"error": f"event must be one of {PRESENCE_EVENTS}"}, status=400
            )
        text = await self.hub.presence(event)
        return web.json_response({"greeted": text is not None, "text": text})

    async def _desk_done(self, request: web.Request) -> web.Response:
        try:
            task_id = int(request.match_info["id"])
        except ValueError:
            return web.json_response({"error": "bad id"}, status=400)
        done = await self.hub.db.complete_desk_task(task_id)
        if done:
            self.hub.broadcast({"type": "desk_changed"})
        return web.json_response({"done": done}, status=200 if done else 404)

    async def _wake_pc(self, request: web.Request) -> web.Response:
        if not self.config.pc_mac:
            return web.json_response({"error": "PC_MAC is not configured"}, status=503)
        await self.hub.jarvis_woke_pc()
        await asyncio.to_thread(send_magic_packet, self.config.pc_mac)
        log.info("Sent the PC a wake signal")
        return web.json_response({"sent": True})

    async def _events(self, request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "").encode()
        events_ok = self._events_expected and hmac.compare_digest(auth, self._events_expected)
        if not events_ok and not self.authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await self._body(request)
        source = str(body.get("source", "")).strip()[:40]
        title = str(body.get("title", "")).strip()[:200]
        level = str(body.get("level", "info"))
        if not source or not title or level not in ("info", "alert"):
            return web.json_response(
                {"error": 'need "source" and "title"; "level" is "info" or "alert"'}, status=400
            )
        item = await self.hub.post(source, title, str(body.get("body", ""))[:2000], level)
        return web.json_response({"id": item.id}, status=201)
