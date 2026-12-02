"""End-to-end voice test with the real models, no phone needed.

Usage:  uv run python scripts/voice_roundtrip.py ["question" ...]

Kokoro speaks each question, the audio is streamed in real time over the WebSocket exactly
like the phone does, and the script reports what Whisper heard, what JARVIS answered, and
the latency that matters: from the moment you stop talking to the first sound of the reply.
Uses a throwaway in-memory database, so your real history isn't touched.
"""

import asyncio
import logging
import secrets
import sys
import time

import httpx
import numpy as np
from aiohttp import ClientSession, WSMsgType

from jarvis.brain import Brain
from jarvis.clock import Clock
from jarvis.config import Settings
from jarvis.llm.ollama_provider import OllamaProvider
from jarvis.memory import Database
from jarvis.skills import SkillContext, SkillRegistry
from jarvis.voice.server import VoiceServer
from jarvis.voice.stt import WhisperSTT
from jarvis.voice.tts import KokoroTTS
from jarvis.voice.vad import FRAME_BYTES

QUESTIONS = ["What time is it?", "Do I need an umbrella today?", "Tell me a fun fact about owls."]
PORT = 8799


def to_16k(pcm24: bytes) -> bytes:
    x = np.frombuffer(pcm24, np.int16).astype(np.float32)
    idx = np.linspace(0, len(x) - 1, int(len(x) * 16_000 / 24_000))
    return np.interp(idx, np.arange(len(x)), x).astype(np.int16).tobytes()


async def ask(url: str, token: str, speech: bytes) -> None:
    silence = bytes(FRAME_BYTES * 25)  # 0.5 s
    audio = silence + speech + silence * 3
    async with ClientSession() as session, session.ws_connect(url) as ws:
        await ws.send_json({"type": "hello", "token": token})
        await ws.receive_json()
        speech_end = len(silence) + len(speech)
        stopped_talking = 0.0
        for i in range(0, len(audio), FRAME_BYTES * 5):  # 100 ms chunks, in real time
            await ws.send_bytes(audio[i : i + FRAME_BYTES * 5])
            if i <= speech_end < i + FRAME_BYTES * 5:
                stopped_talking = time.perf_counter()
            await asyncio.sleep(0.1)
        first_audio = None
        while True:
            msg = await ws.receive(timeout=60)
            if msg.type == WSMsgType.BINARY and first_audio is None:
                first_audio = time.perf_counter() - stopped_talking
            elif msg.type == WSMsgType.TEXT:
                data = msg.json()
                if data["type"] == "transcript":
                    print(f"  {data['role']:>9}: {data['text']}")
                if data.get("state") == "listening":
                    break
        print(f"  latency (stopped talking -> first sound): {first_audio:.2f}s"
              if first_audio else "  (no audio reply)")  # fmt: skip


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("jarvis.voice.server").setLevel(logging.INFO)
    settings = Settings()  # type: ignore[call-arg]  # reads .env for the model settings
    db = Database(":memory:")
    await db.connect()
    try:
        async with httpx.AsyncClient(timeout=15) as http:
            clock = Clock(settings.timezone)
            ctx = SkillContext(settings.allowed_user_id, db, http, clock, settings)
            llm = OllamaProvider(
                host=settings.ollama_host, model=settings.ollama_model,
                num_ctx=settings.ollama_num_ctx, temperature=settings.ollama_temperature,
                think=settings.ollama_think, keep_alive=settings.ollama_keep_alive,
                timeout=settings.ollama_timeout,
            )  # fmt: skip
            brain = Brain(llm, db, SkillRegistry.discover(ctx), clock, home=settings.home_name,
                          history_messages=10, max_tool_rounds=5)  # fmt: skip
            stt = WhisperSTT(settings.whisper_model, settings.whisper_device, settings.models_dir)
            tts = KokoroTTS(settings.models_dir, settings.tts_voice, settings.tts_speed)
            t0 = time.perf_counter()
            await asyncio.gather(asyncio.to_thread(stt.load), asyncio.to_thread(tts.load))
            print(f"models loaded in {time.perf_counter() - t0:.1f}s")
            await llm.chat([], [])  # load the LLM into VRAM

            async def respond(text: str) -> str:
                return await brain.respond(0, text, spoken=True)

            token = secrets.token_urlsafe(16)
            server = VoiceServer(stt, tts, respond, token, "127.0.0.1", PORT)
            await server.start()
            try:
                # A different voice for "you" than JARVIS's, like a real second speaker.
                user_voice = KokoroTTS(settings.models_dir, "af_heart", 1.0)
                user_voice.load()
                for question in sys.argv[1:] or QUESTIONS:
                    print(f'\nYou say: "{question}"')
                    speech = to_16k(await user_voice.synthesize(question))
                    await ask(f"ws://127.0.0.1:{PORT}/ws", token, speech)
            finally:
                await server.stop()
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
