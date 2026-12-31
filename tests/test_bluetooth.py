"""Bluetooth against a fake BlueZ and BlueALSA on a real private D-Bus, and the switch of the sound output."""
import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest
from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import AuthError

from pibox_voice.device.audio import Speaker
from pibox_voice.device.bluetooth import Bluetooth
from pibox_voice.errors import ToolError
from pibox_voice.memory import Memory

pytestmark = pytest.mark.skipif(not shutil.which("dbus-daemon"), reason="needs dbus-daemon")
HERE = Path(__file__).parent
HCI = "/org/bluez/hci0"
BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><listen>unix:path={}</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*"/><allow receive_sender="*"/><allow own="*"/></policy></busconfig>"""


def device_path(address):
    return f"{HCI}/dev_{address.replace(':', '_')}"


class FakeBlueZ:
    """Both services. Devices nearby show up only during a search."""

    def __init__(self):
        self.powered, self.calls, self.known, self.outputs = False, [], {}, []
        self.agent = None
        self.nearby = {
            "AA:00:00:00:00:01": {"Alias": "JBL Go", "Name": "JBL Go", "Class": 0x240414, "RSSI": -70},
            "AA:00:00:00:00:02": {"Alias": "Наушники", "Name": "Наушники", "Icon": "audio-headphones", "RSSI": -40},
            "AA:00:00:00:00:03": {"Alias": "Keyboard K1", "Name": "Keyboard K1", "Icon": "input-keyboard"},
            "AA:00:00:00:00:04": {"Alias": "AA-00-00-00-00-04", "Class": 0x240414}}

    async def start(self):
        self.bus = await MessageBus().connect()
        self.bus.add_message_handler(self.handle)
        await self.bus.request_name("org.bluez")
        await self.bus.request_name("org.bluealsa")

    def member(self, name):
        return [call for call in self.calls if call[0] == name]

    def handle(self, message):
        if message.message_type is not MessageType.METHOD_CALL or message.path == "/org/freedesktop/DBus":
            return None
        if message.member != "GetManagedObjects":
            self.calls.append((message.member, message.path, message.body))
        address = message.path[-17:].replace("_", ":")
        device = self.known.get(address)
        match message.member:
            case "GetManagedObjects" if message.path == "/org/bluealsa":
                return Message.new_method_return(message, "a{oa{sa{sv}}}", [
                    {f"/org/bluealsa/hci0/dev_{item.replace(':', '_')}/a2dpsrc/sink": {} for item in self.outputs}])
            case "GetManagedObjects":
                adapter = {"org.bluez.Adapter1": {"Powered": Variant("b", self.powered)}}
                kinds = {str: "s", int: "n", bool: "b"}
                devices = {device_path(key): {"org.bluez.Device1": {
                    name: Variant("u" if name == "Class" else kinds[type(value)], value)
                    for name, value in ({"Address": key} | item).items()}} for key, item in self.known.items()}
                return Message.new_method_return(message, "a{oa{sa{sv}}}", [{HCI: adapter} | devices])
            case "Set":
                _, name, value = message.body
                if name == "Powered":
                    self.powered = value.value
                else:
                    device[name] = value.value
            case "StartDiscovery":
                self.known |= {key: dict(item) for key, item in self.nearby.items() if key not in self.known}
            case "RegisterAgent":
                self.agent = message.sender
            case "Pair":
                asyncio.ensure_future(self.pair(message, device))
                return True
            case "Connect":
                if address not in self.nearby:
                    return Message.new_error(message, "org.bluez.Error.Failed", "br-connection-page-timeout")
                device["Connected"] = True
                asyncio.get_running_loop().call_later(0.3, self.open_sound, address)
            case "Disconnect":
                self.lose(address)
            case "RemoveDevice":
                self.lose(message.body[0][-17:].replace("_", ":"))
                del self.known[message.body[0][-17:].replace("_", ":")]
        return Message.new_method_return(message)

    def open_sound(self, address):
        if self.known[address].get("Connected") and address not in self.outputs:
            self.outputs.append(address)

    def lose(self, address):
        self.known[address]["Connected"] = False
        if address in self.outputs:
            self.outputs.remove(address)

    async def ask_agent(self, member, signature, *body):
        return await self.bus.call(Message(destination=self.agent, path="/pibox/agent", interface="org.bluez.Agent1",
                                           member=member, signature=signature, body=list(body)))

    async def pair(self, message, device):
        stranger = await self.ask_agent("RequestAuthorization", "o", device_path("AA:00:00:00:00:03"))
        pin = await self.ask_agent("RequestPinCode", "o", message.path)
        confirmed = await self.ask_agent("RequestConfirmation", "ou", message.path, 123456)
        good = (stranger.error_name == "org.bluez.Error.Rejected" and pin.body == ["0000"]
                and confirmed.message_type is MessageType.METHOD_RETURN)
        device["Paired"] = good
        await self.bus.send(Message.new_method_return(message) if good else
                            Message.new_error(message, "org.bluez.Error.AuthenticationFailed", str(pin.body)))


