import pytest

from pibox_voice.agent.hermes import HermesClient


@pytest.mark.parametrize("detail, phrase", [
    ("HTTP 401: User not found.", "bad_key"),  # OpenRouter through Hermes 1.1.0, seen in a real run
    ("HTTP 402: Insufficient credits. Add more using https://openrouter.ai/credits", "quota"),
    ("HTTP 429: Rate limit exceeded", "quota"),
    ("HTTP 500: Internal error", "error"),
    ("tool loop limit 401 reached", "error"),
])
def test_agent_failures_choose_the_phrase(detail, phrase):
    assert HermesClient._failure(detail).phrase == phrase
