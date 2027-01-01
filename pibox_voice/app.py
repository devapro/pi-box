"""The voice service: puts the parts together, watches them and closes them."""
from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import aiohttp

from .agent.hermes import HermesClient
from .config import Config
from .device import button, camera, leds
from .device.audio import Microphone, Speaker, find_device
from .device.bluetooth import Bluetooth
from .home import Home
from .memory import Memory
from .music.media import Library
from .music.player import Player
from .music.stations import Blacklist, Favorites
from .music.volume import Volume
from .reminders import Due, Reminders
from .speech import stt, tts
from .tools.device import DeviceTools
from .tools.home import HomeTools
from .tools.music import MusicTools
from .tools.server import ToolServer
from .tools.timers import TimerTools
from .voice import wake
from .voice.assistant import Alert, Assistant

log = logging.getLogger("pibox")


@dataclass
class Service:
    """The parts that serve() starts, watches and closes; the others are reachable only through them."""
    device: str
    phrase: str
    transcriber: stt.Transcriber
    assistant: Assistant
    microphone: Microphone
    bluetooth: Bluetooth
    tools: ToolServer
    reminders: Reminders
    indicator: leds.Indicator


def phrase(due: Due) -> str:
    """What the user hears. A task is not said: the agent gets its text."""
    entry = due.entry
    if due.missed:
        name = {"timer": "таймер", "alarm": "будильник", "reminder": "напоминание"}[entry.kind]
        return f"Время уже прошло: {name} на {datetime.fromtimestamp(entry.due):%H:%M}" + (
            f", {entry.text}" if entry.text else "")
    name, alone = {"timer": ("Таймер", "Время вышло"), "alarm": ("Будильник", "Будильник"),
                   "reminder": ("Напоминаю", "")}[entry.kind]
    return f"{name}: {entry.text}" if entry.text else alone


def announce(assistant: Assistant, due: Due) -> None:
    if due.entry.kind == "task":
        assistant.perform(due.entry.text, due.done, due.wanted)
        return
    urgent = due.entry.kind in ("timer", "alarm") and not due.missed
    assistant.announce(Alert(phrase(due), urgent=urgent, times=0 if urgent else 2, later=due.missed,
                             on_end=due.done, wanted=due.wanted))


def build(config: Config, http: aiohttp.ClientSession) -> Service:
    """Nothing runs yet: every part only gets to know the ones it needs."""
    device = find_device(config.audio_device)
    memory = Memory(config.path(config.memory_file))
    speaker = Speaker(device, config.volume)
    detector = wake.create(config)
    indicator = leds.Indicator(leds.Leds(config.gpio_chip, config.led_listen_gpio, config.led_think_gpio))
    player = Player(speaker, config.music_volume)
    volume = Volume(speaker, player, memory)
    bluetooth = Bluetooth(speaker, memory)
    transcriber = stt.create(config, http)
    assistant = Assistant(config, detector, transcriber, HermesClient(config, http, lambda: tools.prompts),
                          tts.create(config, http), speaker, player, watchers=[indicator])
    reminders = Reminders(memory, lambda due: announce(assistant, due))
    blacklist = Blacklist(memory)
    groups = [MusicTools(player, Library(config.path(config.music_dir), http, blacklist), Favorites(memory), blacklist,
                         volume, bluetooth),
              DeviceTools(volume, bluetooth, camera.Camera(config.camera_rotation), assistant.on_camera),
              TimerTools(reminders, lambda: assistant.conversing)]
    if config.tuya_api_key:
        groups.append(HomeTools(Home(http, config.tuya_url, config.tuya_api_key, config.tuya_allow_risky,
                                     lambda: assistant.heard)))
    tools = ToolServer(config.hermes_key, groups)
    microphone = Microphone(device, config.mic_channel, config.mic_gain_db, on_fault=assistant.on_fault)
    return Service(device, detector.phrase, transcriber, assistant, microphone, bluetooth, tools, reminders,
                   indicator)


async def run(config: Config) -> int:
    async with aiohttp.ClientSession() as http:
        return await serve(config, build(config, http))


async def serve(config: Config, service: Service) -> int:
    """Until SIGTERM (0) or until a part that must never end has ended (1)."""
    assistant, bluetooth = service.assistant, service.bluetooth
    loading = asyncio.create_task(service.transcriber.prepare())
    try:
        await service.tools.start(config.tools_port)
    except OSError as exc:  # the assistant works without music
        log.error("music and device tools are unavailable: %s", exc)
    button.watch(config.gpio_chip, config.button_gpio, assistant.on_button)
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    lasting = [asyncio.create_task(service.microphone.run(assistant.on_frame), name="microphone"),
               asyncio.create_task(assistant.watch_agent(), name="Hermes watch"),
               asyncio.create_task(bluetooth.watch(), name="bluetooth watch"),
               asyncio.create_task(service.reminders.run(), name="reminders")]
    stopping = asyncio.create_task(stop.wait())
    log.info("ready: device %s, wake word %r, recognition %s, speech engine %s", service.device, service.phrase,
             config.stt_provider, config.tts_engine)
    await asyncio.wait([*lasting, stopping], return_when=asyncio.FIRST_COMPLETED)
    dead = [task for task in lasting if task.done()]
    for task in dead:  # systemd restarts the service
        log.error("%s ended unexpectedly", task.get_name(),
                  exc_info=None if task.cancelled() else task.exception())
    for task in (stopping, loading, *lasting):
        task.cancel()
    for close in (service.tools.close, assistant.close, service.transcriber.close, bluetooth.close,
                  service.indicator.close):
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
