"""Voice pipeline tests: no GPU or speech models needed (STT/TTS are faked)."""

import asyncio
from array import array

import aiohttp.test_utils as atu
import pytest
from aiohttp import WSMsgType

from jarvis.voice.server import UNAUTHORIZED, Reply, VoiceServer, is_cancel, is_noise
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


async def test_talking_while_it_thinks_is_ignored() -> None:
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
        await ws.send_bytes(LOUD * 25 + QUIET * 40)  # sir talks again while JARVIS thinks
        await asyncio.sleep(0.3)
        release.set()
        got = []
        while (msg := await ws.receive(timeout=5)).type != WSMsgType.TEXT or msg.json() != {
            "type": "state",
            "state": "listening",
        }:
            got.append(msg.json() if msg.type == WSMsgType.TEXT else msg.data)
        assert {"type": "interrupt"} not in got  # not cut off
        assert any(isinstance(m, dict) and m.get("text") == "A long answer." for m in got)
        assert finished == ["what time is it"]  # only the first request was sent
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


# --- ambient mode (the hub on the PC) ---


class ScriptedSTT:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    async def transcribe(self, pcm16: bytes) -> str:
        return self.lines.pop(0)


async def ambient_client(lines: list[str], respond, engage_seconds: float = 60):
    server = VoiceServer(
        ScriptedSTT(list(lines)), FakeTTS(), respond, token="s3cret", engage_seconds=engage_seconds
    )
    client = atu.TestClient(atu.TestServer(server.app()))
    await client.start_server()
    ws = await client.ws_connect("/ws")
    await ws.send_json({"type": "hello", "token": "s3cret", "mode": "ambient"})
    await ws.receive_json(timeout=5)
    return client, ws


async def utter(ws) -> None:
    await ws.send_bytes(QUIET * 50 + LOUD * 25 + QUIET * 40)


async def drain(ws, until) -> list[object]:
    got: list[object] = []
    while True:
        msg = await ws.receive(timeout=2)
        got.append(msg.json() if msg.type == WSMsgType.TEXT else msg.data)
        if until(got[-1]):
            return got


def listening(m: object) -> bool:
    return m == {"type": "state", "state": "listening"}


async def test_ambient_answers_only_when_addressed_then_flows() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str | Reply:
        heard.append(text)
        if text == "I'm all good for now":  # the brain called stand_by
            return Reply("Very good, sir.", "stand_by")
        return "Certainly, sir."

    lines = [
        "the tv is on", "JARVIS, what's on my desk list?", "and the weather?",
        "I'm all good for now",
    ]  # fmt: skip
    client, ws = await ambient_client(lines, respond)
    try:
        await utter(ws)  # not addressed: silently ignored
        with pytest.raises(TimeoutError):
            await ws.receive(timeout=0.5)
        await utter(ws)  # addressed by name
        got = await drain(ws, listening)
        assert {"type": "engaged", "engaged": True} in got and b"Certainly, sir." in got
        await utter(ws)  # follow-up without the name: still engaged
        await drain(ws, listening)
        await utter(ws)  # sir is done: JARVIS stands by
        got = await drain(ws, listening)
        assert {"type": "engaged", "engaged": False} in got
        assert heard == lines[1:]
    finally:
        await client.close()


async def test_ambient_engagement_times_out() -> None:
    async def respond(text: str) -> str:
        return "Yes, sir."

    client, ws = await ambient_client(["jarvis?", "unaddressed"], respond, 0.3)
    try:
        await utter(ws)
        await drain(ws, listening)
        await drain(ws, lambda m: m == {"type": "engaged", "engaged": False})  # after 0.3 s
        await utter(ws)  # no longer engaged and not addressed: ignored
        with pytest.raises(TimeoutError):
            await ws.receive(timeout=0.5)
    finally:
        await client.close()


async def test_say_speaks_a_greeting_and_engages() -> None:
    client, ws = await ambient_client([], None)
    try:
        await ws.send_json({"type": "say", "text": "Good evening, sir."})
        got = await drain(ws, lambda m: m == {"type": "engaged", "engaged": True})
        assert got[0] == {
            "type": "transcript", "role": "assistant", "text": "Good evening, sir.",
            "spoken_only": True,
        }  # fmt: skip
        assert b"Good evening, sir." in got
    finally:
        await client.close()


async def test_mute_when_the_brain_says_so() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str | Reply:
        heard.append(text)
        if "shut" in text.lower():  # the brain understood "be quiet" and called go_quiet
            return Reply("", "mute")
        return "Certainly, sir."

    lines = ["shut up", "JARVIS, what time is it?", "Shut the fuck up."]
    client, ws = await ambient_client(lines, respond)
    try:
        await utter(ws)  # "shut up" to someone else, JARVIS not in a conversation: ignored
        with pytest.raises(TimeoutError):
            await ws.receive(timeout=0.5)
        await utter(ws)
        await drain(ws, listening)
        await utter(ws)  # mid-conversation, no name needed
        got = await drain(ws, listening)
        assert {"type": "mute"} in got and {"type": "engaged", "engaged": False} in got
        assert not any(isinstance(m, bytes) for m in got)  # said nothing
        assert heard == ["JARVIS, what time is it?", "Shut the fuck up."]
    finally:
        await client.close()


