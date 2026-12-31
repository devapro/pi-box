"""Local speech recognition: the child process that holds the model. It is started by stt.LocalTranscriber.

python -m pibox_voice.speech.local_stt ENGINE MODEL_FOLDER LANGUAGES
stdin: phrases, each is 4 bytes of length (little-endian) and MIC_RATE Hz mono s16 PCM.
stdout: a JSON line per phrase, {"text": ...} or {"error": ...}. Ends together with stdin.

A separate process, because a crash or lack of memory in native code must not take the assistant down.
"""
from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import json
import os
import platform
import sys
from pathlib import Path

import numpy as np

from ..config import ROOT
from ..pcm import MIC_RATE

THREADS = min(4, os.cpu_count() or 1)
TINYASR_LIBRARY = ROOT / "deploy" / "tinyasr" / f"libtinyasr-{platform.machine()}.so"
FILES = {
    "tinyasr": ("en-ru-uk.tzf", "silero_vad.onnx", "tinylid.bin"),
    "gigaam": ("encoder.int8.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt"),
}


def installed(engine: str, folder: Path) -> bool:
    runtime = TINYASR_LIBRARY.is_file() if engine == "tinyasr" else importlib.util.find_spec("sherpa_onnx") is not None
    return runtime and all((folder / name).is_file() for name in FILES[engine])


class TinyAsr:
    """The C API of TinyASR (include/tinyasr.h and include/tinylid.h of the pinned commit, see build-tinyasr.sh)."""

    VERSION = 10
    SURE = 0.8  # below this a short phrase is taken for the main language

    def __init__(self, folder: Path, languages: list[str]) -> None:
        self._languages = languages  # the main one is first
        self._library = library = ctypes.CDLL(str(TINYASR_LIBRARY))
        pointer, text, size, number = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32
        for name, result, arguments in (
                ("tinyasr_version", number, []),
                ("tinyasr_load_file", pointer, [text, text, text, size]),
                ("tinyasr_set_threads", None, [pointer, number]),
                ("tinyasr_file_new", pointer, [pointer, text, number, text, size]),
                ("tinyasr_file_push", None, [pointer, pointer, size]),
                ("tinyasr_file_finish", None, [pointer]),
                ("tinyasr_file_next", text, [pointer]),
                ("tinyasr_file_free", None, [pointer]),
                ("tinylid_load", pointer, [text, size]),
                ("tinylid_set_vad", ctypes.c_int32, [pointer, text, size]),
                ("tinylid_set_threads", None, [pointer, number]),
                ("tinylid_detect", ctypes.c_int32,
                 [pointer, pointer, size, text, text, size, ctypes.POINTER(ctypes.c_float)])):
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments
        if (version := library.tinyasr_version()) != self.VERSION:
            raise RuntimeError(f"tinyasr: version {version}, expected {self.VERSION}")
        model, vad, detector = (folder / name for name in FILES["tinyasr"])
        self._error = ctypes.create_string_buffer(512)
        self._model = library.tinyasr_load_file(os.fsencode(model), os.fsencode(vad), self._error, 512)
        if not self._model:
            raise self._failure()
        library.tinyasr_set_threads(self._model, THREADS)
        self._detector = None
        if len(languages) > 1:
            data, vad_data = detector.read_bytes(), vad.read_bytes()
            self._detector = library.tinylid_load(data, len(data))
            if not self._detector or library.tinylid_set_vad(self._detector, vad_data, len(vad_data)):
                raise RuntimeError("tinylid: bad model file")
            library.tinylid_set_threads(self._detector, THREADS)

    def _failure(self) -> RuntimeError:
        return RuntimeError(f"tinyasr: {self._error.value.decode(errors='replace')}")

    def _language(self, samples: np.ndarray) -> str:
        """TinyASR has to be told the language."""
        main = self._languages[0]
        if not self._detector:
            return main
        code, probability = ctypes.create_string_buffer(32), ctypes.c_float()
        found = self._library.tinylid_detect(self._detector, samples.ctypes.data, len(samples),
                                             ",".join(self._languages).encode(), code, 32, ctypes.byref(probability))
        return code.value.decode() if found == 1 and probability.value >= self.SURE else main

    def transcribe(self, samples: np.ndarray) -> str:
        library = self._library
        job = library.tinyasr_file_new(self._model, self._language(samples).encode(), 0, self._error, 512)
        if not job:
            raise self._failure()
        try:
            library.tinyasr_file_push(job, samples.ctypes.data, len(samples))
            library.tinyasr_file_finish(job)
            pieces = []
            while (piece := library.tinyasr_file_next(job)) is not None:
                pieces += [item["text"].strip() for item in json.loads(piece)]
            return " ".join(filter(None, pieces))
        finally:
            library.tinyasr_file_free(job)


class GigaAm:
    """GigaAM-v4 through sherpa-onnx. Tells Russian from English by itself."""

    def __init__(self, folder: Path, languages: list[str]) -> None:
        import sherpa_onnx
        encoder, decoder, joiner, tokens = (str(folder / name) for name in FILES["gigaam"])
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=encoder, decoder=decoder, joiner=joiner, tokens=tokens, num_threads=THREADS, feature_dim=64,
            model_type="nemo_transducer")

    def transcribe(self, samples: np.ndarray) -> str:
        stream = self._recognizer.create_stream()
        stream.accept_waveform(MIC_RATE, samples)
        self._recognizer.decode_stream(stream)
        return stream.result.text.strip()


def main() -> None:
    engine, folder, languages = sys.argv[1:]
    with contextlib.suppress(OSError):  # when memory runs out, this process has to go, not the assistant
        Path("/proc/self/oom_score_adj").write_text("500")
    answers = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)  # whatever native code prints must not get into the answers
    model = None
    while len(header := sys.stdin.buffer.read(4)) == 4:
        pcm = sys.stdin.buffer.read(int.from_bytes(header, "little"))
        try:
            if model is None:
                model = {"tinyasr": TinyAsr, "gigaam": GigaAm}[engine](Path(folder), languages.split(","))
            samples = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768
            answer = {"text": model.transcribe(samples) if len(samples) else ""}  # no samples: only load the model
        except Exception as exc:
            answer = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(answer), file=answers, flush=True)


if __name__ == "__main__":
    main()
