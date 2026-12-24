"""Entry point: python -m pibox_voice {run,say,ask,test-audio,doctor}. Texts for the user are in Russian."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import math
import signal
import sys
import uuid

import aiohttp
import numpy as np

from . import button, stt, tts, wake
from .assistant import RATE, Assistant, prefetch
from .audio import FRAME_MS, MIC_RATE, Microphone, Speaker, find_device, tone
from .config import Config, ConfigError, load
from .errors import CONNECTION_ERRORS, VoiceError
from .hermes import HermesClient
from .text import SentenceSplitter

log = logging.getLogger("pibox")


async def run(config: Config) -> int:
    device = find_device(config.audio_device)
    speaker = Speaker(device, config.volume)
    detector = wake.create(config)
    async with aiohttp.ClientSession() as http:
        assistant = Assistant(config, detector, stt.OpenAITranscriber(config, http), HermesClient(config, http),
                              tts.create(config, http), speaker)
        button.watch(config.button_gpio, assistant.on_button)
        stop = asyncio.Event()
        for number in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(number, stop.set)
        microphone = asyncio.create_task(
            Microphone(device, config.mic_channel, config.mic_gain_db).run(assistant.on_frame))
        stopping = asyncio.create_task(stop.wait())
        log.info("ready: device %s, wake word %r, speech engine %s", device, detector.phrase, config.tts_engine)
        await asyncio.wait([microphone, stopping], return_when=asyncio.FIRST_COMPLETED)
        await assistant.close()
        if microphone.done():
            microphone.result()  # raises: systemd restarts the service
        microphone.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await microphone
    return 0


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
            await Speaker(find_device(config.audio_device), config.volume).play_stream(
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
    speaker = Speaker(find_device(config.audio_device), config.volume)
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

    async with aiohttp.ClientSession() as http:
        for model in {config.stt_model, config.tts_model}:
            try:
                async with http.get(f"{config.openai_base_url}/models/{model}",
                                    headers={"Authorization": f"Bearer {config.openai_api_key}"},
                                    timeout=aiohttp.ClientTimeout(total=15)) as response:
                    reason = {401: "ключ OPENAI_API_KEY не принят", 404: "модель недоступна для этого ключа",
                              403: "у ключа нет прав"}.get(response.status, f"HTTP {response.status}")
                    report(response.status == 200, f"OpenAI: {model} доступна", f"OpenAI, {model}: {reason}")
            except CONNECTION_ERRORS as exc:
                report(False, "", f"нет связи с OpenAI: {exc!r}")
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
    commands.add_parser("doctor").add_argument("--no-audio", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.command == "run" else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        config = load()
        if not config.openai_api_key:
            raise ConfigError("В .env не заполнен OPENAI_API_KEY")
        match args.command:
            case "run":
                return asyncio.run(run(config))
            case "say":
                return asyncio.run(say(config, args.text))
            case "ask":
                return asyncio.run(ask(config, args.text))
            case "test-audio":
                return asyncio.run(test_audio(config))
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
