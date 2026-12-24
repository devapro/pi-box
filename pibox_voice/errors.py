"""Failures the user hears about. `phrase` is the name of a recorded file in assets/."""
from __future__ import annotations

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


CONNECTION_ERRORS = (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError, OSError)


def openai_error(status: int | None, detail: str) -> VoiceError:
    """Map an OpenAI HTTP status or error code to an audible failure."""
    text = detail.lower()
    if status == 401 or "invalid_api_key" in text or "incorrect api key" in text:
        return KeyRejected(detail)
    if status == 429 or "insufficient_quota" in text or "rate_limit" in text:
        return QuotaExceeded(detail)
    return VoiceError(f"OpenAI {status or ''}: {detail}")