async def test_stand_by_waits_for_the_name_even_with_the_window_in_front() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str | Reply:
        heard.append(text)
        if text == "hang back":
            return Reply("Very good, sir.", "stand_by")
        return "Certainly, sir."

    lines = ["what's my day like", "hang back", "and tomorrow?", "JARVIS, and tomorrow?", "ok"]
    client, ws = await ambient_client(lines, respond)
    try:
        await ws.send_json({"type": "attention", "on": True})
        await ws.receive_json(timeout=2)  # engaged
        await utter(ws)
        await drain(ws, listening)
        await utter(ws)  # "hang back"
        got = await drain(ws, listening)
        assert b"Very good, sir." in got and {"type": "engaged", "engaged": False} in got
        await utter(ws)  # window still in front, but standing by: ignored
        with pytest.raises(TimeoutError):
            await ws.receive(timeout=0.5)
        await utter(ws)  # the name wakes it
        await drain(ws, listening)
        await utter(ws)  # and the conversation flows again without it
        await drain(ws, listening)
        assert heard == ["what's my day like", "hang back", "JARVIS, and tomorrow?", "ok"]
    finally:
        await client.close()


async def test_ambient_no_wake_word_while_the_window_is_in_front() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str:
        heard.append(text)
        return "Certainly, sir."

    client, ws = await ambient_client(["what's my day like", "and tomorrow?"], respond, 0.3)
    try:
        await ws.send_json({"type": "attention", "on": True})
        assert await ws.receive_json(timeout=2) == {"type": "engaged", "engaged": True}
        await utter(ws)  # no "JARVIS" needed
        await drain(ws, listening)
        await asyncio.sleep(0.5)  # longer than the engaged minute (0.3 s here)
        await utter(ws)  # still in front: still listening
        await drain(ws, listening)
        assert heard == ["what's my day like", "and tomorrow?"]
        await ws.send_json({"type": "attention", "on": False})
        await drain(ws, lambda m: m == {"type": "engaged", "engaged": False})  # after the grace
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("text", "noise"),
    [
        ("Hmm.", True),
        ("Mm-hmm.", True),
        ("Uh, um...", True),
        ("[coughs]", True),
        ("(clears throat)", True),
        ("Mew.", True),
        ("Okay.", False),
        ("Yes.", False),
        ("Hmm, what time is it?", False),
    ],
)
def test_is_noise(text: str, noise: bool) -> None:
    assert is_noise(text) is noise


async def test_ambient_ignores_noise_and_long_tv_stretches() -> None:
    heard: list[str] = []

    async def respond(text: str) -> str:
        heard.append(text)
        return "Certainly, sir."

    tv = " ".join(["we scan faces in the stadium and pick out people in costume"] * 5)
    client, ws = await ambient_client(["Hmm.", tv, "what's next on my calendar"], respond)
    try:
        await ws.send_json({"type": "attention", "on": True})
        await ws.receive_json(timeout=2)  # engaged
        await utter(ws)  # "Hmm."
        await drain(ws, listening)
        await utter(ws)  # the TV
        await drain(ws, listening)
        await utter(ws)
        await drain(ws, listening)
        assert heard == ["what's next on my calendar"]
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("text", "cancel"),
    [
        ("Stop.", True), ("Cancel that.", True), ("Never mind, JARVIS.", True),
        ("Jarvis, stop", True), ("No, forget it.", True), ("Wait, hold on", True),
        ("Hold on a sec", True), ("Actually, never mind", True), ("Don't do that", True),
        ("Play my liked songs", False), ("What's the weather", False),
        ("Stop telling me about the weather and play music right now please", False),
    ],
)  # fmt: skip
def test_is_cancel(text: str, cancel: bool) -> None:
    assert is_cancel(text) is cancel


async def test_while_busy_only_a_cancel_counts() -> None:
    started = asyncio.Event()
    cancelled: list[bool] = []
    heard: list[str] = []

    async def slow(text: str) -> str:
        heard.append(text)
        started.set()
        await asyncio.sleep(30)
        return "Playing it, sir."

    async def on_cancel() -> None:
        cancelled.append(True)

    server = VoiceServer(
        ScriptedSTT(["JARVIS, play Ol' reliable", "what's that noise", "never mind"]),
        FakeTTS(), slow, token="s3cret", on_cancel=on_cancel,
    )  # fmt: skip
    client = atu.TestClient(atu.TestServer(server.app()))
    await client.start_server()
    try:
        ws = await client.ws_connect("/ws")
        await ws.send_json({"type": "hello", "token": "s3cret", "mode": "ambient"})
        await ws.receive_json(timeout=5)
        await utter(ws)
        await asyncio.wait_for(started.wait(), 5)
        await utter(ws)  # ignored
        await asyncio.sleep(0.3)
        assert heard == ["JARVIS, play Ol' reliable"] and not cancelled
        await utter(ws)  # "never mind": stops the request
        got = await drain(ws, listening)
        assert cancelled == [True]
        assert {"type": "transcript", "role": "assistant", "text": "Cancelled, sir."} in got
        assert heard == ["JARVIS, play Ol' reliable"]
    finally:
        await client.close()
