"""A tiny HTTP API to the brain, for the voice server on the GPU PC.

Production layout: the brain (memory, skills, Discord) lives on the always-on laptop; speech
needs the GPU, so the voice server runs on the PC and sends each transcribed utterance here.
Both machines share one conversation history this way.

Binds to localhost; `tailscale serve` publishes it over HTTPS to my own devices only, and
every request needs the shared access code.

    GET  /lexicon  -> {"names": [...]}  sir's names, for the speech-to-text
    POST /respond  {"text": "...", "spoken": true}  ->  {"reply": "...", "action": null}
                   (action: "mute" or "stand_by" when sir told JARVIS to go quiet)
                   503 if the LLM is unreachable, 401 without the right token
    POST /warmup   load the LLM into GPU memory now (a call just started)  ->  202
    POST /cancel   stop the requests being worked on (sir said "stop")  ->  {"cancelled": n}
                   (each answers {"reply": "", "action": "cancelled"})

With a Hub, the hub app and its API are served here too (see jarvis/hub/web.py).
"""

import asyncio
import hmac
import logging

from aiohttp import web

from jarvis.brain import Brain
from jarvis.hub import Hub
from jarvis.hub.web import HubWeb, HubWebConfig
from jarvis.llm import LLMUnavailableError

log = logging.getLogger(__name__)


class BrainAPI:
    def __init__(
        self,
        brain: Brain,
        owner_id: int,
        token: str,
        host: str = "127.0.0.1",
        port: int = 8766,
        hub: Hub | None = None,
        hub_config: HubWebConfig | None = None,
    ) -> None:
        if not token:
            raise ValueError("An access token is required")
        self.brain = brain
        self.owner_id = owner_id
        self._expected = f"Bearer {token}".encode()
        self.host = host
        self.port = port
        self._runner: web.AppRunner | None = None
        self._background: set[asyncio.Task[object]] = set()  # keep references until done
        self._working: set[asyncio.Task[tuple[str, str | None]]] = set()  # /respond requests
        self._called_off: set[asyncio.Task[tuple[str, str | None]]] = set()
        self.hub = hub
        self.hub_config = hub_config or HubWebConfig()

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_post("/respond", self._respond)
        app.router.add_post("/warmup", self._warmup)
        app.router.add_post("/cancel", self._cancel)
        app.router.add_get("/lexicon", self._lexicon)
        if self.hub:
            HubWeb(
                self.hub, self.brain, self.owner_id, self._authorized, self.hub_config
            ).add_routes(app)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        log.info("Brain API on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    def _authorized(self, request: web.Request) -> bool:
        auth = request.headers.get("Authorization", "").encode()
        if hmac.compare_digest(auth, self._expected):
            return True
        log.warning("Brain API: rejected request without a valid token")
        return False

    async def _warmup(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        task = asyncio.create_task(self.brain.llm.chat([], []))  # an empty chat loads the model
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return web.json_response({"ok": True}, status=202)

    async def _lexicon(self, request: web.Request) -> web.Response:
        """Sir's names, so the voice server's speech-to-text expects them."""
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        lexicon = getattr(self.brain, "lexicon", None)
        return web.json_response({"names": await lexicon.names() if lexicon else []})

    async def _respond(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
            text = str(body["text"]).strip()
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": 'expected {"text": ...}'}, status=400)
        if not text:
            return web.json_response({"error": "empty text"}, status=400)
        task = asyncio.ensure_future(
            self.brain.respond_with_action(self.owner_id, text, spoken=bool(body.get("spoken")))
        )
        self._working.add(task)
        try:
            reply, action = await task
        except LLMUnavailableError:
            return web.json_response({"error": "llm unavailable"}, status=503)
        except asyncio.CancelledError:
            if task not in self._called_off:
                raise
            log.info("Request cancelled by sir: %s", text)
            return web.json_response({"reply": "", "action": "cancelled"})
        finally:
            self._working.discard(task)
            self._called_off.discard(task)
        return web.json_response({"reply": reply, "action": action})

    async def _cancel(self, request: web.Request) -> web.Response:
        """Stop whatever JARVIS is working on: a PC task halts before its next step."""
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        working = [t for t in self._working if not t.done()]
        for task in working:
            self._called_off.add(task)
            task.cancel()
        return web.json_response({"cancelled": len(working)})
