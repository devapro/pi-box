from pibox_voice.config import Config
from pibox_voice.voice.recorder import Recorder

FRAME = bytes(640)  # 20 ms


def run(speech, no_speech_seconds=6.0, limit=2000):
    """`speech` maps milliseconds to voice probability. Returns (duration ms, result)."""
    clock = iter(range(0, 10**9, 10))
    recorder = Recorder(Config(), no_speech_seconds, lambda _: speech(next(clock)))
    for count in range(1, limit):
        if recorder.feed(FRAME):
            return count * 20, recorder.result()
    raise AssertionError("did not stop")


def test_no_speech():
    assert run(lambda ms: 0) == (6000, None)


def test_stops_after_silence_and_keeps_pre_roll():
    duration, audio = run(lambda ms: 0.9 if 1000 <= ms < 3000 else 0)
    assert 3780 <= duration <= 3820
    assert abs(len(audio) / 32 - (duration - 500)) <= 40


def test_pause_inside_a_phrase_does_not_stop():
    duration, _ = run(lambda ms: 0.9 if 500 <= ms < 1500 or 2000 <= ms < 3000 else 0)
    assert duration >= 3780


def test_click_is_not_speech():
    assert run(lambda ms: 0.9 if 1000 <= ms < 1060 else 0)[1] is None


def test_maximum_length():
    assert 30000 <= run(lambda ms: 0.9)[0] <= 30200
