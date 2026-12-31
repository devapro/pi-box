"""The real recognition process and its protocol. Fake: the sherpa_onnx package inside it."""
import asyncio
import os
from pathlib import Path

import pytest

from pibox_voice.speech import local_stt, stt
from pibox_voice.config import Config
from pibox_voice.errors import QuotaExceeded, VoiceError

PHRASE, CRASH, ERROR, HANG = bytes(3200), bytes(2), bytes(4), bytes(6)


@pytest.fixture
def models(tmp_path, monkeypatch):
    fake = str(Path(__file__).parent / "fake_sherpa")
    monkeypatch.syspath_prepend(fake)
    monkeypatch.setenv("PYTHONPATH", fake)
    for engine, names in local_stt.FILES.items():
        (tmp_path / engine).mkdir()
        for name in names:
            (tmp_path / engine / name).touch()
    return str(tmp_path)


def alive(text: str) -> bool:
    return os.path.exists(f"/proc/{text.split()[-1]}")


def test_main_engine_keeps_its_process_and_survives_failures(models):
    async def scenario():
        engine = stt.create(Config(stt_provider="gigaam", models_dir=models), None)
        await engine.prepare()
        first = await engine.transcribe(PHRASE)
        assert first.startswith("Привет из процесса") and await engine.transcribe(PHRASE) == first
        for recording, problem in ((CRASH, "code 3"), (ERROR, "bad audio")):
            with pytest.raises(VoiceError, match=problem):
                await engine.transcribe(recording)
        second = await engine.transcribe(PHRASE)
        assert second != first
        question = asyncio.create_task(engine.transcribe(HANG))
        await asyncio.sleep(0.2)
        question.cancel()  # the button
        with pytest.raises(asyncio.CancelledError):
            await question
        assert not alive(second)
        third = await engine.transcribe(PHRASE)
        assert third.startswith("Привет") and alive(third)
        await engine.close()
        assert not alive(third)
    asyncio.run(scenario())


def test_broken_model_does_not_stop_the_start(models, caplog):
    async def scenario():
        engine = stt.create(Config(stt_provider="tinyasr", models_dir=models), None)
        await engine.prepare()  # the model files are empty
        await engine.close()
    asyncio.run(scenario())
    assert "local recognition" in caplog.text


class Cloud:
    def __init__(self, error=None):
        self.error = error

    async def transcribe(self, pcm):
        if self.error:
            raise self.error
        return "облако"

    async def close(self):
        pass


def test_backup_takes_failed_questions_and_returns_its_memory(models):
    async def scenario():
        config = Config(stt_fallback="gigaam", models_dir=models)
        local = stt.LocalTranscriber(config, "gigaam", keep=False)
        assert await stt.FallbackTranscriber(Cloud(), local).transcribe(PHRASE) == "облако"
        broken = stt.FallbackTranscriber(Cloud(QuotaExceeded("429")), local)
        text = await broken.transcribe(PHRASE)
        assert text.startswith("Привет") and not alive(text)
        with pytest.raises(QuotaExceeded):  # not the failure of the local model
            await broken.transcribe(ERROR)
    asyncio.run(scenario())


@pytest.mark.parametrize("settings, kind", [
    ({}, stt.FallbackTranscriber), ({"stt_fallback": "gigaam"}, stt.FallbackTranscriber),
    ({"stt_fallback": "none"}, stt.CloudTranscriber), ({"models_dir": "missing"}, stt.CloudTranscriber),
    ({"agent_language": "de"}, stt.CloudTranscriber), ({"stt_provider": "tinyasr"}, stt.LocalTranscriber)])
def test_choice_of_engine(models, settings, kind):
    assert type(stt.create(Config(**{"models_dir": models, **settings}), None)) is kind


def test_missing_main_engine_is_an_error():
    with pytest.raises(VoiceError, match="install.sh"):
        stt.create(Config(stt_provider="gigaam", models_dir="missing"), None)


@pytest.mark.skipif(not local_stt.TINYASR_LIBRARY.is_file(), reason="no build for this processor")
def test_bundled_tinyasr_library_has_the_expected_api(tmp_path):
    for name in local_stt.FILES["tinyasr"]:
        (tmp_path / name).write_bytes(b"not a model")
    with pytest.raises(RuntimeError, match="tinyasr: (?!version)"):  # it loads and explains what is wrong
        local_stt.TinyAsr(tmp_path, ["ru", "en"])
