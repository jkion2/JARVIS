"""Speech-to-text with faster-whisper (Whisper large-v3-turbo on the GPU)."""

import asyncio
import ctypes
import glob
import importlib.util
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

# Whisper sometimes "hears" these in noise; only drop them when they're the whole utterance.
HALLUCINATIONS = {"thank you.", "thanks for watching!", "you", "bye.", "."}


def _preload_cuda_libraries() -> None:
    """Make cuBLAS and cuDNN findable for CTranslate2 (Whisper's engine).

    PyTorch (installed for the TTS model) already ships them as NVIDIA pip packages, so
    load those instead of requiring a system-wide CUDA install.
    """
    spec = importlib.util.find_spec("nvidia")
    if not spec or not spec.submodule_search_locations:
        return
    root = next(iter(spec.submodule_search_locations))
    for pattern in ("cublas/lib/libcublasLt.so.*", "cublas/lib/libcublas.so.*",
                    "cudnn/lib/libcudnn*.so.*"):  # fmt: skip
        for lib in sorted(glob.glob(os.path.join(root, pattern))):
            try:
                ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
            except OSError:
                log.debug("Could not preload %s", lib)


class WhisperSTT:
    sample_rate = 16_000

    def __init__(
        self,
        model: str,
        device: str,
        models_dir: Path,
        compute_type: str = "int8_float16",
        language: str = "en",
    ) -> None:
        self.model_name = model
        self.device = device
        self.compute_type = compute_type if device == "cuda" else "int8"
        self.download_root = models_dir / "whisper"
        self.language = language
        self._model = None
        self._lock = asyncio.Lock()  # one transcription at a time on the GPU
        # Sir's names (playlists, servers, friends), so "Ol' reliable" isn't "All Reliable".
        self.hotwords: str | None = None

    def load(self) -> None:
        """Load the model (downloads ~1.6 GB the first time) and warm up the GPU."""
        _preload_cuda_libraries()
        import numpy as np
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            self.model_name,
            device=self.device,
            compute_type=self.compute_type,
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
            hotwords=self.hotwords,
        )
        text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.6).strip()
        return "" if text.lower() in HALLUCINATIONS else text

    async def transcribe(self, pcm16: bytes) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._transcribe, pcm16)
