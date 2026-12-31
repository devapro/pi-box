"""Sound maths shared by the parts that make, change and measure mono s16 PCM."""
from __future__ import annotations

import math

import numpy as np

MIC_RATE = 16000  # what the wake word, the recorder and speech recognition get
SPEECH_RATE = 24000  # what the speech engines give


def tone(*notes: tuple[float, float], rate: int = SPEECH_RATE, level: float = 0.25) -> bytes:
    """Build a signal from (frequency Hz, seconds) notes. Frequency 0 is a pause."""
    parts = []
    for frequency, seconds in notes:
        index = np.arange(int(rate * seconds))
        fade = np.minimum(1, np.minimum(index, index[::-1]) / (rate * 0.008))
        parts.append(np.sin(2 * np.pi * frequency * index / rate) * fade * level)
    return (np.concatenate(parts) * 32767).astype("<i2").tobytes()


def resample(pcm: bytes, source: int, target: int) -> bytes:
    samples = np.frombuffer(pcm[:len(pcm) & ~1], "<i2")
    positions = np.arange(int(len(samples) * target / source)) * source / target
    return np.interp(positions, np.arange(len(samples)), samples).astype("<i2").tobytes()


def halve(pcm: bytes) -> bytes:
    """Half the sample rate. Unlike resample(), leaves no seams between chunks of a stream."""
    return np.frombuffer(pcm, "<i2").reshape(-1, 2).mean(axis=1).astype("<i2").tobytes()


def loudness(volume: int) -> float:
    """Gain for a volume of 0 to 100. Squared: closer to perceived loudness."""
    return (volume / 100) ** 2


def decibels(pcm: bytes) -> float:
    samples = np.frombuffer(pcm, "<i2").astype(np.float64)
    return 20 * math.log10(max(math.sqrt(float((samples ** 2).mean())), 1) / 32768) if len(samples) else -90.3
