import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE.parent), str(HERE)]


@pytest.fixture
def bench(tmp_path, monkeypatch):
    from bench import Bench
    monkeypatch.setenv("PIBOX_FAKE_AUDIO", str(tmp_path))
    monkeypatch.setenv("PATH", f"{HERE / 'bin'}:{os.environ['PATH']}")
    return Bench(tmp_path)


@pytest.fixture
def whole(bench, monkeypatch):
    """Settings for the whole program: nothing of this computer is touched, not even its Bluetooth."""
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", f"unix:path={bench.folder / 'no-bus'}")
    return {"audio_device": "fake", "button_gpio": -1, "led_listen_gpio": -1, "led_think_gpio": -1, "tools_port": 0,
            "memory_file": str(bench.folder / "memory.json"), "music_dir": str(bench.folder / "music")}
