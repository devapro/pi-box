"""Commands for trying the parts by hand: say, ask, test-audio, test-leds. Texts for the user are in Russian."""
from __future__ import annotations

import asyncio
import contextlib
import math
import uuid

import aiohttp
import numpy as np

from . import leds, tts
from .assistant import RATE, prefetch
from .audio import FRAME_MS, MIC_RATE, Microphone, Speaker, find_device, tone
from .config import Config
from .hermes import HermesClient
from .memory import Memory
from .text import SentenceSplitter
from .volume import Volume


def builtin_speaker(config: Config) -> Speaker:
    """For the commands: at the volume last set by voice."""
    speaker = Speaker(find_device(config.audio_device), config.volume)
    Volume(speaker, None, Memory(config.path(config.memory_file)))
    return speaker


async def say(config: Config, text: str) -> int:
    async with aiohttp.ClientSession() as http:
        engine = tts.create(config, http)

        async def sentences():
            splitter = SentenceSplitter()
            for sentence in splitter.feed(text + "\n") + splitter.flush():
                async for chunk in engine.synthesize(sentence):
                    yield chunk
        try:
            await engine.prepare()
            await builtin_speaker(config).play_stream(
                prefetch(sentences(), 100), RATE)
        finally:
            await engine.close()
    return 0


async def ask(config: Config, text: str) -> int:
    answer = ""
    async with aiohttp.ClientSession() as http:
        async for delta in HermesClient(config, http).ask(text, f"pibox-cli-{uuid.uuid4().hex}"):
            print(delta, end="", flush=True)
            answer += delta
    print()
    return await say(config, answer) if answer.strip() else 1


def decibels(pcm: bytes) -> float:
    samples = np.frombuffer(pcm, "<i2").astype(np.float64)
    return 20 * math.log10(max(math.sqrt(float((samples ** 2).mean())), 1) / 32768) if len(samples) else -90.3


async def record(config: Config, seconds: float) -> bytes:
    frames, done = [], asyncio.Event()

    def on_frame(frame: bytes) -> None:
        frames.append(frame)
        if len(frames) * FRAME_MS >= seconds * 1000:
            done.set()

    task = asyncio.create_task(
        Microphone(find_device(config.audio_device), config.mic_channel, config.mic_gain_db).run(on_frame))
    try:
        await asyncio.wait_for(done.wait(), seconds + 5)
    except TimeoutError:
        pass
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return b"".join(frames)


async def test_audio(config: Config) -> int:
    speaker = builtin_speaker(config)
    print("Динамик: должны прозвучать три ноты.")
    await speaker.play(tone((523, 0.25), (659, 0.25), (784, 0.35)))
    print("Микрофон: говорите 4 секунды...")
    pcm = await record(config, 4)
    if not pcm:
        print("✗ Микрофон не отвечает. Проверьте провода и ./pibox doctor")
        return 1
    peak = int(np.abs(np.frombuffer(pcm, "<i2").astype(np.int32)).max())
    print(f"Средний уровень {decibels(pcm):.0f} дБ, пик {20 * math.log10(max(peak, 1) / 32768):.0f} дБ.")
    if peak < 30:
        print("✗ Тишина: проверьте провод SD, питание 3,3 В и MIC_CHANNEL (left или right).")
        return 1
    if peak >= 32700:
        print("! Звук перегружен: уменьшите MIC_GAIN_DB.")
    elif decibels(pcm) < -50:
        print("! Тихо: увеличьте MIC_GAIN_DB.")
    print("Воспроизвожу запись.")
    await speaker.play(pcm, MIC_RATE)
    return 0


async def test_leds(config: Config) -> int:
    lamps = leds.Leds(config.led_listen_gpio, config.led_think_gpio)
    if not lamps.ready:
        print("✗ Светодиоды выключены в .env или GPIO недоступен (подробности выше).")
        return 1
    for name, title, gpio in ((leds.LISTEN, "слушает", config.led_listen_gpio),
                              (leds.THINK, "готовит ответ", config.led_think_gpio)):
        if gpio >= 0:
            print(f"Горит «{title}», GPIO{gpio}")
            lamps.show(name)
            await asyncio.sleep(3)
    for title, pattern in (("Hermes ещё не готов", leds.NOT_READY), ("ошибка", leds.ERROR)):
        print(f"Мигание «{title}»")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(leds.blink(lamps, pattern), 3)
    lamps.close()
    print("Не загорелся: переверните светодиод и проверьте резистор и землю.")
    return 0
