"""Collects one utterance and decides where it ends."""
from __future__ import annotations

from collections.abc import Callable

from ..config import Config
from ..pcm import MIC_RATE

BYTES_PER_MS = MIC_RATE * 2 // 1000  # mono s16
STEP = 10 * BYTES_PER_MS

SPEECH_ON = 0.5
SPEECH_OFF = 0.35
MIN_SPEECH_MS = 100
MIN_UTTERANCE_MS = 200
PRE_ROLL_MS = 500  # the detector reacts about 0.35 s after speech starts


class Recorder:
    """feed() returns True when recording is over; result() is the audio or None without speech."""

    def __init__(self, config: Config, no_speech_seconds: float,
                 probability: Callable[[bytes], float] | None = None) -> None:
        if probability is None:
            from pymicro_vad import MicroVad
            probability = MicroVad().process_10ms
        self._probability = probability
        self._no_speech_ms = no_speech_seconds * 1000
        self._silence_limit_ms = config.end_silence_seconds * 1000
        self._max_ms = config.max_record_seconds * 1000
        self._audio = bytearray()
        self._position = 0
        self._speech_ms = 0
        self._silence_ms = 0
        self._speech_start_ms: float | None = None

    def feed(self, frame: bytes) -> bool:
        self._audio += frame
        while self._position + STEP <= len(self._audio):
            level = self._probability(bytes(self._audio[self._position:self._position + STEP]))
            self._position += STEP
            if self._step(level):
                return True
        return False

    def _step(self, level: float) -> bool:
        now_ms = self._position / BYTES_PER_MS
        if self._speech_start_ms is None:
            self._speech_ms = self._speech_ms + 10 if level >= SPEECH_ON else 0
            if self._speech_ms >= MIN_SPEECH_MS:
                self._speech_start_ms = now_ms - self._speech_ms
            return self._speech_start_ms is None and now_ms >= self._no_speech_ms
        self._silence_ms = self._silence_ms + 10 if level < SPEECH_OFF else 0
        return self._silence_ms >= self._silence_limit_ms or now_ms - self._speech_start_ms >= self._max_ms

    def result(self) -> bytes | None:
        if self._speech_start_ms is None:
            return None
        end_ms = self._position / BYTES_PER_MS - self._silence_ms
        if end_ms - self._speech_start_ms < MIN_UTTERANCE_MS:
            return None
        start = max(0, int(self._speech_start_ms) - PRE_ROLL_MS) * BYTES_PER_MS
        return bytes(self._audio[start:])
