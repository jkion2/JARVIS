"""Speech-to-text with faster-whisper (Whisper large-v3-turbo on the GPU)."""

import asyncio
import importlib.util
import logging
import os
import sys
import types
from pathlib import Path

log = logging.getLogger(__name__)

# Whisper sometimes "hears" these in noise; only drop them when they're the whole utterance.
HALLUCINATIONS = {"thank you.", "thanks for watching!", "you", "bye.", "."}


def _prepare_windows() -> None:
    """Windows-only setup before importing faster-whisper.

    * CUDA: cuBLAS/cuDNN come from NVIDIA's pip packages; Windows has to be told where
      their DLLs are.
    * PyAV: faster-whisper imports it to decode audio files. We pass raw PCM so it's never
      used, and Smart App Control blocks one of its DLLs, so stand in an empty module.
    """
    if sys.platform != "win32":
        return
    for pkg in ("nvidia.cublas", "nvidia.cudnn"):
        spec = importlib.util.find_spec(pkg)
        if spec and spec.submodule_search_locations:
            bin_dir = os.path.join(next(iter(spec.submodule_search_locations)), "bin")
            if os.path.isdir(bin_dir):
                os.add_dll_directory(bin_dir)
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
    try:
        import av  # noqa: F401
    except ImportError:
        for name in [m for m in sys.modules if m == "av" or m.startswith("av.")]:
            del sys.modules[name]
        sys.modules["av"] = types.ModuleType("av")


class WhisperSTT:
    sample_rate = 16_000

    def __init__(self, model: str, device: str, models_dir: Path, language: str = "en") -> None:
        self.model_name = model
        self.device = device
        self.download_root = models_dir / "whisper"
        self.language = language
        self._model = None
        self._lock = asyncio.Lock()  # one transcription at a time on the GPU

    def load(self) -> None:
        """Load the model (downloads ~1.6 GB the first time) and warm up the GPU."""
        _prepare_windows()
        import numpy as np
        from faster_whisper import WhisperModel

        compute_type = "float16" if self.device == "cuda" else "int8"
        self._model = WhisperModel(
            self.model_name,
            device=self.device,
            compute_type=compute_type,
            download_root=str(self.download_root),
        )
        # The first transcription is slow (CUDA kernels compile); do it now, not mid-call.
        list(self._model.transcribe(np.zeros(16_000, np.float32), language=self.language)[0])
        log.info("Whisper %s ready on %s", self.model_name, self.device)

    def _transcribe(self, pcm16: bytes) -> str:
        import numpy as np

        assert self._model is not None, "call load() first"
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _ = self._model.transcribe(
            audio,
            language=self.language,
            beam_size=1,  # greedy: much faster, barely less accurate for short commands
            vad_filter=True,  # Silero VAD drops non-speech (coughs, music, echo)
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.6).strip()
        return "" if text.lower() in HALLUCINATIONS else text

    async def transcribe(self, pcm16: bytes) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._transcribe, pcm16)
