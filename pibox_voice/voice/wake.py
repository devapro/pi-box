"""Wake word engines. feed() takes 16 kHz mono s16 frames and returns True on detection."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Protocol

from ..config import Config, ConfigError
from ..pcm import MIC_RATE

log = logging.getLogger(__name__)


class WakeWord(Protocol):
    phrase: str  # what to say, for the log and the doctor

    def feed(self, frame: bytes) -> bool: ...
    def reset(self) -> None: ...


class MicroWake:
    """microWakeWord TFLite model: the built-in "hey jarvis" or a user's JSON manifest."""

    def __init__(self, manifest: Path | None = None, threshold: float | None = None) -> None:
        from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures, Model
        try:
            self._model = MicroWakeWord.from_config(manifest) if manifest else \
                MicroWakeWord.from_builtin(Model.HEY_JARVIS)
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            raise ConfigError(f"Не удалось загрузить модель активации {manifest}: {exc}") from exc
        if threshold is not None:
            self._model.probability_cutoff = threshold
        self._features = MicroWakeWordFeatures()
        self.phrase = self._model.wake_word

    def feed(self, frame: bytes) -> bool:
        # No early exit: the feature generator must consume the whole frame.
        return any([self._model.process_streaming(item) for item in self._features.process_streaming(frame)])

    def reset(self) -> None:
        self._model.reset()
        self._features.reset()


class VoskWake:
    """Any dictionary word, no training. Costs about 200 MB of RAM and noticeable CPU.

    The full vocabulary is used on purpose: with a one-word grammar Vosk maps
    unrelated speech to that word and wakes up on ordinary conversation.
    """

    CHUNK = 2 * MIC_RATE * 160 // 1000  # 160 ms

    def __init__(self, model_dir: Path, word: str) -> None:
        import vosk
        vosk.SetLogLevel(-1)
        if not model_dir.is_dir():
            raise ConfigError(f"Нет модели Vosk в {model_dir}. Запустите ./install.sh")
        self._model = vosk.Model(str(model_dir))
        self._words = word.lower().split()
        missing = [item for item in self._words if self._model.vosk_model_find_word(item) < 0]
        if missing or not self._words:
            raise ConfigError(f"Слова нет в словаре Vosk: {' '.join(missing) or 'WAKE_WORD пуст'}")
        self._recognizer = vosk.KaldiRecognizer(self._model, MIC_RATE)
        self.phrase = word
        self.reset()

    def feed(self, frame: bytes) -> bool:
        self._buffer += frame
        if len(self._buffer) < self.CHUNK:
            return False
        data, self._buffer = self._buffer, b""
        if self._recognizer.AcceptWaveform(data):
            text = json.loads(self._recognizer.Result())["text"]
        else:
            text = json.loads(self._recognizer.PartialResult())["partial"]
        heard = text.split()
        size = len(self._words)
        found = any(heard[i:i + size] == self._words for i in range(len(heard) - size + 1))
        self._hits = self._hits + 1 if found else 0
        return self._hits >= 2  # one partial result alone is often a guess

    def reset(self) -> None:
        self._recognizer.Reset()
        self._buffer = b""
        self._hits = 0


def create(config: Config) -> WakeWord:
    if config.wake_engine == "vosk":
        return VoskWake(config.path(config.wake_model or "models/vosk-model-small-ru-0.22"), config.wake_word)
    if config.wake_engine == "micro":
        manifest = config.path(config.wake_model) if config.wake_model else None
        return MicroWake(manifest, config.wake_threshold)
    raise ConfigError(f"Неизвестный WAKE_ENGINE={config.wake_engine}")
