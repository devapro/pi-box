"""Entry point: python -m pibox_voice {run,say,ask,test-audio,test-leds,doctor}. Texts for the user are in Russian."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import shutil
import signal
import sys
import time
import uuid
import wave
from collections.abc import Awaitable, Callable

import aiohttp
import numpy as np

from . import button, camera, leds, stt, tts, wake
from .assistant import ASSETS, RATE, Assistant, prefetch
from .audio import FRAME_MS, MIC_RATE, Microphone, Speaker, find_device, tone
from .bluetooth import Bluetooth
from .config import LOCAL_STT, Config, ConfigError, load, openrouter_model
from .errors import CONNECTION_ERRORS, KeyRejected, NetworkError, ToolError, VoiceError
from .hermes import HermesClient
from .home import Home
from .media import Library
from .memory import Memory
from .player import Player
from .text import SentenceSplitter
from .stations import Blacklist, Favorites
from .tools import ToolServer
from .volume import Volume

log = logging.getLogger("pibox")


async def run(config: Config) -> int:
    device = find_device(config.audio_device)
    memory = Memory(config.path(config.memory_file))
    speaker = Speaker(device, config.volume)
    detector = wake.create(config)
    lamps = leds.Leds(config.led_listen_gpio, config.led_think_gpio)
    player = Player(speaker, config.music_volume)
    volume = Volume(speaker, player, memory)
    bluetooth = Bluetooth(speaker, memory)
    async with aiohttp.ClientSession() as http:
        transcriber = stt.create(config, http)
        loading = asyncio.create_task(transcriber.prepare())
        assistant = Assistant(config, detector, transcriber, HermesClient(config, http),
                              tts.create(config, http), speaker, player, lamps)
        home = Home(http, config.tuya_url, config.tuya_api_key, config.tuya_allow_risky,
                    lambda: assistant.heard) if config.tuya_api_key else None
        tools = ToolServer(player, Library(config.path(config.music_dir), http), Favorites(memory),
                           Blacklist(memory), volume, bluetooth, camera.Camera(config.camera_rotation), assistant.on_camera, config.hermes_key, home)
        try:
            await tools.start(config.tools_port)
        except OSError as exc:  # the assistant works without music
            log.error("music and device tools are unavailable: %s", exc)
        button.watch(config.button_gpio, assistant.on_button)
        stop = asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(number, stop.set)
        lasting = [
            asyncio.create_task(Microphone(device, config.mic_channel, config.mic_gain_db,
                                           on_fault=assistant.on_fault).run(assistant.on_frame), name="microphone"),
            asyncio.create_task(assistant.watch_agent(), name="Hermes watch"),
            asyncio.create_task(bluetooth.watch(), name="bluetooth watch")]
        stopping = asyncio.create_task(stop.wait())
        log.info("ready: device %s, wake word %r, recognition %s, speech engine %s", device, detector.phrase,
                 config.stt_provider, config.tts_engine)
        await asyncio.wait([*lasting, stopping], return_when=asyncio.FIRST_COMPLETED)
        dead = [task for task in lasting if task.done()]
        for task in dead:  # systemd restarts the service
            log.error("%s ended unexpectedly", task.get_name(),
                      exc_info=None if task.cancelled() else task.exception())
        for task in (stopping, loading, *lasting):
            task.cancel()
        for close in (tools.close, assistant.close, transcriber.close, bluetooth.close, lamps.close):
            await close_safely(close)
        await asyncio.gather(*lasting, return_exceptions=True)
    return 1 if dead else 0


async def close_safely(close: Callable[[], Awaitable[None] | None]) -> None:
    """One failure must not leave the rest open."""
    try:
        if (closing := close()) is not None:
            await closing
    except Exception:
        log.exception("%s failed", close.__qualname__)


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


async def check_cloud(config: Config, http: aiohttp.ClientSession, report) -> None:
    """Keys and models of every provider in use. Free, except for one word spoken by Yandex."""
    openai, openrouter = [], []
    if config.stt_provider not in LOCAL_STT:
        (openrouter if config.stt_provider == "openrouter" else openai).append(config.speech_to_text()[2])
    if config.llm_provider == "openrouter":
        openrouter.append(openrouter_model(config.llm_model))
    else:
        openai.append(config.llm_model)
    if config.tts_engine == "openrouter":
        openrouter.append(config.openrouter_tts_model)
    elif config.tts_engine == "openai":
        openai.append(config.tts_model)
    elif config.tts_engine == "yandex":
        await check_yandex(config, http, report)

    async def status(url: str, key: str) -> int:
        async with http.get(url, headers={"Authorization": f"Bearer {key}"},
                            timeout=aiohttp.ClientTimeout(total=15)) as response:
            return response.status

    try:
        for model in dict.fromkeys(openai):
            code = await status(f"{config.openai_base_url}/models/{model}", config.openai_api_key)
            reason = {401: "ключ OPENAI_API_KEY не принят", 404: "модель недоступна для этого ключа",
                      403: "у ключа нет прав"}.get(code, f"HTTP {code}")
            report(code == 200, f"OpenAI: {model} доступна", f"OpenAI, {model}: {reason}")
    except CONNECTION_ERRORS as exc:
        report(False, "", f"нет связи с OpenAI: {exc!r}")
    if not openrouter:
        return
    try:
        code = await status(f"{config.openrouter_base_url}/key", config.openrouter_api_key)
        report(code == 200, "OpenRouter: ключ принят",
               "OpenRouter: " + ("ключ OPENROUTER_API_KEY не принят" if code == 401 else f"HTTP {code}"))
        for model in dict.fromkeys(openrouter):
            code = await status(f"{config.openrouter_base_url}/models/{model}/endpoints", config.openrouter_api_key)
            report(code == 200, f"OpenRouter: {model} есть в каталоге",
                   f"OpenRouter, {model}: " + ("нет такой модели" if code == 404 else f"HTTP {code}"))
    except CONNECTION_ERRORS as exc:
        report(False, "", f"нет связи с OpenRouter: {exc!r}")


async def check_yandex(config: Config, http: aiohttp.ClientSession, report) -> None:
    """SpeechKit has no free request that checks the key, the voice and the role together."""
    try:
        size = 0
        async for chunk in tts.YandexSynthesizer(config, http).synthesize("Проверка"):
            size += len(chunk)
        report(size > 0, f"Yandex SpeechKit: голос {config.yandex_tts_voice} работает", "Yandex SpeechKit: пустой ответ")
    except KeyRejected as exc:
        report(False, "", "Yandex SpeechKit: ключ YANDEX_API_KEY не принят или у сервисного аккаунта нет роли "
                          f"ai.speechkit-tts.user: {exc}")
    except NetworkError as exc:
        report(False, "", f"нет связи с Yandex SpeechKit: {exc}")
    except VoiceError as exc:
        report(False, "", f"Yandex SpeechKit, проверьте YANDEX_TTS_VOICE и YANDEX_TTS_ROLE: {exc}")


async def check_local_stt(config: Config, report) -> None:
    """Recognizes a recorded phrase: shows that the model works and how fast it is on this board."""
    if config.stt_provider in LOCAL_STT:
        engine, title = config.stt_provider, "распознавание речи"
    elif stt.fallback_ready(config):
        engine, title = config.stt_fallback, "запасное распознавание"
    else:
        print("– запасное распознавание " + ("выключено" if config.stt_fallback == "none" else
                                             f"{config.stt_fallback} не установлено или не знает ваших языков"))
        return
    with wave.open(str(ASSETS / "no_network.wav")) as source:
        pcm = tts.resample(source.readframes(source.getnframes()), source.getframerate(), MIC_RATE)
    transcriber = stt.LocalTranscriber(config, engine, keep=True)
    try:
        started = time.monotonic()
        await transcriber.transcribe(b"")
        loaded = time.monotonic()
        text = await transcriber.transcribe(pcm)
        report(bool(text), f"{title} {engine}: загрузка {loaded - started:.1f} с, фраза в {len(pcm) / 2 / MIC_RATE:.1f} с "
                           f"распознана за {time.monotonic() - loaded:.1f} с: «{text}»",
               f"{title} {engine}: пустой результат")
    except VoiceError as exc:
        report(False, "", f"{title}: {exc}")
    finally:
        await transcriber.close()


async def doctor(config: Config, with_audio: bool) -> int:
    failures = 0

    def report(ok: bool, good: str, bad: str) -> None:
        nonlocal failures
        failures += not ok
        print(("✓ " + good) if ok else ("✗ " + bad))

    if with_audio:
        pcm = await record(config, 1)
        report(bool(pcm), f"микрофон отвечает, уровень {decibels(pcm):.0f} дБ",
               "микрофон не отвечает: проверьте провода и блок pi-box в /boot/firmware/config.txt")
        if pcm and not any(pcm):
            report(False, "", "с микрофона идут одни нули: проверьте провод SD и MIC_CHANNEL")
    try:
        report(True, f"слово активации: {wake.create(config).phrase}", "")
    except (ConfigError, ImportError) as exc:
        report(False, "", f"слово активации: {exc}")
    print(("✓" if config.piper_installed else "–") + " запасной голос Piper "
          + ("установлен" if config.piper_installed else "не установлен"))
    await check_local_stt(config, report)
    report(bool(shutil.which("ffmpeg")), "музыка и радио: ffmpeg установлен",
           "музыка и радио: нет ffmpeg, запустите ./install.sh")
    # Both are optional, so they are reported but do not count as failures.
    try:
        print(f"✓ камера: {await camera.Camera().detect()}")
    except ToolError as exc:
        print(f"– камера: {exc}")
    wireless = Bluetooth(Speaker("", 0), Memory(config.path(config.memory_file)))
    try:
        await wireless.adapter()
        await wireless.outputs()
        print("✓ Bluetooth работает")
    except ToolError as exc:
        print(f"– Bluetooth: {exc}")
    finally:
        await wireless.close()

    async with aiohttp.ClientSession() as http:
        await check_cloud(config, http, report)
        if config.tuya_api_key:
            home = Home(http, config.tuya_url, config.tuya_api_key, config.tuya_allow_risky, lambda: (0, ""))
            try:
                devices = await home.devices()
                report(True, f"умный дом Tuya: устройств {len(devices)}", "")
                for item in devices:
                    note = item.get("control", "") + ("" if item.get("online", True) else " (не в сети)")
                    print(f"    {item.get('room') or 'без комнаты'}: {item.get('name', '')}" + (f" – {note.strip()}" if note else ""))
            except ToolError as exc:
                report(False, "", f"умный дом: {exc}")
        try:
            features = (await HermesClient(config, http).health()).get("features", {})
            report(bool(features.get("run_submission") and features.get("run_stop")),
                   "Hermes отвечает", "Hermes отвечает, но без Runs API: переустановите через ./install.sh")
        except VoiceError as exc:
            report(False, "", f"Hermes не отвечает: {exc}. Журнал: ./pibox logs hermes")
    return min(failures, 1)


def main() -> int:
    parser = argparse.ArgumentParser(prog="pibox")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run")
    commands.add_parser("say").add_argument("text")
    commands.add_parser("ask").add_argument("text")
    commands.add_parser("test-audio")
    commands.add_parser("test-leds")
    commands.add_parser("doctor").add_argument("--no-audio", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.command == "run" else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        config = load()
        config.check()
        match args.command:
            case "run":
                return asyncio.run(run(config))
            case "say":
                return asyncio.run(say(config, args.text))
            case "ask":
                return asyncio.run(ask(config, args.text))
            case "test-audio":
                return asyncio.run(test_audio(config))
            case "test-leds":
                return asyncio.run(test_leds(config))
            case "doctor":
                return asyncio.run(doctor(config, not args.no_audio))
    except (ConfigError, VoiceError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 2


if __name__ == "__main__":
    sys.exit(main())
