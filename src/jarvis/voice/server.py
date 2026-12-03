"""The voice web app: serves the phone page and runs calls over a WebSocket.

Protocol (one WebSocket per call):
  client → server  text   {"type": "hello", "token": "..."}       must be first, within 10 s
                   binary 16 kHz 16-bit mono PCM from the mic, continuously
                   text   {"type": "playback", "playing": bool}    is the phone speaking?
  server → client  text   {"type": "ready", "sample_rate": 24000}
                   text   {"type": "state", "state": "listening|hearing|thinking"}
                   text   {"type": "transcript", "role": "user|assistant", "text": "..."}
                   text   {"type": "interrupt"}                    stop playing now (barge-in)
                   binary 24 kHz 16-bit mono PCM, streamed in chunks of ~0.7 s

Security: binds to localhost and is reached only through `tailscale serve` (HTTPS, your
devices only), plus an access code checked in constant time.
"""

import asyncio
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any, Protocol

from aiohttp import WSMsgType, web

from jarvis.voice.text import speakable, split_sentences
from jarvis.voice.vad import FRAME_BYTES, Endpointer

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
UNAUTHORIZED = 4401  # WebSocket close code the page treats as "wrong access code"

Respond = Callable[[str], Awaitable[str]]


class SpeechToText(Protocol):
    async def transcribe(self, pcm16: bytes) -> str: ...


class TextToSpeech(Protocol):
    sample_rate: int

    def stream(self, text: str) -> AsyncIterator[bytes]:
        """16-bit mono PCM chunks, yielded as soon as each is ready."""
        ...


class VoiceSession:
    """One call: mic audio in, turns of transcribe → think → speak out."""

    def __init__(
        self,
        ws: web.WebSocketResponse,
        stt: SpeechToText,
        tts: TextToSpeech,
        respond: Respond,
        endpointer: Endpointer | None = None,
    ) -> None:
        self.ws = ws
        self.stt = stt
        self.tts = tts
        self.respond = respond
        self.vad = endpointer or Endpointer()
        self._pending = b""
        self._turn: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()

    async def run(self) -> None:
        try:
            async for msg in self.ws:
                if msg.type == WSMsgType.BINARY:
                    await self._on_audio(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    self._on_control(json.loads(msg.data))
        finally:
            if self._turn:
                self._turn.cancel()

    def _on_control(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "playback":
            self.vad.assistant_speaking = bool(msg.get("playing"))

    async def _on_audio(self, data: bytes) -> None:
        self._pending += data
        while len(self._pending) >= FRAME_BYTES:
            frame, self._pending = self._pending[:FRAME_BYTES], self._pending[FRAME_BYTES:]
            event = self.vad.feed(frame)
            if event is None:
                continue
            if event.kind == "start":
                await self._interrupt()
                await self._send({"type": "state", "state": "hearing"})
            else:
                self._turn = asyncio.create_task(self._take_turn(event.audio))

    async def _interrupt(self) -> None:
        """The user started talking: stop whatever JARVIS was saying."""
        if self._turn and not self._turn.done():
            self._turn.cancel()
            await self._send({"type": "interrupt"})

    async def _take_turn(self, audio: bytes) -> None:
        try:
            await self._send({"type": "state", "state": "thinking"})
            t0 = time.perf_counter()
            text = await self.stt.transcribe(audio)
            t_stt = time.perf_counter() - t0
            if not text:
                await self._send({"type": "state", "state": "listening"})
                return
            log.info("Heard: %s", text)
            await self._send({"type": "transcript", "role": "user", "text": text})
            # Shielded: if the user interrupts while JARVIS is thinking, the answer is still
            # finished and saved to history (it may have set a reminder); only speech stops.
            reply_task = asyncio.ensure_future(self.respond(text))
            reply_task.add_done_callback(_log_failure)
            reply = await asyncio.shield(reply_task)
            t_llm = time.perf_counter() - t0 - t_stt
            await self._send({"type": "transcript", "role": "assistant", "text": reply})
            first = True
            for sentence in split_sentences(speakable(reply)):
                # aclosing: if the user interrupts, stop generating right away (frees the GPU).
                async with aclosing(self.tts.stream(sentence)) as chunks:
                    async for audio_out in chunks:
                        if first:
                            first = False
                            log.info(
                                "Voice timing: STT %.2fs, brain %.2fs, first sound %.2fs",
                                t_stt, t_llm, time.perf_counter() - t0 - t_stt - t_llm,
                            )  # fmt: skip
                        async with self._send_lock:
                            await self.ws.send_bytes(audio_out)
            await self._send({"type": "state", "state": "listening"})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Voice turn failed")
            await self._send({"type": "state", "state": "listening"})

    async def _send(self, msg: dict[str, Any]) -> None:
        if self.ws.closed:
            return
        async with self._send_lock:
            await self.ws.send_json(msg)


def _log_failure(task: asyncio.Future[str]) -> None:
    if not task.cancelled() and task.exception():
        log.error("Reply failed", exc_info=task.exception())


class VoiceServer:
    def __init__(
        self,
        stt: SpeechToText,
        tts: TextToSpeech,
        respond: Respond,
        token: str,
        host: str = "127.0.0.1",
        port: int = 8765,
        on_call_start: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not token:
            raise ValueError("An access token is required")
        self.stt = stt
        self.tts = tts
        self.respond = respond
        self._token = token.encode()
        self.host = host
        self.port = port
        self._runner: web.AppRunner | None = None
        self.on_call_start = on_call_start

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._websocket)
        app.router.add_get("/healthz", self._health)
        app.router.add_static("/static", STATIC_DIR)
        return app

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app(), access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        log.info("Voice server on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def _index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
        await ws.prepare(request)
        try:
            hello = await ws.receive_json(timeout=10)
            token = str(hello.get("token", "")).encode()
        except Exception:
            token = b""
        if not hmac.compare_digest(token, self._token):
            log.warning("Voice connection with a wrong access code from %s", request.remote)
            await asyncio.sleep(1)  # slows down guessing
            await ws.close(code=UNAUTHORIZED, message=b"unauthorized")
            return ws
        log.info("Voice call started")
        if self.on_call_start:
            # e.g. load the LLM now, so it's ready by the time the first sentence is spoken
            asyncio.create_task(self.on_call_start())
        await ws.send_json({"type": "ready", "sample_rate": self.tts.sample_rate})
        await VoiceSession(ws, self.stt, self.tts, self.respond).run()
        log.info("Voice call ended")
        return ws
