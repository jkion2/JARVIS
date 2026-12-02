"""Endpointing: find where an utterance starts and ends in a stream of mic audio.

Energy-based, with a noise floor that adapts to the room. The browser already applies echo
cancellation and noise suppression, so loudness is a good enough signal; Whisper then runs
its own neural VAD over each utterance to drop anything that wasn't speech.

While JARVIS is talking, starting a new utterance needs a louder and longer sound, so leftover
echo of its own voice doesn't interrupt it, but you still can ("barge-in").
"""

import math
import sys
from array import array
from collections import deque
from dataclasses import dataclass
from typing import Literal

SAMPLE_RATE = 16_000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 16-bit mono


@dataclass(frozen=True)
class VadEvent:
    kind: Literal["start", "end"]
    audio: bytes = b""  # the whole utterance, on "end"


def frame_db(frame: bytes) -> float:
    """Loudness of 16-bit PCM in dBFS (0 = full scale, quieter is more negative)."""
    samples = array("h")
    samples.frombytes(frame)
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return -100.0
    mean_square = sum(s * s for s in samples) / len(samples)
    return 10 * math.log10(mean_square / 32768**2 + 1e-12)


class Endpointer:
    def __init__(
        self,
        *,
        margin_db: float = 12.0,
        barge_in_margin_db: float = 24.0,
        min_threshold_db: float = -50.0,
        start_ms: int = 160,
        barge_in_start_ms: int = 320,
        end_silence_ms: int = 600,
        preroll_ms: int = 300,
        max_utterance_ms: int = 30_000,
    ) -> None:
        self.margin_db = margin_db
        self.barge_in_margin_db = barge_in_margin_db
        self.min_threshold_db = min_threshold_db
        self.start_ms = start_ms
        self.barge_in_start_ms = barge_in_start_ms
        self.end_silence_ms = end_silence_ms
        self.max_utterance_bytes = max_utterance_ms // FRAME_MS * FRAME_BYTES
        self.assistant_speaking = False  # set while the phone is playing JARVIS's voice
        self.floor_db = -60.0
        self._preroll: deque[bytes] = deque(maxlen=preroll_ms // FRAME_MS)
        self._loud_ms = 0
        self._silent_ms = 0
        self._speech: bytearray | None = None

    @property
    def in_speech(self) -> bool:
        return self._speech is not None

    def _start_threshold(self) -> float:
        margin = self.barge_in_margin_db if self.assistant_speaking else self.margin_db
        return max(self.floor_db + margin, self.min_threshold_db)

    def feed(self, frame: bytes) -> VadEvent | None:
        """Feed one 20 ms frame; returns an event when speech starts or ends."""
        level = frame_db(frame)
        if self._speech is None:
            return self._idle(frame, level)
        return self._speaking(frame, level)

    def _idle(self, frame: bytes, level: float) -> VadEvent | None:
        # Keep a little audio from before the trigger, so the first syllable isn't clipped.
        self._preroll.append(frame)
        if level >= self._start_threshold():
            self._loud_ms += FRAME_MS
            needed = self.barge_in_start_ms if self.assistant_speaking else self.start_ms
            if self._loud_ms >= needed:
                self._speech = bytearray(b"".join(self._preroll))
                self._preroll.clear()
                self._loud_ms = self._silent_ms = 0
                return VadEvent("start")
            return None
        self._loud_ms = 0
        # Background noise: follow it down quickly, up slowly.
        if level < self.floor_db:
            self.floor_db = max(level, -80.0)
        else:
            self.floor_db += (level - self.floor_db) * 0.05
        return None

    def _speaking(self, frame: bytes, level: float) -> VadEvent | None:
        assert self._speech is not None
        self._speech += frame
        # A slightly lower bar to keep going than to start (hysteresis), so quiet word
        # endings don't count as silence.
        if level >= max(self.floor_db + self.margin_db - 4, self.min_threshold_db - 4):
            self._silent_ms = 0
        else:
            self._silent_ms += FRAME_MS
        if self._silent_ms >= self.end_silence_ms or len(self._speech) >= self.max_utterance_bytes:
            audio = bytes(self._speech)
            self._speech = None
            self._silent_ms = 0
            return VadEvent("end", audio)
        return None
