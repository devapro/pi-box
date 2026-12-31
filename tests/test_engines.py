"""Every engine that the settings allow has to be known to its factory. Fake: the models."""
import asyncio
import sys
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pibox_voice.config import Config, ConfigError
from pibox_voice.speech import local_stt, stt, tts
from pibox_voice.voice import wake

ALLOWED = {item.name: item.metadata["check"].allowed for item in fields(Config)
           if hasattr(item.metadata.get("check"), "allowed")}


@pytest.mark.parametrize("engine", ALLOWED["wake_engine"])
def test_wake_engines(tmp_path, monkeypatch, engine):
    model = SimpleNamespace(vosk_model_find_word=lambda word: 1)
    monkeypatch.setitem(sys.modules, "vosk", MagicMock(Model=lambda path: model))
    detector = wake.create(Config(wake_engine=engine, wake_model=str(tmp_path) if engine == "vosk" else ""))
    assert detector.phrase


@pytest.mark.parametrize("engine", ALLOWED["tts_engine"])
def test_speech_engines(tmp_path, engine):
    (tmp_path / "voice.onnx").touch()
    config = Config(tts_engine=engine, piper_model=str(tmp_path / "voice.onnx"))
    assert tts.create(config, None)
    assert (tts.cloud_model(config) is None) == (engine == "piper")


@pytest.mark.parametrize("setting, engine", [(setting, engine) for setting in ("stt_provider", "stt_fallback")
                                             for engine in ALLOWED[setting]])
def test_recognition_engines(monkeypatch, caplog, setting, engine):
    monkeypatch.setattr(local_stt, "installed", lambda engine, folder: bool(local_stt.FILES[engine]))
    config = Config(**{"stt_fallback": "none", "models_dir": "missing", setting: engine})
    transcriber = stt.create(config, None)
    if local := stt.local_engine(config):
        async def load():
            process = stt.LocalTranscriber(config, local, keep=True)
            await process.prepare()
            await process.close()
        asyncio.run(load())
        assert "KeyError" not in caplog.text  # the child process knows the name; there are no model files to load
    assert isinstance(transcriber, stt.FallbackTranscriber) == (setting == "stt_fallback" and engine != "none")


@pytest.mark.parametrize("create, setting", [
    (wake.create, "wake_engine"), (lambda config: stt.create(config, None), "stt_provider"),
    (lambda config: tts.create(config, None), "tts_engine")])
def test_unknown_engine_is_an_error(create, setting):
    with pytest.raises(ConfigError, match=setting.upper() + "=new"):
        create(Config(**{setting: "new"}))
