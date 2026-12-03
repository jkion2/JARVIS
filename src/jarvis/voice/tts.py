"""Text-to-speech: Qwen3-TTS 1.7B, streamed, in JARVIS's own voice.

The voice is an original one, designed from a written description with Qwen3-TTS VoiceDesign
(see assets/README.md) and then cloned from that clip for every sentence, so it sounds the
same every time. faster-qwen3-tts (CUDA graphs) streams audio ~0.3 s after it starts and runs
2-3x faster than real time on an RTX 4070, so playback never waits on generation.
"""

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from pathlib import Path

log = logging.getLogger(__name__)

ASSETS = Path(__file__).parent / "assets"
VOICE_CLIP = ASSETS / "jarvis_voice.wav"
VOICE_CLIP_TEXT = (
    "Good morning. I've taken the liberty of checking the weather: it's rather pleasant, so "
    "you won't need a coat. Your first meeting is at half past nine, and I'd suggest leaving "
    "a little early. Shall I put the coffee on?"
)
CHUNK_STEPS = 8  # codec steps per streamed chunk (12 per second): ~0.67 s of audio


def to_pcm16(samples) -> bytes:  # numpy float array -> 16-bit little-endian PCM
    import numpy as np

    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


class QwenTTS:
    sample_rate = 24_000

    def __init__(self, model: str, temperature: float = 0.7) -> None:
        self.model_name = model
        # Lower than the library default (0.9): steadier pitch from sentence to sentence.
        self.temperature = temperature
        self._model = None
        self._lock = asyncio.Lock()  # one utterance at a time on the GPU

    def load(self) -> None:
        from faster_qwen3_tts import FasterQwen3TTS

        self._model = FasterQwen3TTS.from_pretrained(self.model_name)
        self._model.warmup()  # captures the CUDA graphs now rather than mid-call
        for _ in self._generate("Ready."):
            pass
        # Give back scratch memory from warm-up (~0.6 GB): the GPU is shared with the LLM.
        import torch

        torch.cuda.empty_cache()
        log.info("Qwen3-TTS ready (%s)", self.model_name)

    def _generate(self, text: str):
        assert self._model is not None, "call load() first"
        for audio, sr, _timing in self._model.generate_voice_clone_streaming(
            text=text,
            language="English",
            ref_audio=str(VOICE_CLIP),
            ref_text=VOICE_CLIP_TEXT,
            chunk_size=CHUNK_STEPS,
            temperature=self.temperature,
        ):
            assert sr == self.sample_rate
            yield to_pcm16(audio)

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        """Yield 24 kHz 16-bit mono PCM chunks as soon as each is generated.

        Generation runs on a worker thread; chunks cross over through a queue. If the
        consumer stops early (the user interrupted), the worker is told to stop too.
        """
        async with self._lock:
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue()
            stop = threading.Event()

            def worker() -> None:
                try:
                    for chunk in self._generate(text):
                        if stop.is_set():
                            break
                        loop.call_soon_threadsafe(queue.put_nowait, chunk)
                except BaseException as exc:  # surfaced to the consumer below
                    loop.call_soon_threadsafe(queue.put_nowait, exc)
                finally:
                    loop.call_soon_threadsafe(queue.put_nowait, None)

            thread = asyncio.create_task(asyncio.to_thread(worker))
            try:
                while (item := await queue.get()) is not None:
                    if isinstance(item, BaseException):
                        raise item
                    yield item
            finally:
                stop.set()
                await asyncio.shield(thread)  # don't start the next one while the GPU is busy