class Bench:
    def __init__(self, folder):
        self.folder = folder
        self.speaker = Speaker("fake", 100)
        self.blue = Bluetooth(self.speaker, Memory(folder / "memory.json"))
        self.radio = FakeBlueZ()

    @property
    def wireless(self):
        return self.speaker._device.startswith("bluealsa:")

    async def until(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timeout"
            await asyncio.sleep(0.01)

    def heard(self):
        """(over Bluetooth, seconds of sound) for each aplay run."""
        result = []
        for path in sorted(self.folder.glob("played-*.raw")):
            samples = np.frombuffer(path.read_bytes(), "<i4")[::2]
            result.append((path.stem.endswith("-bt"), float((abs(samples.astype(np.int64)) > 2**20).sum() / 48000)))
        return result


def scenario(function):
    def test(tmp_path, monkeypatch):
        socket = tmp_path / "bus"
        (tmp_path / "bus.conf").write_text(BUS_CONFIG.format(socket))
        for name in ("DBUS_SYSTEM_BUS_ADDRESS", "DBUS_SESSION_BUS_ADDRESS"):
            monkeypatch.setenv(name, f"unix:path={socket}")
        monkeypatch.setenv("PIBOX_FAKE_AUDIO", str(tmp_path))
        monkeypatch.setenv("PATH", f"{HERE / 'bin'}:{os.environ['PATH']}")
        monkeypatch.setattr("pibox_voice.device.bluetooth.NEW_DEVICE_SECONDS", 1)
        monkeypatch.setattr(Bluetooth, "WATCH_SECONDS", 0.05)
        monkeypatch.setattr(Bluetooth, "RETRIES", (0.2, 0.2))
        daemon = subprocess.Popen(["dbus-daemon", f"--config-file={tmp_path / 'bus.conf'}", "--nofork"])

        async def run():
            bench = Bench(tmp_path)
            await bench.until(socket.exists)
            await bench.radio.start()
            try:
                await function(bench)
            finally:
                await bench.blue.close()
                bench.radio.bus.disconnect()
        try:
            asyncio.run(asyncio.wait_for(run(), 15))
        finally:
            daemon.terminate()
            daemon.wait()
    test.__name__ = function.__name__
    return test


@scenario
async def test_search_pair_connect_and_forget(bench):
    blue, radio = bench.blue, bench.radio
    with pytest.raises(ToolError, match="сначала"):
        await blue.connect(1)
    assert (await blue.devices())["devices"] == [] and radio.powered
    found = await blue.devices(search=True)
    assert [(item["number"], item["name"]) for item in found["devices"]] == [(1, "Наушники"), (2, "JBL Go")]
    assert found["not_supported"] == ["Keyboard K1"] and radio.member("StopDiscovery")
    with pytest.raises(ToolError, match="от 1 до 2"):
        await blue.connect(3)

    radio.known.clear()  # BlueZ forgets unpaired devices soon after the search
    assert (await blue.connect(2))["connected"] == "JBL Go"
    assert radio.known["AA:00:00:00:00:01"]["Trusted"] and radio.member("UnregisterAgent")
    assert bench.speaker._device == "bluealsa:DEV=AA:00:00:00:00:01,PROFILE=a2dp"

    assert (await blue.connect(1))["connected"] == "Наушники"  # one speaker at a time
    assert not radio.known["AA:00:00:00:00:01"]["Connected"] and "00:02" in bench.speaker._device
    listed = (await blue.devices())["devices"]
    assert [(item["name"], item["connected"]) for item in listed] == [("Наушники", True), ("JBL Go", False)]
    assert (await blue.disconnect())["disconnected"] == "Наушники" and not bench.wireless
    with pytest.raises(ToolError, match="ничего не подключено"):
        await blue.disconnect()
    assert (await blue.disconnect(2, forget=True))["forgotten"] == "JBL Go"
    assert "AA:00:00:00:00:01" not in radio.known


@scenario
async def test_connection_errors_are_explained(bench):
    await bench.blue.devices(search=True)
    del bench.radio.nearby["AA:00:00:00:00:02"]
    with pytest.raises(ToolError, match="page-timeout"):
        await bench.blue.connect(1)
    bench.radio.known.clear()
    with pytest.raises(ToolError, match="больше не видно"):
        await bench.blue.connect(1)
    assert not bench.wireless
    await bench.radio.bus.release_name("org.bluez")
    with pytest.raises(ToolError, match="служба Bluetooth"):
        await bench.blue.devices()


@scenario
async def test_the_last_speaker_returns_after_a_restart_and_a_lost_one_is_left(bench):
    await bench.blue.devices(search=True)
    await bench.blue.connect(1)
    bench.radio.lose("AA:00:00:00:00:02")
    after = Bluetooth(bench.speaker, Memory(bench.folder / "memory.json"))
    watching = asyncio.create_task(after.watch())
    await bench.until(lambda: bench.speaker.output == "bluealsa:DEV=AA:00:00:00:00:02,PROFILE=a2dp")
    bench.radio.lose("AA:00:00:00:00:02")
    await bench.until(lambda: not bench.wireless)
    bench.radio.outputs.append("AA:00:00:00:00:02")  # it was switched on again and came back by itself
    bench.radio.known["AA:00:00:00:00:02"]["Connected"] = True
    await bench.until(lambda: bench.wireless)
    await after.disconnect()
    await asyncio.sleep(0.6)
    assert not bench.wireless and after._memory.get("bluetooth") is None
    watching.cancel()
    await after.close()


@scenario
async def test_a_failed_speaker_is_reported_and_not_tried_again_until_it_returns(bench):
    blue, radio, first = bench.blue, bench.radio, "AA:00:00:00:00:02"
    await blue.devices(search=True)
    await blue.connect(1)
    watching = asyncio.create_task(blue.watch())
    assert blue.output == "bluetooth"
    (bench.folder / "link-lost").touch()
    await bench.speaker.play(sound(0.3))
    assert blue.output == "встроенный динамик"
    await asyncio.sleep(0.3)  # several checks: BlueALSA still lists the speaker
    assert not bench.wireless
    radio.lose(first)
    await asyncio.sleep(0.3)
    radio.outputs.append(first)
    await bench.until(lambda: blue.output == "bluetooth")
    watching.cancel()


@scenario
async def test_watching_survives_unexpected_errors(bench):
    outputs = bench.blue.outputs

    async def broken():
        raise AuthError("the bus is restarting")
    bench.blue.outputs = broken
    watching = asyncio.create_task(bench.blue.watch())
    await asyncio.sleep(0.2)
    bench.blue.outputs = outputs
    bench.radio.outputs.append("AA:00:00:00:00:02")
    await bench.until(lambda: bench.wireless)
    assert not watching.done()
    watching.cancel()


def sound(seconds):
    samples = np.sign(np.sin(np.arange(int(seconds * 24000)) * 2 * np.pi * 440 / 24000)) * 16000
    return samples.astype("<i2").tobytes()


@scenario
async def test_sound_moves_between_outputs_without_losing_the_rest(bench):
    playing = asyncio.create_task(bench.speaker.play(sound(3)))
    await asyncio.sleep(0.8)
    bench.speaker.route("bluealsa:DEV=X,PROFILE=a2dp")
    await asyncio.sleep(1)
    (bench.folder / "link-lost").touch()  # aplay dies with an error
    await playing
    heard = bench.heard()
    assert [wireless for wireless, _ in heard] == [False, True, False] and all(part > 0.3 for _, part in heard)
    assert 2.2 < sum(part for _, part in heard) <= 3.05
    assert not bench.wireless


@scenario
async def test_stop_is_final_on_bluetooth_too(bench):
    bench.speaker.route("bluealsa:DEV=X,PROFILE=a2dp")
    playing = asyncio.create_task(bench.speaker.play(sound(3)))
    await asyncio.sleep(0.6)
    bench.speaker.stop()
    await asyncio.wait_for(playing, 0.5)
    assert len(bench.heard()) == 1 and not bench.speaker.busy
