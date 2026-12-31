"""Failures the user hears about. `phrase` is the name of a recorded file in assets/."""
from __future__ import annotations

import re

import aiohttp


class VoiceError(Exception):
    phrase = "error"


class NetworkError(VoiceError):
    phrase = "no_network"


class KeyRejected(VoiceError):
    phrase = "bad_key"


class QuotaExceeded(VoiceError):
    phrase = "quota"


class AgentUnavailable(VoiceError):
    phrase = "agent_down"


class SpeakerError(VoiceError):
    """The built-in amplifier does not play. The phrase will hardly be heard either, but the log has the reason."""


class ToolError(Exception):
    """A tool could not do its work. The agent gets the message as is and explains it to the user."""


CONNECTION_ERRORS = (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError, OSError)


def openai_error(status: int | None, detail: str) -> VoiceError:
    """Map an OpenAI or OpenRouter HTTP status or error code to an audible failure."""
    text = detail.lower()
    if status is None and (match := re.match(r"http (\d{3})\b", text)):  # how Hermes reports the provider's answer
        status = int(match[1])
    if status == 401 or "invalid_api_key" in text or "incorrect api key" in text:
        return KeyRejected(detail)
    if status in (402, 429) or "insufficient_quota" in text or "insufficient credits" in text or "rate_limit" in text:
        return QuotaExceeded(detail)
    return VoiceError(f"cloud {status or ''}: {detail}")


def yandex_error(status: int | None, detail: str) -> VoiceError:
    """403 is a key without the ai.speechkit-tts.user role: the user has to fix the key as well."""
    return KeyRejected(detail) if status == 403 else openai_error(status, detail)
