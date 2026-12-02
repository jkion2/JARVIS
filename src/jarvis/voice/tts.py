"""Text-to-speech with Kokoro (82M-parameter model, ONNX on the CPU: ~5x faster than real time)."""

import asyncio
import logging
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/"
MODEL_FILES = ("kokoro-v1.0.onnx", "voices-v1.0.bin")


def _download(url: str, dest: Path) -> None:
    log.info("Downloading %s", dest.name)
    part = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        with part.open("wb") as f:
            for chunk in resp.iter_bytes(1 << 20):
                f.write(chunk)
    part.replace(dest)  # only a complete file gets the real name


class KokoroTTS:
    sample_rate = 24_000

    def __init__(self, models_dir: Path, voice: str, speed: float) -> None:
        self.dir = models_dir
        self.voice = voice  # bm_* are British male voices; bm_george suits JARVIS
        self.speed = speed
        self._kokoro = None
        self._lock = asyncio.Lock()

    def load(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        for name in MODEL_FILES:
            if not (self.dir / name).exists():
                _download(MODEL_URL + name, self.dir / name)
        from kokoro_onnx import Kokoro

        self._kokoro = Kokoro(str(self.dir / MODEL_FILES[0]), str(self.dir / MODEL_FILES[1]))
        if self.voice not in self._kokoro.get_voices():
            raise ValueError(f"Unknown TTS_VOICE {self.voice!r}")
        self._synthesize("Ready.")  # warm-up
        log.info("Kokoro TTS ready (voice %s)", self.voice)

    def _synthesize(self, text: str) -> bytes:
        import numpy as np

        assert self._kokoro is not None, "call load() first"
        samples, rate = self._kokoro.create(text, voice=self.voice, speed=self.speed, lang="en-gb")
        assert rate == self.sample_rate
        return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()

    async def synthesize(self, text: str) -> bytes:
        """16-bit little-endian mono PCM at 24 kHz."""
        async with self._lock:
            return await asyncio.to_thread(self._synthesize, text)
