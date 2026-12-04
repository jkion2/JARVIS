"""The voice web app: serves the phone page and runs calls over a WebSocket.

Protocol (one WebSocket per call):
  client → server  text   {"type": "hello", "token": "...", "mode"?: "ambient"}  first, within 10 s
                   binary 16 kHz 16-bit mono PCM from the mic, continuously
                   text   {"type": "playback", "playing": bool}    is the phone speaking?
                   text   {"type": "say", "text": "..."}            speak this (e.g. a greeting)
                   text   {"type": "attention", "on": bool}       ambient: the JARVIS window is
                                                                   in front, so no wake word
  server → client  text   {"type": "ready", "sample_rate": 24000}
                   text   {"type": "state", "state": "listening|hearing|thinking"}
                   text   {"type": "transcript", "role": "user|assistant", "text": "...",
                                                 "spoken_only"?: true}
                   text   {"type": "engaged", "engaged": bool}      ambient mode only
                   text   {"type": "interrupt"}                    stop playing now (barge-in)
                   text   {"type": "mute"}                         sir told JARVIS to be quiet
                                                                   (the brain decides): stop
                                                                   sending the mic until sir
                                                                   turns it back on
                   binary 24 kHz 16-bit mono PCM, streamed in chunks of ~0.7 s

Modes: a phone call answers everything you say. "ambient" (the hub on the PC, listening all
day) answers only when addressed by name ("JARVIS, ..."), then stays engaged for a minute so
the conversation flows. When sir says he's done ("hang back", "I'm all good for now"; the
brain decides), JARVIS stands by: it answers nothing until it hears its name again, even
with its window in front.

Security: binds to localhost and is reached only through `tailscale serve` (HTTPS, your
devices only), plus an access code checked in constant time.
"""

import asyncio
import dataclasses
import hmac
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any, Protocol

from aiohttp import WSMsgType, web

from jarvis.voice.text import speakable, speech_chunks
from jarvis.voice.vad import FRAME_BYTES, Endpointer

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
UNAUTHORIZED = 4401  # WebSocket close code the page treats as "wrong access code"


@dataclasses.dataclass(frozen=True)
class Reply:
    text: str
    action: str | None = None  # "mute" or "stand_by": sir told JARVIS to go quiet


Respond = Callable[[str], Awaitable["str | Reply"]]

# Whisper spells the name a few ways; this also catches "Jervis" and "Jarvus".
WAKE_WORD = re.compile(r"\bj[ae]rv[iu]s\b", re.IGNORECASE)
ENGAGE_SECONDS = 60.0
# If the answer takes longer than this (it's doing something on the PC), say so first.
HOLD_ON_SECONDS = 2.5
HOLD_ON = "One moment, sir."
CANCELLED = "Cancelled, sir."

# While JARVIS is busy with a request, only these get through: anything else sir says is
# ignored until the answer comes. Checked in code because it must work instantly, while the
# model is busy with the request itself.
CANCEL = re.compile(
    r"(?:(?:no|nah|ok|okay|hey|actually|oh|wait|jarvis)\s+)*"
    r"(?:(?:stop|cancel|abort|never\s?mind|forget\s+(?:it|that|about\s+it)|scratch\s+that"
    r"|don'?t\s+(?:do\s+(?:it|that)|bother))(?:\s+[\w']+){0,3}"
    r"|(?:wait|hold\s+on|hang\s+on)(?:\s+(?:jarvis|please|a\s+(?:sec|second|minute)))*)"
)


def is_cancel(text: str) -> bool:
    words = " ".join(re.findall(r"[a-z']+", text.lower()))
    return len(words.split()) <= 7 and bool(CANCEL.fullmatch(words))


# Whisper hears a throat-clear or "hmm" as these; on their own they're not speech.
FILLERS = {
    "hmm", "hm", "hmmm", "mm", "mmm", "mhm", "uh", "um", "uhm", "umm", "ah", "oh", "er", "erm",
    "huh", "mew", "eh", "ahem", "cough", "coughs", "coughing", "sigh", "sighs", "clears",
    "clearing", "throat", "laughs", "laughing", "music", "silence", "inaudible", "blank_audio",
}  # fmt: skip
SOUND_TAG = re.compile(r"[\[(*][^\])*]*[\])*]")  # [coughs], (clears throat), *sigh*
# Unless it says "JARVIS", a long monologue is the TV or a video, not sir talking to JARVIS.
MAX_UNADDRESSED_WORDS = 40


