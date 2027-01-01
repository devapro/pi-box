"""./pibox doctor: checks every part and says what to do about a broken one. Texts for the user are in Russian."""
from __future__ import annotations

import shutil
import time
import wave
from datetime import datetime
from pathlib import Path

import aiohttp

from .agent import hermes
from .cli import record
from .config import Config, ConfigError
from .device import camera
from .device.audio import Speaker
from .device.bluetooth import Bluetooth
from .errors import CONNECTION_ERRORS, KeyRejected, NetworkError, ToolError, VoiceError
from .home import Home
from .memory import Memory
from .pcm import MIC_RATE, decibels, resample
from .reminders import Clock
from .speech import stt, tts
from .voice import wake
from .voice.assistant import ASSETS


async def check_cloud(config: Config, http: aiohttp.ClientSession, report) -> None:
    """Keys and models of every provider in use. Free, except for one word spoken by Yandex."""
    used = [stt.cloud_model(config), hermes.cloud_model(config), tts.cloud_model(config)]
    openai, openrouter, yandex = ([model for provider, model in filter(None, used) if provider == name]
                                  for name in ("openai", "openrouter", "yandex"))
    if yandex:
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
    engine = stt.local_engine(config)
    if engine is None:
        print("– запасное распознавание " + ("выключено" if config.stt_fallback == "none" else
                                             f"{config.stt_fallback} не установлено или не знает ваших языков"))
        return
    title = "распознавание речи" if engine == config.stt_provider else "запасное распознавание"
    with wave.open(str(ASSETS / "no_network.wav")) as source:
        pcm = resample(source.readframes(source.getnframes()), source.getframerate(), MIC_RATE)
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


def check_clock() -> None:
    """Only for information: without a network the clock may be right as well."""
    zone = str(Path("/etc/localtime").resolve()).partition("zoneinfo/")[2] or time.tzname[0]
    print(f"✓ время: {datetime.now():%d.%m.%Y %H:%M}, часовой пояс {zone}. Другой пояс: "
          "sudo timedatectl set-timezone Europe/Moscow, затем ./pibox restart")
    print("✓ часы сверены по сети" if Clock().synchronized() else
          "– часы не сверены по сети: будильники начнут работать через 10 минут после включения. "
          "Проверьте: timedatectl")


async def doctor(config: Config, with_audio: bool) -> int:
    failures = 0

    def report(ok: bool, good: str, bad: str) -> None:
        nonlocal failures
        failures += not ok
        print(("✓ " + good) if ok else ("✗ " + bad))

    if with_audio:
        pcm = await record(config, 1)
        report(bool(pcm), f"микрофон отвечает, уровень {decibels(pcm):.0f} дБ",
               "микрофон не отвечает: проверьте провода и блок pi-box в /boot/firmware/config.txt, "
               "а на другой плате – I2S и AUDIO_DEVICE")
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
    check_clock()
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
            features = (await hermes.HermesClient(config, http).health()).get("features", {})
            report(bool(features.get("run_submission") and features.get("run_stop")),
                   "Hermes отвечает", "Hermes отвечает, но без Runs API: переустановите через ./install.sh")
        except VoiceError as exc:
            report(False, "", f"Hermes не отвечает: {exc}. Журнал: ./pibox logs hermes")
    return min(failures, 1)
