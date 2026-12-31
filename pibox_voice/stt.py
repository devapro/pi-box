"""Speech to text with /v1/audio/transcriptions of OpenAI or OpenRouter."""
from __future__ import annotations

import io
import wave

import aiohttp

from .audio import MIC_RATE
from .config import Config
from .errors import CONNECTION_ERRORS, NetworkError, openai_error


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