def is_noise(text: str) -> bool:
    words = re.findall(r"[a-z_']+", SOUND_TAG.sub(" ", text.lower()))
    return all(w in FILLERS for w in words)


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
        *,
        ambient: bool = False,
        engage_seconds: float = ENGAGE_SECONDS,
        on_cancel: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.ws = ws
        self.on_cancel = on_cancel  # stops the work on the brain's side (remote brain)
        self._busy: asyncio.Future[str | Reply] | None = None  # the request being worked on
        self._cancelled = False
        self.stt = stt
        self.tts = tts
        self.respond = respond
        self.vad = endpointer or Endpointer()
        self._pending = b""
        self._turn: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self.ambient = ambient
        self.engage_seconds = engage_seconds
        self._engaged_until = 0.0
        self._expiry: asyncio.Task[None] | None = None
        self._attention = False  # sir has the JARVIS window in front
        self._standby = False  # sir said he's done: only "JARVIS" wakes it

    async def run(self) -> None:
        try:
            async for msg in self.ws:
                if msg.type == WSMsgType.BINARY:
                    await self._on_audio(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    self._on_control(json.loads(msg.data))
        finally:
            for task in (self._turn, self._expiry):
                if task:
                    task.cancel()

    def _on_control(self, msg: dict[str, Any]) -> None:
        if msg.get("type") == "playback":
            self.vad.assistant_speaking = bool(msg.get("playing"))
        elif msg.get("type") == "attention" and self.ambient:
            asyncio.create_task(self._set_attention(bool(msg.get("on"))))
        elif msg.get("type") == "say" and str(msg.get("text", "")).strip():
            prev = self._turn
            self._turn = asyncio.create_task(self._say(str(msg["text"]).strip(), prev))

    # --- ambient mode: answer only when addressed, then stay engaged for a while --------------

    @property
    def engaged(self) -> bool:
        if time.monotonic() < self._engaged_until:
            return True
        return not self._standby and (not self.ambient or self._attention)

    async def _set_attention(self, on: bool) -> None:
        if on == self._attention:
            return
        was = self.engaged
        self._attention = on
        now = self.engaged
        if now and not was:
            await self._send({"type": "engaged", "engaged": True})
        elif was and not now:
            await self._engage()  # switched away mid-conversation: the usual minute's grace

    async def _stand_by(self) -> None:
        """Sir is done for now: silent until he says "JARVIS", window in front or not."""
        self._standby = True
        self._engaged_until = 0.0
        if self._expiry:
            self._expiry.cancel()
        await self._send({"type": "engaged", "engaged": False})

    async def _engage(self) -> None:
        was = self.engaged
        self._engaged_until = time.monotonic() + self.engage_seconds
        if not was:
            await self._send({"type": "engaged", "engaged": True})
        if self._expiry:
            self._expiry.cancel()
        self._expiry = asyncio.create_task(self._expire())

    async def _expire(self) -> None:
        await asyncio.sleep(self.engage_seconds)
        await self._disengage()

    async def _disengage(self) -> None:
        if self._engaged_until:
            self._engaged_until = 0.0
            if not self._attention:
                await self._send({"type": "engaged", "engaged": False})

    async def _on_audio(self, data: bytes) -> None:
        self._pending += data
        while len(self._pending) >= FRAME_BYTES:
            frame, self._pending = self._pending[:FRAME_BYTES], self._pending[FRAME_BYTES:]
            event = self.vad.feed(frame)
            if event is None:
                continue
            if event.kind == "start":
                if self.busy:
                    continue  # working on a request: only a cancel counts (checked below)
                # Don't stop talking yet: it may be a cough or a "hmm". JARVIS stops once the
                # sound turns out to be words meant for it (in _take_turn).
                if self.engaged and not self.ambient:
                    await self._interrupt()
                if self.engaged:
                    await self._send({"type": "state", "state": "hearing"})
            elif self.busy:
                # Kept apart from the turn in progress, so it isn't interrupted.
                asyncio.create_task(self._while_busy(event.audio))
            else:
                prev = self._turn
                self._turn = asyncio.create_task(self._take_turn(event.audio, prev))

    @property
    def busy(self) -> bool:
        """Thinking or acting on a request (not yet speaking the answer)."""
        return self._busy is not None and not self._busy.done()

    async def _while_busy(self, audio: bytes) -> None:
        """Sir spoke while JARVIS was working: ignored, unless he's calling it off."""
        try:
            text = await self.stt.transcribe(audio)
            if not text or not self.busy:
                return
            if not is_cancel(text):
                log.info("Ignored while busy: %s", text)
                return
            log.info("Cancelled by voice: %s", text)
            await self._send({"type": "transcript", "role": "user", "text": text})
            self._cancelled = True
            if self._busy:
                self._busy.cancel()
            if self.on_cancel:
                await self.on_cancel()
        except Exception:
            log.exception("Handling speech while busy failed")

    async def _interrupt(self) -> None:
        """The user started talking: stop whatever JARVIS was saying."""
        if self._turn and not self._turn.done():
            self._turn.cancel()
            await self._send({"type": "interrupt"})

    async def _take_turn(self, audio: bytes, prev: "asyncio.Task[None] | None" = None) -> None:
        try:
            engaged = self.engaged
            if engaged:
                await self._send({"type": "state", "state": "thinking"})
            t0 = time.perf_counter()
            text = await self.stt.transcribe(audio)
            t_stt = time.perf_counter() - t0
            if not text or is_noise(text):
                if text:
                    log.debug("Ignored noise: %s", text)
                if engaged:
                    await self._send({"type": "state", "state": "listening"})
                return
            addressed = bool(WAKE_WORD.search(text))
            if self.ambient and not addressed and len(text.split()) > MAX_UNADDRESSED_WORDS:
                log.info("Ignored a long unaddressed stretch (TV?): %.60s...", text)
                if engaged:
                    await self._send({"type": "state", "state": "listening"})
                return
            if not engaged and not addressed:
                log.debug("Not addressed: %s", text)
                return
            self._standby = False
            if prev and not prev.done():  # addressed while JARVIS was still talking
                prev.cancel()
                await self._send({"type": "interrupt"})
            log.info("Heard: %s", text)
            if not engaged:
                await self._send({"type": "state", "state": "thinking"})
            await self._send({"type": "transcript", "role": "user", "text": text})
            # Shielded: if the user interrupts while JARVIS is thinking, the answer is still
            # finished and saved to history (it may have set a reminder); only speech stops.
            reply_task = asyncio.ensure_future(self.respond(text))
            reply_task.add_done_callback(_log_failure)
            self._busy, self._cancelled = reply_task, False
            try:
                try:
                    answer = await asyncio.wait_for(asyncio.shield(reply_task), HOLD_ON_SECONDS)
                except TimeoutError:
                    await self._speak(HOLD_ON)
                    answer = await asyncio.shield(reply_task)
            except asyncio.CancelledError:
                if not (self._cancelled and reply_task.cancelled()):
                    raise
                await self._send({"type": "interrupt"})  # cut "One moment" short
                await self._send({"type": "transcript", "role": "assistant", "text": CANCELLED})
                await self._speak(CANCELLED)
                await self._send({"type": "state", "state": "listening"})
                return
            finally:
                self._busy = None
            reply = answer if isinstance(answer, Reply) else Reply(answer)
            t_llm = time.perf_counter() - t0 - t_stt
            if reply.action == "mute":
                await self._mute(text, None)
                return
            if reply.text:
                await self._send({"type": "transcript", "role": "assistant", "text": reply.text})
                t_first = await self._speak(reply.text)
                log.info(
                    "Voice timing: STT %.2fs, brain %.2fs, first sound %.2fs",
                    t_stt, t_llm, t_first,
                )  # fmt: skip
            if reply.action == "stand_by":
                log.info("Standing by: %s", text)
                await self._stand_by()
            elif self.ambient:
                await self._engage()
            await self._send({"type": "state", "state": "listening"})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Voice turn failed")
            await self._send({"type": "state", "state": "listening"})

    async def _mute(self, text: str, prev: "asyncio.Task[None] | None") -> None:
        """Go quiet at once; the page stops sending the mic until sir turns it back on."""
        log.info("Muted by voice: %s", text)
        if prev and not prev.done():
            prev.cancel()
        await self._send({"type": "interrupt"})
        await self._send({"type": "mute"})
        await self._disengage()
        await self._send({"type": "state", "state": "listening"})

    async def _say(self, text: str, prev: "asyncio.Task[None] | None") -> None:
        """Speak without being asked (a greeting), then listen for a reply without the name."""
        try:
            if prev and not prev.done():
                prev.cancel()
                await self._send({"type": "interrupt"})
            await self._send(
                {"type": "transcript", "role": "assistant", "text": text, "spoken_only": True}
            )
            await self._speak(text)
            if self.ambient:
                await self._engage()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Speaking failed")

    async def _speak(self, text: str) -> float:
        """Stream the speech; returns seconds until the first audio was ready."""
        t0 = time.perf_counter()
        first: float | None = None
        for sentence in speech_chunks(speakable(text)):
            # aclosing: if the user interrupts, stop generating right away (frees the GPU).
            async with aclosing(self.tts.stream(sentence)) as chunks:
                async for audio_out in chunks:
                    if first is None:
                        first = time.perf_counter() - t0
                    async with self._send_lock:
                        await self.ws.send_bytes(audio_out)
        return first or 0.0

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
        engage_seconds: float = ENGAGE_SECONDS,
        on_cancel: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not token:
            raise ValueError("An access token is required")
        self.on_cancel = on_cancel
        self.stt = stt
        self.tts = tts
        self.respond = respond
        self._token = token.encode()
        self.host = host
        self.port = port
        self._runner: web.AppRunner | None = None
        self.on_call_start = on_call_start
        self.engage_seconds = engage_seconds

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
        hello: dict[str, Any] = {}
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
        ambient = hello.get("mode") == "ambient"
        log.info("Voice %s started", "hub (ambient)" if ambient else "call")
        if self.on_call_start:
            # e.g. load the LLM now, so it's ready by the time the first sentence is spoken
            asyncio.create_task(self.on_call_start())
        await ws.send_json({"type": "ready", "sample_rate": self.tts.sample_rate})
        await VoiceSession(
            ws, self.stt, self.tts, self.respond,
            ambient=ambient, engage_seconds=self.engage_seconds, on_cancel=self.on_cancel,
        ).run()  # fmt: skip
        log.info("Voice call ended")
        return ws
