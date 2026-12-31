"""./pibox doctor against the fake programs and servers."""
import asyncio
import shutil

import pytest

import fake_openai
from pibox_voice.doctor import doctor

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def examine(bench, settings, with_audio=False):
    async def scenario():
        async with bench.servers(**settings) as config:
            return await doctor(config, with_audio)
    return asyncio.run(scenario())


def test_healthy_device(bench, whole, capsys):
    bench.speak("question.wav")
    assert examine(bench, whole, with_audio=True) == 0
    output = capsys.readouterr().out
    for line in ("✓ микрофон отвечает", "✓ слово активации", "– запасной голос Piper не установлен",
                 "– запасное распознавание tinyasr не установлено", "✓ камера: imx708_wide", "– Bluetooth: ",
                 "✓ время: ", "часовой пояс", "часы ",
                 "✓ OpenAI: gpt-transcribe доступна", "✓ OpenAI: gpt-6-luna доступна",
                 "✓ OpenAI: gpt-realtime-2.1-mini доступна", "✓ Hermes отвечает"):
        assert line in output
    assert "✗" not in output and "OpenRouter" not in output and "Yandex" not in output


@pytest.mark.parametrize("settings, expected", [
    ({"openai_api_key": "wrong"}, ["✗ OpenAI, gpt-transcribe: ключ OPENAI_API_KEY не принят"]),
    ({"hermes_key": "wrong"}, ["✗ Hermes не отвечает"]),
    ({"stt_provider": "gigaam"}, ["✗ распознавание речи: gigaam"])])
def test_problems_are_reported(bench, whole, capsys, settings, expected):
    assert examine(bench, whole | settings) == 1
    output = capsys.readouterr().out
    assert all(line in output for line in expected)


def test_only_the_providers_in_use_are_checked(bench, whole, capsys):
    assert examine(bench, whole | {
        "openai_api_key": "", "openrouter_api_key": fake_openai.ROUTER_KEY, "yandex_api_key": fake_openai.YANDEX_KEY,
        "stt_provider": "openrouter", "llm_provider": "openrouter", "tts_engine": "yandex"}) == 0
    output = capsys.readouterr().out
    for line in ("✓ Yandex SpeechKit: голос marina работает", "✓ OpenRouter: ключ принят",
                 "✓ OpenRouter: openai/gpt-transcribe есть", "✓ OpenRouter: openai/gpt-6-luna есть"):
        assert line in output
    assert "OpenAI" not in output
