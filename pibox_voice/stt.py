"""Speech to text with OpenAI /v1/audio/transcriptions."""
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


class OpenAITranscriber:
    def __init__(self, config: Config, http: aiohttp.ClientSession) -> None:
        self._config, self._http = config, http

    async def transcribe(self, pcm: bytes) -> str:
        form = aiohttp.FormData()
        form.add_field("file", to_wav(pcm), filename="speech.wav", content_type="audio/wav")
        form.add_field("model", self._config.stt_model)
        form.add_field("prompt", f"Вопрос голосовому помощнику по имени {self._config.agent_name}.")
        # gpt-transcribe takes a list; older models take the singular field.
        field = "languages[]" if self._config.stt_model.startswith("gpt-transcribe") else "language"
        form.add_field(field, "ru")
        try:
            async with self._http.post(
                    f"{self._config.openai_base_url}/audio/transcriptions", data=form,
                    headers={"Authorization": f"Bearer {self._config.openai_api_key}"},
                    timeout=aiohttp.ClientTimeout(total=30, sock_connect=8)) as response:
                if response.status != 200:
                    raise openai_error(response.status, (await response.text())[:300])
                return (await response.json())["text"].strip()
        except CONNECTION_ERRORS as exc:
            raise NetworkError(f"transcription: {exc!r}") from exc
