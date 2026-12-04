"""Voice pipeline tests: no GPU or speech models needed (STT/TTS are faked)."""

import asyncio
from array import array

import aiohttp.test_utils as atu
import pytest
from aiohttp import WSMsgType

from jarvis.voice.server import UNAUTHORIZED, VoiceServer
from jarvis.voice.text import speakable, speech_chunks, split_sentences
from jarvis.voice.vad import FRAME_BYTES, Endpointer, frame_db

# --- text ---


def test_speakable_strips_markdown_and_emoji() -> None:
    reply = "**Calendar:**\n- 3:00 PM–4:00 PM: Dentist\n- `Gym`\n🔔 See [the docs](https://x.y)"
    assert speakable(reply) == "Calendar: 3:00 PM to 4:00 PM: Dentist. Gym. See the docs."


def test_split_sentences_merges_short_and_abbreviations() -> None:
    text = "Sure. Your dentist is Dr. Patel. The appointment is at 3 PM tomorrow!"
    assert split_sentences(text) == [
        "Sure. Your dentist is Dr. Patel.",
        "The appointment is at 3 PM tomorrow!",
    ]


def test_split_sentences_breaks_long_sentences_at_commas() -> None:
    long = ", ".join(["item number something"] * 30) + "."
    chunks = split_sentences(long)
    assert len(chunks) > 1 and all(len(c) <= 250 for c in chunks)
    assert " ".join(chunks) == long


# --- endpointing ---


def frame(amplitude: int) -> bytes:
    """20 ms of a square wave; RMS equals the amplitude."""
    samples = array("h", [amplitude if i % 2 else -amplitude for i in range(FRAME_BYTES // 2)])
    return samples.tobytes()


QUIET, MEDIUM, LOUD = frame(50), frame(600), frame(8000)  # ≈ -56, -35, -12 dBFS


def feed(vad: Endpointer, f: bytes, n: int) -> list[str]:
    return [e.kind for _ in range(n) if (e := vad.feed(f))]


def test_frame_db() -> None:
    assert frame_db(frame(32767)) == pytest.approx(0, abs=0.1)
    assert frame_db(QUIET) == pytest.approx(-56.3, abs=0.2)


def test_detects_an_utterance() -> None:
    vad = Endpointer()
    assert feed(vad, QUIET, 50) == []
    assert feed(vad, LOUD, 25) == ["start"]  # 0.5 s of speech
    events = [vad.feed(QUIET) for _ in range(40)]  # 0.8 s of silence ends it
    (end,) = [e for e in events if e]
    assert end.kind == "end"
    # Includes the pre-roll and trailing silence, at least the 0.5 s of speech.
    assert len(end.audio) >= 25 * FRAME_BYTES


def test_short_click_is_ignored() -> None:
    vad = Endpointer()
    feed(vad, QUIET, 50)
    assert feed(vad, LOUD, 3) == []  # 60 ms
    assert feed(vad, QUIET, 50) == []


def test_barge_in_needs_a_louder_voice() -> None:
    vad = Endpointer()
    feed(vad, QUIET, 50)
    vad.assistant_speaking = True
    assert feed(vad, MEDIUM, 30) == []  # could be echo of JARVIS itself
    assert feed(vad, LOUD, 30) == ["start"]

    vad = Endpointer()
    feed(vad, QUIET, 50)
    assert feed(vad, MEDIUM, 30) == ["start"]  # the same level counts when JARVIS is quiet


def test_noise_floor_adapts() -> None:
    vad = Endpointer()
    feed(vad, MEDIUM, 3)  # too short to trigger, so treated as background
    feed(vad, QUIET, 200)
    assert vad.floor_db == pytest.approx(-56.3, abs=1)


# --- server ---


REPLY = "It's **3 PM** right now. Anything else? 😀"


class FakeSTT:
    async def transcribe(self, pcm16: bytes) -> str:
        return "what time is it"


class FakeTTS:
    sample_rate = 24_000

    async def stream(self, text: str):
        yield text.encode()  # stands in for audio so the test can read it


async def connect(respond):
    server = VoiceServer(FakeSTT(), FakeTTS(), respond, token="s3cret")
    client = atu.TestClient(atu.TestServer(server.app()))
    await client.start_server()
    return client


async def test_page_is_served() -> None:
    client = await connect(None)
    try:
        resp = await client.get("/")
        assert resp.status == 200 and "JARVIS" in await resp.text()
        assert (await client.get("/static/app.js")).status == 200
    finally:
        await client.close()


async def test_wrong_token_is_rejected() -> None:
    client = await connect(None)
    try:
        ws = await client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "token": "guess"})
        msg = await ws.receive(timeout=5)
        assert msg.type == WSMsgType.CLOSE and msg.data == UNAUTHORIZED
    finally:
        await client.close()


async def test_full_turn() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str:
        heard.append(text)
        return REPLY

    client = await connect(respond)
    try:
        ws = await client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "token": "s3cret"})
        assert (await ws.receive_json(timeout=5)) == {"type": "ready", "sample_rate": 24000}

        # Silence, then speech, then silence, as the phone would stream it.
        await ws.send_bytes(QUIET * 50 + LOUD * 25 + QUIET * 40)

        received: list[object] = []
        while not (received and received[-1] == {"type": "state", "state": "listening"}):
            msg = await ws.receive(timeout=5)
            received.append(msg.json() if msg.type == WSMsgType.TEXT else msg.data)

        assert heard == ["what time is it"]
        assert received == [
            {"type": "state", "state": "hearing"},
            {"type": "state", "state": "thinking"},
            {"type": "transcript", "role": "user", "text": "what time is it"},
            {
                "type": "transcript",
                "role": "assistant",
                "text": "It's **3 PM** right now. Anything else? 😀",
            },
            b"It's 3 PM right now. Anything else?",  # one TTS call, no Markdown or emoji
            {"type": "state", "state": "listening"},
        ]
    finally:
        await client.close()


async def test_barge_in_stops_speech_but_reply_is_kept() -> None:
    release = asyncio.Event()
    finished: list[str] = []

    async def slow_respond(text: str) -> str:
        await release.wait()
        finished.append(text)
        return "A long answer."

    client = await connect(slow_respond)
    try:
        ws = await client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "token": "s3cret"})
        await ws.receive_json(timeout=5)
        await ws.send_bytes(QUIET * 50 + LOUD * 25 + QUIET * 40)
        while (await ws.receive_json(timeout=5)).get("role") != "user":
            pass
        await ws.send_bytes(LOUD * 25)  # user talks again while JARVIS is thinking
        kinds = {(await ws.receive_json(timeout=5))["type"] for _ in range(2)}
        assert kinds == {"interrupt", "state"}
        release.set()
        await asyncio.sleep(0.1)
        assert finished == ["what time is it"]  # the first reply still completed (and saved)
    finally:
        await client.close()


def test_settings_require_token_when_voice_enabled() -> None:
    from pydantic import ValidationError

    from tests.conftest import make_settings

    with pytest.raises(ValidationError, match="VOICE_TOKEN"):
        make_settings(voice_enabled=True)
    assert make_settings(voice_enabled=True, voice_token="x").voice_enabled


def test_speech_chunks_keep_a_reply_together() -> None:
    assert speech_chunks("One thing. Another thing! A third?") == [
        "One thing. Another thing! A third?"
    ]
    long = " ".join(f"Sentence number {i} is here." for i in range(40))
    chunks = speech_chunks(long)
    assert len(chunks) > 1 and all(len(c) <= 400 for c in chunks)
    assert " ".join(chunks) == long
