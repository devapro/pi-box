"""Real daemon code from microphone to speaker. Fake: arecord, aplay, OpenAI and Hermes.

Real: wake word model, VAD, resampling, HTTP, WebSocket, sentence splitting, processes.
"""
import asyncio
import contextlib
import os
import time
import wave
from pathlib import Path

import aiohttp
import numpy as np
import pytest
from aiohttp import web

import fake_hermes
import fake_openai
from pibox_voice import stt, tts, wake
from pibox_voice.assistant import Assistant, State
from pibox_voice.audio import Microphone, Speaker
from pibox_voice.config import Config
from pibox_voice.errors import AgentUnavailable, VoiceError
from pibox_voice.hermes import HermesClient
from pibox_voice.leds import Leds
from pibox_voice.player import Player

HERE = Path(__file__).parent


def to_hardware(name: str) -> bytes:
    """A mono wav file as 48 kHz stereo S32 on the left channel, followed by silence."""
    with wave.open(str(HERE / "data" / name)) as source:
        rate = source.getframerate()
        mono = np.frombuffer(source.readframes(source.getnframes()), "<i2").astype(np.float64)
    mono = np.concatenate([np.zeros(rate // 2), mono])
    positions = np.arange(int(len(mono) * 48000 / rate)) * rate / 48000
    left = (np.interp(positions, np.arange(len(mono)), mono) * 65536 / 8).astype("<i4")  # +18 dB is applied later
    return np.stack([left, np.zeros_like(left)], axis=1).tobytes()


class Bench:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.openai, self.hermes = fake_openai.FakeOpenAI(), fake_hermes.FakeHermes()

    @contextlib.asynccontextmanager
    async def running(self, **settings):
        runners, urls = [], []
        for app in (self.openai.app(), self.hermes.app()):
            runner = web.AppRunner(app, shutdown_timeout=0.1)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            runners.append(runner)
            urls.append(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}")
        config = Config(**{"openai_api_key": fake_openai.KEY, "openai_base_url": urls[0] + "/v1",
                           "openrouter_base_url": urls[0] + "/openrouter", "yandex_tts_url": urls[0] + "/yandex",
                           "hermes_url": urls[1], "hermes_key": fake_hermes.KEY, "volume": 100,
                           "piper_model": "missing.onnx", "models_dir": "missing", "followup_seconds": 0, **settings})
        async with aiohttp.ClientSession() as http:
            speaker = Speaker("fake", config.volume)
            self.player = Player(speaker, 100)
            self.box = Assistant(config, wake.create(config), stt.create(config, http),
                                 HermesClient(config, http), tts.create(config, http), speaker, self.player,
                                 Leds(-1, -1))
            microphone = asyncio.create_task(
                Microphone("fake", config.mic_channel, config.mic_gain_db).run(self.box.on_frame))
            try:
                await asyncio.sleep(0.3)
                yield self.box
                assert not microphone.done()
            finally:
                await self.box.close()
                microphone.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await microphone
        for runner in runners:
            await runner.cleanup()

    def speak(self, *names: str) -> None:
        temp = self.folder / "mic.tmp"
        temp.write_bytes(b"".join(map(to_hardware, names)))
        temp.rename(self.folder / "mic.raw")

    async def state(self, state: State, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while self.box.state is not state:
            assert time.monotonic() < deadline, f"stuck in {self.box.state}, wanted {state}"
            await asyncio.sleep(0.002)

    def loud_seconds(self) -> list[float]:
        """For each aplay run: how many seconds were not silent."""
        result = []
        for path in sorted(self.folder.glob("played-*.raw")):
            data = path.read_bytes()
            samples = np.frombuffer(data[:len(data) // 8 * 8], "<i4")[::2]
            result.append(float((abs(samples) > 2**20).sum() / 48000))
        return result


@pytest.fixture
def bench(tmp_path, monkeypatch):
    monkeypatch.setenv("PIBOX_FAKE_AUDIO", str(tmp_path))
    monkeypatch.setenv("PATH", f"{HERE / 'bin'}:{os.environ['PATH']}")
    return Bench(tmp_path)


def test_wake_word_to_spoken_answer(bench):
    async def scenario():
        async with bench.running(followup_seconds=1) as box:
            bench.speak("hey_jarvis.wav")
            await bench.state(State.LISTENING)
            await asyncio.sleep(0.5)
            bench.speak("question.wav")
            for state in (State.THINKING, State.SPEAKING, State.LISTENING, State.IDLE):
                await bench.state(state)
            assert box.state is State.IDLE
    asyncio.run(scenario())
    form = bench.openai.forms[0]
    assert form["model"] == "gpt-transcribe" and not {"language", "languages[]"} & set(form)
    assert 1.0 < len(form["file"]) / 32000 < 5
    assert bench.hermes.runs[0]["input"] == "Привет, как дела?" and "Джарвис" in bench.hermes.runs[0]["instructions"]
    assert "Основной язык – ru" in bench.hermes.runs[0]["instructions"] and "кодом ru" in form["prompt"]
    assert bench.openai.spoken == ["Здравствуйте!", "Это поддельный ответ.", "Он состоит из трёх предложений."]
    assert bench.openai.sessions[0]["audio"]["output"]["voice"] == "marin"
    assert max(bench.loud_seconds()) == pytest.approx(1.8, abs=0.15)  # three sentences of 0.6 s


@pytest.mark.parametrize("provider, expected, fields", [
    ("openai", ("ru", "en"), {"languages[]": ["ru", "en"]}),
    ("openrouter", ("ru", "en"), {}),
    ("openrouter", ("ru",), {"language": "ru"})])
def test_expected_languages_are_sent(bench, provider, expected, fields):
    async def scenario():
        async with bench.running(stt_provider=provider, openrouter_api_key=fake_openai.ROUTER_KEY,
                                 stt_languages=expected) as box:
            await box._stt.transcribe(bytes(3200))
    asyncio.run(scenario())
    form = bench.openai.forms[0]
    assert {key: form[key] for key in ("language", "languages[]") if key in form} == fields
    assert f"возможные языки: {', '.join(expected)}." in form["prompt"]


OPENROUTER = {"openai_api_key": "", "openrouter_api_key": fake_openai.ROUTER_KEY, "llm_provider": "openrouter",
              "stt_provider": "openrouter", "tts_engine": "openrouter"}


@pytest.mark.parametrize("rate", [None, 44100])
def test_speech_through_openrouter_only(bench, rate):
    bench.openai.speech_rate = rate

    async def scenario():
        async with bench.running(**OPENROUTER):
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    form = bench.openai.forms[0]
    assert form["model"] == "openai/gpt-transcribe" and not {"language", "languages[]"} & set(form)
    assert [request["input"] for request in bench.openai.speech] == [
        "Здравствуйте!", "Это поддельный ответ.", "Он состоит из трёх предложений."]
    assert bench.openai.speech[0]["voice"] == "Kore" and bench.openai.speech[0]["response_format"] == "pcm"
    assert max(bench.loud_seconds()) == pytest.approx(1.8, abs=0.15)
    assert not bench.openai.spoken


@pytest.mark.parametrize("status, phrase", [(401, "bad_key"), (402, "quota"), (429, "quota"), (500, "error")])
def test_openrouter_speech_errors(bench, status, phrase):
    bench.openai.speech_status = status

    async def scenario():
        async with bench.running(**OPENROUTER) as box:
            with pytest.raises(VoiceError) as caught:
                async for _ in box._tts.synthesize("Привет"):
                    pass
            assert caught.value.phrase == phrase
    asyncio.run(scenario())


YANDEX = {"tts_engine": "yandex", "yandex_api_key": fake_openai.YANDEX_KEY}


def test_speech_through_yandex(bench):
    async def scenario():
        async with bench.running(**YANDEX, yandex_tts_role="friendly"):
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert [request["text"] for request in bench.openai.speech] == [
        "Здравствуйте!", "Это поддельный ответ.", "Он состоит из трёх предложений."]
    assert bench.openai.speech[0]["hints"] == [{"voice": "marina"}, {"speed": "1.0"}, {"role": "friendly"}]
    assert max(bench.loud_seconds()) == pytest.approx(1.8, abs=0.15)
    assert not bench.openai.spoken


def test_yandex_audio_is_intact(bench):
    bench.openai.audio_seconds = 5  # lines longer than aiohttp accepts by default

    async def scenario():
        async with bench.running(**YANDEX) as box:
            return b"".join([chunk async for chunk in box._tts.synthesize("+5 и 2+2")])
    samples = np.frombuffer(asyncio.run(scenario()), "<i2").astype(int)
    assert len(samples) == 5 * tts.RATE
    assert abs(np.diff(samples)).max() < 1000  # no clicks: 440 Hz at this level changes by 920 a sample
    assert bench.openai.speech[0]["text"] == "плюс 5 и 2 плюс 2"


@pytest.mark.parametrize("status, phrase", [(401, "bad_key"), (403, "bad_key"), (429, "quota"), (400, "error")])
@pytest.mark.parametrize("midway", [False, True])
def test_yandex_speech_errors(bench, status, phrase, midway):
    if midway:
        bench.openai.yandex_stream_error = {"httpCode": status, "message": "failed"}
    else:
        bench.openai.speech_status = status

    async def scenario():
        async with bench.running(**YANDEX) as box:
            with pytest.raises(VoiceError) as caught:
                async for _ in box._tts.synthesize("Привет"):
                    pass
            assert caught.value.phrase == phrase
    asyncio.run(scenario())


def test_ordinary_speech_does_not_wake(bench):
    async def scenario():
        async with bench.running() as box:
            bench.speak("question.wav")
            await asyncio.sleep(4)
            assert box.state is State.IDLE
    asyncio.run(scenario())
    assert not bench.openai.forms


def test_silence_after_the_button_returns_to_idle(bench):
    async def scenario():
        async with bench.running(no_speech_seconds=1.0) as box:
            box.on_button()
            await bench.state(State.LISTENING)
            await bench.state(State.IDLE, 3)
    asyncio.run(scenario())
    assert not bench.openai.forms


async def ask(bench, state):
    bench.box.on_button()
    await asyncio.sleep(0.5)
    bench.speak("question.wav")
    await bench.state(state)


async def press_and_measure(bench) -> float:
    """Seconds until the speaker process is gone and the state is IDLE."""
    started = time.monotonic()
    bench.box.on_button()
    assert bench.box.state is State.IDLE
    while bench.box._speaker._process:
        await asyncio.sleep(0.001)
        assert time.monotonic() - started < 1
    return time.monotonic() - started


def test_button_while_thinking_stops_the_run(bench):
    async def scenario():
        bench.hermes.delay = 5
        async with bench.running():
            await ask(bench, State.THINKING)
            while not bench.hermes.runs:
                await asyncio.sleep(0.005)
            assert await press_and_measure(bench) < 0.2
            await asyncio.sleep(0.2)
            assert bench.hermes.stopped == ["run_1"]
    asyncio.run(scenario())
    assert not bench.openai.spoken


def test_button_while_the_run_is_being_created(bench):
    async def scenario():
        bench.hermes.start_delay = 0.4
        async with bench.running():
            await ask(bench, State.THINKING)
            while not bench.hermes.runs:
                await asyncio.sleep(0.005)
            assert await press_and_measure(bench) < 0.2
            await asyncio.sleep(0.7)
            assert bench.hermes.stopped == ["run_1"]
    asyncio.run(scenario())


def test_button_while_speaking_silences_and_allows_a_new_question(bench):
    async def scenario():
        bench.openai.audio_seconds = 5
        bench.hermes.answer = ["Очень длинное предложение номер один. "] * 100
        bench.hermes.delay = 0.1
        async with bench.running():
            await ask(bench, State.SPEAKING)
            await asyncio.sleep(0.5)
            assert await press_and_measure(bench) < 0.2
            await asyncio.sleep(0.2)
            assert bench.hermes.stopped == ["run_1"]
            bench.openai.audio_seconds, bench.hermes.answer = 0.3, ["Новый короткий ответ."]
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.openai.spoken[-1] == "Новый короткий ответ."
    assert bench.loud_seconds()[-1] == pytest.approx(0.3, abs=0.1)


def test_approval_requests_are_denied(bench):
    async def scenario():
        bench.hermes.approval = True
        async with bench.running():
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.hermes.approvals == [{"request_id": "p1", "execution_generation": 1, "choice": "deny"}]


@pytest.mark.parametrize("fault", ["key", "quota", "hermes", "speech"])
def test_failures_are_spoken(bench, fault):
    settings = {}
    if fault == "key":
        settings["openai_api_key"] = "wrong"
    elif fault == "quota":
        bench.openai.transcription_status = 429
    elif fault == "hermes":
        settings["hermes_url"] = "http://127.0.0.1:9"
    elif fault == "speech":
        bench.openai.fail_speech = True

    async def scenario():
        async with bench.running(**settings):
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.loud_seconds()[-1] > 0.5


BAD_ANSWERS = [{"text": "<html>Log in</html>", "content_type": "text/html"},
               {"text": "not json", "content_type": "application/json"},
               {"text": "{}", "content_type": "application/json"}]


@pytest.mark.parametrize("answer", BAD_ANSWERS)
def test_unexpected_answers_become_voice_errors(bench, answer):
    bench.openai.transcription_answer = bench.hermes.start_answer = answer

    async def scenario():
        async with bench.running() as box:
            with pytest.raises(VoiceError):
                await box._stt.transcribe(bytes(3200))
            with pytest.raises(AgentUnavailable):
                await anext(box._agent.ask("Вопрос", "session"))
            await box._agent.stop()  # there is nothing to stop, and it is not a crash
    asyncio.run(scenario())


def test_malformed_speech_becomes_a_voice_error(bench):
    bench.openai.malformed_speech = True

    async def scenario():
        async with bench.running() as box:
            with pytest.raises(VoiceError, match="unexpected answer"):
                async for _ in box._tts.synthesize("Привет"):
                    pass
    asyncio.run(scenario())


def test_hung_run_is_stopped_and_reported(bench):
    bench.hermes.hung = True

    async def scenario():
        async with bench.running(agent_silence_seconds=0.5):
            await ask(bench, State.THINKING)
            await bench.state(State.SPEAKING, 5)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.hermes.stopped == ["run_1"] and not bench.openai.spoken
    assert bench.loud_seconds()[-1] > 0.5


def test_slow_run_that_makes_progress_is_not_stopped(bench):
    bench.hermes.answer, bench.hermes.delay = ["раз ", "два ", "три ", "четыре ", "пять."], 0.4

    async def scenario():
        async with bench.running(agent_silence_seconds=1.2) as box:
            return "".join([delta async for delta in box._agent.ask("Вопрос", "session")])
    assert asyncio.run(scenario()) == "раз два три четыре пять."  # takes 2 s


def test_piper_replaces_a_failed_cloud_voice(bench, monkeypatch):
    async def local(self, text):
        bench.local = getattr(bench, "local", []) + [text]
        yield bytes(2) * 12000
    monkeypatch.setattr(tts.PiperSynthesizer, "synthesize", local)
    model = bench.folder / "voice.onnx"
    model.touch()
    bench.openai.realtime_status = 503

    async def scenario():
        async with bench.running(piper_model=str(model)):
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.local == ["Здравствуйте!", "Это поддельный ответ.", "Он состоит из трёх предложений."]


def test_local_recognition_replaces_a_failed_cloud(bench, monkeypatch):
    async def local(self, pcm):
        assert len(pcm) > 32000
        return "Вопрос с платы"
    monkeypatch.setattr(stt.LocalTranscriber, "transcribe", local)
    monkeypatch.setattr(stt.local_stt, "installed", lambda engine, folder: True)
    bench.openai.transcription_status = 429

    async def scenario():
        async with bench.running():
            await ask(bench, State.SPEAKING)
            await bench.state(State.IDLE)
    asyncio.run(scenario())
    assert bench.hermes.runs[0]["input"] == "Вопрос с платы"
