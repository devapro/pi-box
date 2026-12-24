import numpy as np
import pytest

from pibox_voice.audio import HW_FRAME_BYTES, MicConverter, SpeakerConverter, find_device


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
