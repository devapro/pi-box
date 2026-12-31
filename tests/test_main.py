"""The service itself: what happens when a part of it dies or cannot be closed."""
import asyncio
import os
import signal

import pytest

from pibox_voice import __main__ as service
from pibox_voice.config import Config


@pytest.fixture
def parts(monkeypatch):
    """Every part is replaced; a test makes some of them fail by name."""
    class Parts:
        closed, broken, dying, faults = [], set(), None, []
    parts = Parts()

    def closing(name):
        async def close():
            parts.closed.append(name)
            if name in parts.broken:
                raise RuntimeError(f"{name} cannot be closed")
        return close

    def lasting(name):
        async def run(*args):
            if parts.dying == name:
                raise RuntimeError(f"{name} died")
            await asyncio.Event().wait()
        return run

    class Part:
        def __init__(self, *args, on_fault=None):
            self.close = closing(type(self).__name__.lower())
            if on_fault:
                on_fault(True)

        prepare = start = lambda self, *args: asyncio.sleep(0)

        def on_frame(self, frame): ...
        def on_button(self): ...
        def on_fault(self, active): parts.faults.append(active)
        def on_camera(self, active): ...
        run, watch, watch_agent = (staticmethod(lasting(name)) for name in ("microphone", "bluetooth", "hermes"))

    for name in ("Speaker", "Player", "Volume", "Bluetooth", "Assistant", "ToolServer", "Microphone", "Library"):
        monkeypatch.setattr(service, name, type(name, (Part,), {}))
    monkeypatch.setattr(service, "find_device", lambda name: "fake")
    monkeypatch.setattr(service.wake, "create", lambda config: type("Wake", (), {"phrase": "test"}))
    monkeypatch.setattr(service.stt, "create", lambda config, http: type("Transcriber", (Part,), {})())
    monkeypatch.setattr(service.button, "watch", lambda *args: None)

    class Lamps:
        def __init__(self, *args): ...

        def close(self):
            parts.closed.append("leds")
    monkeypatch.setattr(service.leds, "Leds", Lamps)
    return parts


def run(tmp_path):
    config = Config(openai_api_key="a", memory_file=str(tmp_path / "memory.json"))
    return asyncio.run(asyncio.wait_for(service.run(config), 5))


ALL = ["toolserver", "assistant", "transcriber", "bluetooth", "leds"]


@pytest.mark.parametrize("name", ["microphone", "bluetooth", "hermes"])
def test_service_exits_when_a_lasting_task_dies(parts, tmp_path, caplog, name):
    parts.dying = name
    assert run(tmp_path) == 1
    assert f"{name} died" in caplog.text and parts.closed == ALL
    assert parts.faults == [True]  # the assistant hears about faults of the microphone


def test_everything_is_closed_even_when_some_steps_fail(parts, tmp_path, caplog, monkeypatch):
    parts.broken = {"toolserver", "assistant", "bluetooth"}
    monkeypatch.setattr(service.button, "watch", lambda *args: asyncio.get_running_loop().call_later(
        0.05, os.kill, os.getpid(), signal.SIGTERM))
    assert run(tmp_path) == 0
    assert parts.closed == ALL and caplog.text.count("cannot be closed") >= 3
