"""Bluetooth speakers and headphones: search, connect by number, and the switch of the sound output.

BlueZ handles the radio, BlueALSA turns a connected speaker into an ALSA device; both are reached
over the system D-Bus. Only sound devices can be connected: a keyboard could type commands.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re

from dbus_fast import BusType, DBusError, Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_method

from ..errors import ToolError
from ..memory import Memory
from .audio import Speaker

log = logging.getLogger(__name__)

BLUEZ, ADAPTER, DEVICE = "org.bluez", "org.bluez.Adapter1", "org.bluez.Device1"
AGENT_PATH = "/pibox/agent"
AUDIO_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
NEW_DEVICE_SECONDS = 10
CONNECT_SECONDS = 50  # Hermes waits 60 s for a tool
LAST = "bluetooth"  # the speaker to return to after a restart


class Agent(ServiceInterface):
    """Answers BlueZ during pairing, and only for the device the user has chosen."""

    def __init__(self) -> None:
        super().__init__("org.bluez.Agent1")
        self.expected = ""

    def _check(self, device: str) -> None:
        if device != self.expected:
            log.warning("refused an unexpected bluetooth pairing")
            raise DBusError("org.bluez.Error.Rejected", "not requested")

    @dbus_method()
    def Release(self):
        pass

    @dbus_method()
    def Cancel(self):
        pass

    @dbus_method()
    def RequestPinCode(self, device: "o") -> "s":  # noqa: F821
        self._check(device)
        return "0000"  # what old headphones without a screen use

    @dbus_method()
    def RequestPasskey(self, device: "o") -> "u":  # noqa: F821
        self._check(device)
        return 0

    @dbus_method()
    def RequestConfirmation(self, device: "o", passkey: "u"):  # noqa: F821
        self._check(device)

    @dbus_method()
    def RequestAuthorization(self, device: "o"):  # noqa: F821
        self._check(device)

    @dbus_method()
    def AuthorizeService(self, device: "o", uuid: "s"):  # noqa: F821
        self._check(device)


def alsa_device(address: str) -> str:
    return f"bluealsa:DEV={address},PROFILE=a2dp"


def is_audio(device: dict) -> bool:
    return (AUDIO_SINK in device.get("UUIDs", []) or device.get("Icon", "").startswith("audio-")
            or device.get("Class", 0) >> 8 & 0x1F == 4)


class Bluetooth:
    RETRIES = (3, 20, 60)  # seconds between attempts to find the last speaker after a start
    WATCH_SECONDS = 3

    def __init__(self, speaker: Speaker, memory: Memory) -> None:
        self._speaker, self._memory = speaker, memory
        self._bus: MessageBus | None = None
        self._agent = Agent()
        self._opening, self._lock = asyncio.Lock(), asyncio.Lock()
        self._numbers: list[str] = []  # addresses in the order they were last read out
        # Speakers that have had the sound and are still connected. One that has just failed is among them,
        # so watch() does not try it forever.
        self._tried: set[str] = set()

    # --- D-Bus ---

    async def _call(self, path: str, interface: str, member: str, signature: str = "", *body,
                    service: str = BLUEZ, timeout: float = 25):
        async with self._opening:
            if not self._bus or not self._bus.connected:
                try:
                    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
                except (OSError, DBusError) as exc:
                    raise ToolError(f"нет системной шины D-Bus: {exc}") from None
                bus.export(AGENT_PATH, self._agent)
                self._bus = bus
        try:
            reply = await asyncio.wait_for(self._bus.call(Message(
                destination=service, path=path, interface=interface, member=member, signature=signature,
                body=list(body))), timeout)
        except TimeoutError:
            raise ToolError("Bluetooth не отвечает") from None
        except (OSError, EOFError) as exc:
            raise ToolError(f"связь с D-Bus прервалась: {exc!r}") from None
        if reply.message_type is MessageType.ERROR:
            detail = str(reply.body[0]) if reply.body else ""
            raise DBusError(reply.error_name, detail)
        return reply.body[0] if reply.body else None

    async def _objects(self, service: str = BLUEZ, path: str = "/") -> dict[str, dict]:
        found = await self._call(path, "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", service=service)
        return {name: {interface: {key: value.value for key, value in values.items()}
                       for interface, values in interfaces.items()} for name, interfaces in found.items()}

    async def _set(self, path: str, interface: str, name: str, value: Variant) -> None:
        await self._call(path, "org.freedesktop.DBus.Properties", "Set", "ssv", interface, name, value)

    async def _state(self) -> tuple[str, dict[str, dict]]:
        """The adapter, switched on, and its devices by address."""
        try:
            objects = await self._objects()
        except DBusError as exc:
            raise ToolError(f"служба Bluetooth не работает: {exc.text}") from None
        adapter = next((path for path in sorted(objects) if ADAPTER in objects[path]), None)
        if not adapter:
            raise ToolError("на плате не найден адаптер Bluetooth")
        if not objects[adapter][ADAPTER].get("Powered"):
            try:
                await self._set(adapter, ADAPTER, "Powered", Variant("b", True))
            except DBusError:
                raise ToolError("Bluetooth выключен или заблокирован, нужно запустить ./install.sh") from None
        return adapter, {item[DEVICE]["Address"]: item[DEVICE] | {"path": path} for path, item in objects.items()
                         if DEVICE in item and item[DEVICE].get("Adapter", adapter) == adapter}

    # --- tools ---

    async def adapter(self) -> str:
        return (await self._state())[0]

    async def devices(self, search: bool = False) -> dict:
        """Known devices, and with `search` also those in pairing mode nearby."""
        async with self._lock:
            adapter, devices = await self._state()
            if search:
                devices = await self._discover(adapter, lambda found: False)
        named = {address: item for address, item in devices.items()
                 if item.get("Paired") or item.get("Name")}  # without a name there is nothing to say
        audio = {address: item for address, item in named.items() if is_audio(item)}
        self._numbers = sorted(audio, key=lambda address: (
            not audio[address].get("Connected"), not audio[address].get("Paired"), -audio[address].get("RSSI", -200)))
        return {"devices": [{"number": number, "name": audio[address]["Alias"],
                             "connected": bool(audio[address].get("Connected")),
                             "paired": bool(audio[address].get("Paired"))}
                            for number, address in enumerate(self._numbers, 1)],
                "not_supported": [item["Alias"] for address, item in named.items() if address not in audio][:10]}

    async def _discover(self, adapter: str, enough) -> dict[str, dict]:
        try:
            # Speakers use classic Bluetooth; without the filter the list is full of nameless beacons.
            await self._call(adapter, ADAPTER, "SetDiscoveryFilter", "a{sv}", {"Transport": Variant("s", "bredr")})
            await self._call(adapter, ADAPTER, "StartDiscovery")
        except DBusError as exc:
            raise ToolError(f"не удалось начать поиск: {exc.text}") from None
        try:
            for _ in range(NEW_DEVICE_SECONDS):
                await asyncio.sleep(1)
                devices = (await self._state())[1]
                if enough(devices):
                    break
            return devices
        finally:
            with contextlib.suppress(DBusError, ToolError):
                await self._call(adapter, ADAPTER, "StopDiscovery")

    def _address(self, number: int) -> str:
        if not self._numbers:
            raise ToolError("сначала нужно получить список устройств")
        if not isinstance(number, int) or not 1 <= number <= len(self._numbers):
            raise ToolError(f"в списке номера от 1 до {len(self._numbers)}")
        return self._numbers[number - 1]

    async def connect(self, number: int) -> dict:
        address = self._address(number)
        async with self._lock:
            try:
                async with asyncio.timeout(CONNECT_SECONDS):
                    name = await self._connect(address)
            except TimeoutError:
                raise ToolError("устройство не ответило вовремя") from None
        self._memory.set(LAST, address)
        return {"connected": name, "note": "звук теперь идёт на это устройство"}

    async def _connect(self, address: str) -> str:
        adapter, devices = await self._state()
        if address not in devices:  # BlueZ forgets new devices 30 s after a search
            devices = await self._discover(adapter, lambda found: address in found)
        if address not in devices:
            raise ToolError("устройство больше не видно: включите на нём режим сопряжения и повторите поиск")
        device = devices[address]
        path, previous = device["path"], self._tried - {address}
        try:
            if not device.get("Paired"):
                self._agent.expected = path
                await self._call("/org/bluez", "org.bluez.AgentManager1", "RegisterAgent", "os", AGENT_PATH,
                                 "NoInputNoOutput")
                try:
                    await self._call(path, DEVICE, "Pair", timeout=30)
                except (ToolError, asyncio.CancelledError):  # too slow: BlueZ itself would go on
                    with contextlib.suppress(DBusError, ToolError):
                        await self._call(path, DEVICE, "CancelPairing")
                    raise
                finally:
                    self._agent.expected = ""
                    with contextlib.suppress(DBusError, ToolError):
                        await self._call("/org/bluez", "org.bluez.AgentManager1", "UnregisterAgent", "o", AGENT_PATH)
            await self._set(path, DEVICE, "Trusted", Variant("b", True))  # lets it return by itself
            if not device.get("Connected"):
                await self._call(path, DEVICE, "Connect")
        except DBusError as exc:
            log.warning("bluetooth: %s: %s", exc.type, exc.text)
            raise ToolError("не удалось подключиться: устройство должно быть включено, рядом и в режиме сопряжения "
                            f"({exc.type.rsplit('.', 1)[-1]}: {exc.text})") from None
        while address not in await self.outputs():  # the sound channel opens a moment later
            await asyncio.sleep(0.5)
        for other in previous & devices.keys():
            with contextlib.suppress(DBusError, ToolError):
                await self._call(devices[other]["path"], DEVICE, "Disconnect")
        self._switch(address)
        return device["Alias"]

    async def disconnect(self, number: int | None = None, forget: bool = False) -> dict:
        """Without a number: whatever is connected."""
        async with self._lock:
            adapter, devices = await self._state()
            if number is not None:
                address = self._address(number)
            else:
                address = next((key for key, item in devices.items() if item.get("Connected") and is_audio(item)), "")
            device = devices.get(address)
            if not device:
                raise ToolError("такого устройства уже нет" if number else "ничего не подключено")
            if self._speaker.output == alsa_device(address):
                self._switch("")  # before the link breaks, so that nothing is lost
            if address == self._memory.get(LAST):
                self._memory.set(LAST, None)
            try:
                if forget:
                    await self._call(adapter, ADAPTER, "RemoveDevice", "o", device["path"])
                else:
                    await self._call(device["path"], DEVICE, "Disconnect")
            except DBusError as exc:
                raise ToolError(f"не удалось отключить: {exc.text}") from None
            with contextlib.suppress(TimeoutError, ToolError):
                async with asyncio.timeout(5):  # once it is gone, it may come back by itself
                    while address in await self.outputs():
                        await asyncio.sleep(0.2)
                    self._tried.discard(address)
        return {"forgotten" if forget else "disconnected": device["Alias"], "output": self.output}

    # --- the sound output ---

    @property
    def output(self) -> str:
        return "bluetooth" if self._speaker.output else "встроенный динамик"

    async def outputs(self) -> list[str]:
        """Addresses of the speakers BlueALSA can play to."""
        try:
            found = await self._objects("org.bluealsa", "/org/bluealsa")
        except DBusError as exc:
            raise ToolError(f"служба звука Bluetooth не работает: {exc.text}") from None
        matches = (re.search(r"/dev_([0-9A-F_]{17})/a2dpsrc/sink$", path) for path in sorted(found))
        return [match[1].replace("_", ":") for match in matches if match]

    def _switch(self, address: str) -> None:
        if address:
            self._tried.add(address)
        self._speaker.route(alsa_device(address) if address else None)

    def _follow(self, outputs: list[str]) -> None:
        """Stay on the current speaker while it is there, otherwise move to one that has just appeared."""
        self._tried.intersection_update(outputs)
        if self._speaker.output not in map(alsa_device, outputs):
            self._switch(next((address for address in outputs if address not in self._tried), ""))

    async def watch(self) -> None:
        """Follow speakers that come and go by themselves. Runs until cancelled."""
        returning = asyncio.create_task(self._return_to_last())
        problem = ""
        try:
            while True:
                try:
                    if not self._lock.locked():
                        outputs = await self.outputs()
                        if not self._lock.locked():
                            self._follow(outputs)
                    problem = ""
                except Exception as exc:  # a D-Bus restart fails in many ways, and nobody restarts this task
                    self._follow([])
                    detail = str(exc) if isinstance(exc, ToolError) else repr(exc)
                    if detail != problem:
                        problem = detail
                        log.warning("bluetooth: %s", problem)
                await asyncio.sleep(self.WATCH_SECONDS)
        finally:
            returning.cancel()

    async def _return_to_last(self) -> None:
        for delay in self.RETRIES:
            await asyncio.sleep(delay)
            address = self._memory.get(LAST)
            if not address or self._tried:
                return
            async with self._lock:
                try:
                    _, devices = await self._state()
                    if address not in devices:
                        return
                    await self._call(devices[address]["path"], DEVICE, "Connect")
                except Exception as exc:  # as in watch()
                    log.info("the last bluetooth speaker is not available: %s", exc)

    async def close(self) -> None:
        if self._bus and self._bus.connected:
            self._bus.disconnect()
