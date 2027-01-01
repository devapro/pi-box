import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from pibox_voice.device import button
from pibox_voice.device.audio import HW_FRAME_BYTES, Microphone, MicConverter, Speaker, SpeakerConverter, find_device
from pibox_voice.errors import SpeakerError


def sine(frequency, rate, seconds=1.0, level=0.5):
    return np.sin(2 * np.pi * frequency * np.arange(int(rate * seconds)) / rate) * level


def level(signal, frequency, rate):
    """Amplitude of one frequency component."""
    index = np.arange(len(signal))
    return 2 * abs(np.mean(signal * np.exp(-2j * np.pi * frequency * index / rate)))


def microphone(left, right, **options):
    data = (np.stack([left, right], axis=1) * 2**31 * 0.999).astype("<i4").tobytes()
    converter = MicConverter(**options)
    parts = [converter.convert(data[i:i + HW_FRAME_BYTES]) for i in range(0, len(data), HW_FRAME_BYTES)]
    return np.frombuffer(b"".join(parts), "<i2") / 32768


def test_microphone_resampling_keeps_speech_and_picks_the_channel():
    tone, silence = sine(1000, 48000), np.zeros(48000)
    output = microphone(tone, silence, channel="left")
    assert len(output) == 16000
    assert level(output[1600:], 1000, 16000) == pytest.approx(0.5, rel=0.03)
    assert abs(microphone(tone, silence, channel="right")).max() < 0.001
    assert level(microphone(tone, silence, channel="mix")[1600:], 1000, 16000) == pytest.approx(0.25, rel=0.03)


def test_microphone_has_no_aliasing_or_offset():
    output = microphone(sine(10000, 48000) + 0.2, np.zeros(48000), channel="left")
    assert level(output[1600:], 6000, 16000) < 0.02  # 10 kHz would fold to 6 kHz
    assert abs(output[8000:].mean()) < 0.01


def test_gain_clips_instead_of_wrapping():
    output = microphone(sine(500, 48000), np.zeros(48000), channel="left", gain_db=20)
    assert output.max() > 0.99 and output.min() < -0.99
    assert abs(np.diff(output)).max() < 1.0


@pytest.mark.parametrize("rate", [16000, 22050, 24000])
def test_speaker_resampling_with_odd_chunks(rate):
    pcm = (sine(1000, rate) * 32767).astype("<i2").tobytes()
    converter = SpeakerConverter(rate, 100)
    output = b"".join(converter.convert(pcm[i:i + 777]) for i in range(0, len(pcm), 777))
    stereo = np.frombuffer(output, "<i4").reshape(-1, 2) / 2**31
    assert abs(len(stereo) - 48000) <= 3
    assert (stereo[:, 0] == stereo[:, 1]).all()
    assert level(stereo[4800:, 0], 1000, 48000) == pytest.approx(0.5, rel=0.05)
    assert level(stereo[4800:, 0], rate - 1000, 48000) < 0.01


def test_volume():
    pcm = (sine(1000, 24000) * 32767).astype("<i2").tobytes()
    quiet = np.frombuffer(SpeakerConverter(24000, 50).convert(pcm), "<i4") / 2**31
    assert abs(quiet).max() == pytest.approx(0.125, rel=0.05)
    assert not np.frombuffer(SpeakerConverter(24000, 0).convert(pcm), "<i4").any()


def test_device_override():
    assert find_device("plughw:1") == "plughw:1"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("PIBOX_FAKE_AUDIO", str(tmp_path))
    monkeypatch.setenv("PATH", f"{Path(__file__).parent / 'bin'}:{os.environ['PATH']}")
    return tmp_path


async def until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timeout"
        await asyncio.sleep(0.01)


def listen(scenario):
    """Run scenario(frames, faults) next to a microphone that fills both lists."""
    async def run():
        frames, faults = [], []
        task = asyncio.create_task(Microphone("fake", "left", 0, faults.append).run(frames.append))
        try:
            await scenario(frames, faults)
        finally:
            task.cancel()
            await asyncio.wait([task], timeout=5)
        assert task.cancelled()
        return faults
    return asyncio.run(asyncio.wait_for(run(), 25))


def test_microphone_survives_many_xrun_messages(folder):
    (folder / "noisy").touch()

    async def scenario(frames, faults):
        await until(lambda: len(frames) > 10)
    assert listen(scenario) == []


def test_microphone_restarts_when_frames_stop(folder):
    async def scenario(frames, faults):
        await until(lambda: frames)
        (folder / "mic-stalled").touch()
        await until(lambda: faults == [True])
        (folder / "mic-stalled").unlink()
        await until(lambda: faults == [True, False])
        (folder / "mic-gone").touch()
        await until(lambda: len(faults) == 3)
        await asyncio.sleep(2.5)  # the next attempt fails too, but it is the same fault
        assert faults == [True, False, True]
        (folder / "mic-gone").unlink()
        await until(lambda: len(faults) == 4)
    assert listen(scenario) == [True, False, True, False]


def test_speaker_survives_many_xrun_messages(folder):
    (folder / "noisy").touch()
    asyncio.run(asyncio.wait_for(Speaker("fake", 100).play(bytes(4800)), 10))


def test_floor_is_the_lowest_volume(folder):
    pcm = (sine(1000, 24000) * 32767).astype("<i2").tobytes()

    def loudest(volume, floor):
        for file in folder.glob("played-*"):
            file.unlink()
        speaker = Speaker("fake", volume)
        asyncio.run(asyncio.wait_for(speaker.play(pcm, floor=floor), 10))
        assert speaker.volume == volume
        played, = folder.glob("played-*")
        return abs(np.frombuffer(played.read_bytes(), "<i4") / 2**31).max()
    assert loudest(10, 50) == pytest.approx(0.125, rel=0.05)
    assert loudest(100, 50) == pytest.approx(0.5, rel=0.05)
    assert loudest(10, 0) == pytest.approx(0.005, rel=0.05)


def test_speaker_failure_is_reported_but_stop_is_not_one(folder, monkeypatch):
    async def run():
        speaker = Speaker("fake", 100)
        playing = asyncio.create_task(speaker.play(bytes(48000 * 5)))
        await until(lambda: list(folder.glob("played-*")))
        speaker.stop()
        await asyncio.wait_for(playing, 1)
        (folder / "amp-broken").touch()
        with pytest.raises(SpeakerError, match="No such device"):
            await speaker.play(bytes(48000))
        monkeypatch.setenv("PATH", "/nonexistent")
        with pytest.raises(SpeakerError, match="cannot start"):
            await speaker.play(bytes(48000))
        assert not speaker.busy
    asyncio.run(asyncio.wait_for(run(), 20))


def test_button_failure_is_logged(monkeypatch, caplog):
    def read_edge_events():
        raise OSError("the chip is gone")
    gpiod, line = ModuleType("gpiod"), MagicMock()
    gpiod.LineSettings = MagicMock()
    gpiod.request_lines = lambda *args, **options: SimpleNamespace(read_edge_events=read_edge_events)
    monkeypatch.setitem(sys.modules, "gpiod", gpiod)
    monkeypatch.setitem(sys.modules, "gpiod.line", line)

    async def run():
        button.watch("/dev/gpiochip0", 17, lambda: None)
        await until(lambda: "the chip is gone" in caplog.text, 5)
    with caplog.at_level(logging.INFO):
        asyncio.run(run())
