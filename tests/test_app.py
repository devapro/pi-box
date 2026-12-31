"""The service itself: how it is put together, and what happens when a part of it dies or cannot be closed."""
import asyncio
import os
import signal
from types import SimpleNamespace

import aiohttp
import pytest

from pibox_voice import app
from pibox_voice.voice.assistant import State
from pibox_voice.config import Config
from pibox_voice.tools.music import MusicTools


class Parts:
    """Every part is replaced; a test makes some of them fail by name."""

    def __init__(self, dying="", broken=(), on_start=lambda: None):
        self.closed = []

        def part(name, **methods):
            def close():
                self.closed.append(name)
                if name in broken:
                    raise RuntimeError(f"{name} cannot be closed")

            async def close_later():
                close()
            return SimpleNamespace(close=close if name == "leds" else close_later, **methods)

        def lasting(name):
            async def run(*args):
                if dying == name:
                    raise RuntimeError(f"{name} died")
                await asyncio.Event().wait()
            return run

        async def prepare():
            pass

        async def start(port):
            on_start()

        self.service = app.Service(
            device="fake", phrase="test", transcriber=part("transcriber", prepare=prepare),
            assistant=part("assistant", on_frame=None, on_button=None, watch_agent=lasting("hermes")),
            microphone=SimpleNamespace(run=lasting("microphone")),
            bluetooth=part("bluetooth", watch=lasting("bluetooth")), tools=part("tools", start=start),
            lamps=part("leds"))

    def serve(self):
        return asyncio.run(asyncio.wait_for(app.serve(Config(button_gpio=-1), self.service), 5))


def terminate():
    os.kill(os.getpid(), signal.SIGTERM)


ALL = ["tools", "assistant", "transcriber", "bluetooth", "leds"]


@pytest.mark.parametrize("name", ["microphone", "bluetooth", "hermes"])
def test_service_exits_when_a_lasting_task_dies(caplog, name):
    parts = Parts(dying=name)
    assert parts.serve() == 1
    assert f"{name} died" in caplog.text and parts.closed == ALL


def test_everything_is_closed_even_when_some_steps_fail(caplog):
    parts = Parts(broken={"tools", "assistant", "bluetooth", "leds"},
                  on_start=lambda: asyncio.get_running_loop().call_later(0.05, terminate))
    assert parts.serve() == 0
    assert parts.closed == ALL and caplog.text.count("cannot be closed") >= 4


async def until(condition, timeout=15):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("key, offered", [("", False), ("sk-EUtest", True)])
def test_the_smart_home_is_offered_only_with_a_key(whole, key, offered):
    async def scenario():
        async with aiohttp.ClientSession() as http:
            service = app.build(Config(**whole, tuya_api_key=key), http)
            assert ("home_control" in service.tools._tools) is offered and "play" in service.tools._tools
            service.lamps.close()
    asyncio.run(scenario())


def test_whole_service_works_and_stops_on_sigterm(bench, whole, caplog, monkeypatch):
    built, build = [], app.build
    monkeypatch.setattr(app, "build", lambda *args: built.append(build(*args)) or built[-1])
    caplog.set_level("INFO")

    async def scenario():
        async with bench.servers(**whole) as config:
            running = asyncio.create_task(app.run(config))
            await until(lambda: "ready: device fake" in caplog.text)
            bench.box = built[0].assistant
            bench.speak("hey_jarvis.wav")
            await bench.state(State.LISTENING)
            await asyncio.sleep(0.5)
            bench.speak("question.wav")
            await bench.state(State.SPEAKING)
            await bench.state(State.IDLE)
            (bench.folder / "mic-gone").touch()  # the assistant hears about it and says so
            await until(lambda: "microphone stream stopped" in caplog.text)
            bench.box.on_button()
            await until(lambda: "the microphone does not work" in caplog.text)
            terminate()
            assert await asyncio.wait_for(running, 10) == 0
    asyncio.run(scenario())
    assert bench.openai.spoken[0] == "Здравствуйте!"
    assert MusicTools.prompt in bench.hermes.runs[0]["instructions"]  # the tools have started
    assert "failed" not in caplog.text and "ended unexpectedly" not in caplog.text
