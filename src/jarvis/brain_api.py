"""A tiny HTTP API to the brain, for the voice server on the GPU PC.

Production layout: the brain (memory, skills, Discord) lives on the always-on laptop; speech
needs the GPU, so the voice server runs on the PC and sends each transcribed utterance here.
Both machines share one conversation history this way.

Binds to localhost; `tailscale serve` publishes it over HTTPS to my own devices only, and
every request needs the shared access code.

    POST /respond  {"text": "...", "spoken": true}  ->  {"reply": "..."}
                   503 if the LLM is unreachable, 401 without the right token
"""

import hmac
import logging

from aiohttp import web

from jarvis.brain import Brain
from jarvis.llm import LLMUnavailableError

log = logging.getLogger(__name__)


class BrainAPI:
    def __init__(
        self, brain: Brain, owner_id: int, token: str, host: str = "127.0.0.1", port: int = 8766
    ) -> None:
        if not token:
            raise ValueError("An access token is required")
        self.brain = brain
        self.owner_id = owner_id
        self._expected = f"Bearer {token}".encode()
        self.host = host
        self.port = port
        self._runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_post("/respond", self._respond)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        log.info("Brain API on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def _respond(self, request: web.Request) -> web.Response:
        auth = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(auth, self._expected):
            log.warning("Brain API: rejected request without a valid token")
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
            text = str(body["text"]).strip()
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": 'expected {"text": ...}'}, status=400)
        if not text:
            return web.json_response({"error": "empty text"}, status=400)
        try:
            reply = await self.brain.respond(self.owner_id, text, spoken=bool(body.get("spoken")))
        except LLMUnavailableError:
            return web.json_response({"error": "llm unavailable"}, status=503)
        return web.json_response({"reply": reply})
