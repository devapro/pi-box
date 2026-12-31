"""Speech to text: /v1/audio/transcriptions of OpenAI or OpenRouter with a local fallback, or only a local model."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
import wave
from typing import Protocol

import aiohttp

from ..config import LOCAL_STT, ROOT, Config, ConfigError
from ..errors import CONNECTION_ERRORS, NetworkError, VoiceError, openai_error
from ..pcm import MIC_RATE
from . import local_stt

log = logging.getLogger(__name__)


class Transcriber(Protocol):
    async def prepare(self) -> None:
        """Load what can be loaded before the first question. Never raises VoiceError."""
    async def transcribe(self, pcm: bytes) -> str: ...
    async def close(self) -> None: ...


def to_wav(pcm: bytes, rate: int = MIC_RATE) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(pcm)
    return buffer.getvalue()


class CloudTranscriber:
    def __init__(self, config: Config, http: aiohttp.ClientSession) -> None:
        self._config, self._http = config, http

    async def prepare(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def transcribe(self, pcm: bytes) -> str:
        base_url, key, model = self._config.speech_to_text()
        form = aiohttp.FormData()
        form.add_field("file", to_wav(pcm), filename="speech.wav", content_type="audio/wav")
        form.add_field("model", model)
        expected = self._config.stt_languages
        others = f"возможные языки: {', '.join(expected)}" if expected else "но может быть на любом"
        form.add_field("prompt", f"Вопрос голосовому помощнику по имени {self._config.agent_name}. Чаще всего на языке "
                                 f"с кодом {self._config.agent_language}, {others}.")
        # Without these fields the language is detected from the audio alone.
        if model.startswith("gpt-transcribe"):
            for code in expected:
                form.add_field("languages[]", code)
        elif len(expected) == 1:  # older models and OpenRouter take only one
            form.add_field("language", expected[0])
        try:
            async with self._http.post(
                    f"{base_url}/audio/transcriptions", data=form,
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=aiohttp.ClientTimeout(total=30, sock_connect=8)) as response:
                if response.status != 200:
                    raise openai_error(response.status, (await response.text())[:300])
                return (await response.json())["text"].strip()
        except CONNECTION_ERRORS as exc:
            raise NetworkError(f"transcription: {exc!r}") from exc
        except (aiohttp.ClientError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise VoiceError(f"transcription: unexpected answer: {exc!r}") from exc


class LocalTranscriber:
    """TinyASR or GigaAM in a child process (local_stt.py).

    With `keep` the model stays loaded between questions; otherwise its memory is returned after each one.
    """

    TIMEOUT = 60

    def __init__(self, config: Config, engine: str, keep: bool) -> None:
        self._arguments = (engine, str(config.local_stt_folder(engine)), ",".join(config.local_languages(engine)))
        self._engine, self._keep = engine, keep
        self._process: asyncio.subprocess.Process | None = None
        self._turn = asyncio.Lock()

    async def prepare(self) -> None:
        if self._keep:
            try:
                await self.transcribe(b"")
            except VoiceError as exc:
                log.error("local recognition: %s", exc)

    async def transcribe(self, pcm: bytes) -> str:
        async with self._turn:
            done = False
            try:
                async with asyncio.timeout(self.TIMEOUT):
                    answer = await self._ask(pcm)
                done = "text" in answer
            except (OSError, TimeoutError, ValueError) as exc:
                raise VoiceError(f"{self._engine}: {exc!r}") from exc
            finally:
                if not (done and self._keep):  # after a cancelled question the next answer would be a stale one
                    await self._stop()
        if not done:
            raise VoiceError(f"{self._engine}: {answer.get('error')}")
        return answer["text"]

    async def _ask(self, pcm: bytes) -> dict:
        if self._process is None or self._process.returncode is not None:
            self._process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", local_stt.__name__, *self._arguments, cwd=ROOT,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        self._process.stdin.write(len(pcm).to_bytes(4, "little") + pcm)
        await self._process.stdin.drain()
        line = await self._process.stdout.readline()
        return json.loads(line) if line else {"error": f"the process ended with code {await self._process.wait()}"}

    async def _stop(self) -> None:
        process, self._process = self._process, None
        if process and process.returncode is None:
            process.kill()
            await process.wait()

    async def close(self) -> None:
        await self._stop()


class FallbackTranscriber:
    """Every question goes to the cloud first; the local model takes the ones that failed."""

    def __init__(self, primary: Transcriber, backup: Transcriber) -> None:
        self._primary, self._backup = primary, backup

    async def prepare(self) -> None:
        await self._primary.prepare()

    async def transcribe(self, pcm: bytes) -> str:
        try:
            return await self._primary.transcribe(pcm)
        except VoiceError as exc:
            log.warning("recognition failed, using the local model: %s", exc)
            try:
                return await self._backup.transcribe(pcm)
            except VoiceError as local:
                log.error("local recognition: %s", local)
            raise  # the user can do something about the first failure

    async def close(self) -> None:
        await self._primary.close()
        await self._backup.close()


def create(config: Config, http: aiohttp.ClientSession) -> Transcriber:
    engine = config.stt_provider
    if engine in LOCAL_STT:
        if not local_stt.installed(engine, config.local_stt_folder(engine)):
            raise VoiceError(f"распознавание {engine} не установлено. Запустите ./install.sh")
        return LocalTranscriber(config, engine, keep=True)
    if engine not in ("openai", "openrouter"):
        raise ConfigError(f"Неизвестный STT_PROVIDER={engine}")
    primary = CloudTranscriber(config, http)
    if fallback_ready(config):
        return FallbackTranscriber(primary, LocalTranscriber(config, config.stt_fallback, keep=False))
    return primary


def cloud_model(config: Config) -> tuple[str, str] | None:
    """Provider and model, unless speech is recognized on the board."""
    return None if config.stt_provider in LOCAL_STT else (config.stt_provider, config.speech_to_text()[2])


def local_engine(config: Config) -> str | None:
    """The engine used on the board: the main one or an installed backup of the cloud."""
    if config.stt_provider in LOCAL_STT:
        return config.stt_provider
    return config.stt_fallback if fallback_ready(config) else None


def fallback_ready(config: Config) -> bool:
    engine = config.stt_fallback
    return (config.stt_provider not in LOCAL_STT and engine in LOCAL_STT and bool(config.local_languages(engine))
            and local_stt.installed(engine, config.local_stt_folder(engine)))
