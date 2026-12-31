"""Smart home tools against a fake Tuya cloud that answers as its documentation shows."""
import asyncio
import json

import aiohttp
import pytest
from aiohttp import web

from pibox_voice.errors import ToolError
from pibox_voice.home import NEVER, SAFE, SENSORS, Home
from pibox_voice.tools.server import HOME_TOOLS, TOOLS, ToolServer

KEY = "sk-EUtest"


def prop(code, kind, mode="rw", **spec):
    return {"code": code, "name": code, "accessMode": mode, "typeSpec": {"type": kind} | spec}


LAMP = [prop("switch_led", "bool"), prop("work_mode", "enum", range=["white", "colour"]),
        prop("bright_value", "value", min=10, max=1000, step=1, scale=0),
        prop("temp_value", "value", min=0, max=1000, step=1, scale=0), prop("colour_data", "string", maxlen=255)]
DEVICES = {
    "lamp": ("dj", "Люстра", "1", LAMP, {"switch_led": False, "work_mode": "colour", "bright_value": 505,
                                        "temp_value": 0, "colour_data": "00"}),
    "double": ("kg", "Выключатель", "1", [prop("switch_1", "bool"), prop("switch_2", "bool")],
               {"switch_1": True, "switch_2": False}),
    "ac": ("kt", "Кондиционер", "2", [
        prop("switch", "bool"), prop("temp_set", "value", min=160, max=300, step=5, scale=1, unit="℃"),
        prop("mode", "enum", range=["cold", "hot"]), prop("factory_reset", "bool")],
        {"switch": True, "temp_set": 220, "mode": "cold"}),
    "curtain": ("cl", "Шторы", "2", [prop("control", "enum", range=["open", "stop", "close"])], {"control": "stop"}),
    "sensor": ("wsdcg", "Датчик", "2", [prop("va_temperature", "value", "ro", min=-200, max=600, step=1, scale=1,
                                            unit="℃")], {"va_temperature": 235}),
    "heater": ("qn", "Обогреватель", "2", [prop("switch", "bool")], {"switch": False}),
    "garage": ("ckmkzq", "Ворота", "", [prop("switch_1", "bool")], {"switch_1": False}),
    "lock": ("ms", "Замок", "", [prop("switch", "bool")], {"switch": False}),
}


class Cloud:
    def __init__(self):
        self.now = {name: dict(item[4]) for name, item in DEVICES.items()}
        self.sent, self.calls, self.offline, self.deaf, self.failures = [], [], set(), False, []

    async def handle(self, request):
        path = request.path.removeprefix("/v1.0/end-user/")
        self.calls.append(path)
        if request.headers.get("Authorization") != f"Bearer {KEY}":
            return web.json_response({"success": False, "code": 1010, "msg": "token invalid"})
        if self.failures:
            status, body = self.failures.pop(0)
            return web.json_response(body, status=status, headers={"Retry-After": "0"})
        return web.json_response({"success": True, "t": 1, "result": self.result(path, await request.text())})

    def result(self, path, body):
        def row(name):
            return {"device_id": name, "category": DEVICES[name][0], "category_name": DEVICES[name][0],
                    "name": DEVICES[name][1], "online": name not in self.offline}
        match path.split("/"):
            case ["devices", "all"]:
                return {"devices": [row(name) for name in DEVICES], "total": len(DEVICES)}
            case ["homes", "all"]:
                return {"homes": [{"home_id": "7", "name": "Дом", "role": "owner"}]}
            case ["homes", "7", "rooms"]:
                return {"rooms": [{"room_id": "1", "name": "Кухня"}, {"room_id": "2", "name": "Спальня"}]}
            case ["homes", "7", "devices"]:  # the garage is shared with the user and is in no home
                return {"devices": [row(name) | ({"room_id": DEVICES[name][2]} if DEVICES[name][2] else {})
                                    for name in DEVICES if name != "garage"]}
            case ["devices", name, "detail"]:
                return row(name) | {"properties": dict(self.now[name])}
            case ["devices", name, "model"]:
                return {"model": json.dumps({"modelId": "1", "services": [{"code": "", "properties": DEVICES[name][3]}]})}
            case ["devices", name, "shadow", "properties", "issue"]:
                wanted = json.loads(json.loads(body)["properties"])
                self.sent.append((name, wanted))
                if not self.deaf:
                    self.now[name] |= wanted
                return {}
        raise AssertionError(path)


def scenario(function):
    def test():
        async def run():
            cloud, app = Cloud(), web.Application()
            app.router.add_route("*", "/{path:.*}", cloud.handle)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
            async with aiohttp.ClientSession() as http:
                cloud.said = (1, "")
                home = Home(http, url, KEY, " обогреватель ,garage", lambda: cloud.said)
                home.settle = 0
                await function(cloud, home)
            await runner.cleanup()
        asyncio.run(asyncio.wait_for(run(), 10))
    test.__name__ = function.__name__
    return test


@scenario
async def test_list_has_rooms_and_limits(cloud, home):
    rows = {row["id"]: row for row in await home.devices()}
    assert rows["lamp"] == {"id": "lamp", "name": "Люстра", "room": "Кухня", "type": "dj"}
    assert "запрещено" in rows["lock"]["control"] and "показания" in rows["sensor"]["control"]
    assert rows["garage"]["control"] == rows["heater"]["control"] == "нужно подтверждение"
    calls = len(cloud.calls)
    await home.devices()
    assert len(cloud.calls) == calls


@scenario
async def test_actions_become_codes_of_the_device(cloud, home):
    for device, action, options, sent in (
            ("lamp", "on", {}, {"switch_led": True}),
            ("double", "off", {}, {"switch_1": False, "switch_2": False}),
            ("double", "set", {"code": "switch_2", "value": "true"}, {"switch_2": True}),
            ("lamp", "brightness", {"value": "50%"}, {"bright_value": 505, "work_mode": "white"}),
            ("lamp", "brightness", {"change": 20}, {"bright_value": 703}),
            ("lamp", "brightness", {"change": 100}, {"bright_value": 1000}),
            ("lamp", "color_temperature", {"value": "100"}, {"temp_value": 1000}),
            ("ac", "temperature", {"value": "24,5"}, {"temp_set": 245}),
            ("ac", "temperature", {"change": -2}, {"temp_set": 225}),
            ("ac", "set", {"code": "mode", "value": "hot"}, {"mode": "hot"}),
            ("curtain", "open", {}, {"control": "open"})):
        [result] = await home.control([device], action, **options)
        assert result["result"] == "выполнено" and cloud.sent[-1] == (device, sent), (device, action)


@scenario
async def test_brightness_turns_the_lamp_on(cloud, home):
    await home.control(["lamp"], "brightness", "0")
    assert cloud.sent == [("lamp", {"bright_value": 10, "switch_led": True, "work_mode": "white"})]


@scenario
async def test_state_shows_real_values(cloud, home):
    sensor, lamp = await home.state(["sensor", "lamp"])
    assert sensor["properties"]["va_temperature"] == {"name": "va_temperature", "value": 23.5, "unit": "℃"}
    assert lamp["brightness_percent"] == 50 and "colour_data" not in lamp["properties"]
    [ac] = await home.state(["ac"])
    assert ac["properties"]["temp_set"]["allowed"] == "16…30 ℃" and ac["properties"]["temp_set"]["value"] == 22


@scenario
async def test_nothing_is_sent_for_bad_requests(cloud, home):
    cloud.offline = {"curtain"}
    for device, action, options, problem in (
            ("lock", "on", {}, "запрещено"), ("sensor", "on", {}, "показания"), ("curtain", "open", {}, "не в сети"),
            ("nobody", "on", {}, "нет устройств"), ("../homes", "on", {}, "нет устройств"),
            ("ac", "temperature", {"value": "50"}, "16…30"), ("ac", "temperature", {"value": "nan"}, "число"),
            ("ac", "temperature", {}, "value или change"), ("ac", "open", {}, "не умеет"),
            ("ac", "set", {"code": "factory_reset", "value": "true"}, "нельзя"),
            ("ac", "set", {"code": "mode", "value": "boil"}, "cold")):
        with pytest.raises(ToolError, match=problem):
            await home.control([device], action, **options)
    assert not cloud.sent


@scenario
async def test_risky_devices_wait_for_the_users_own_word(cloud, home):
    async def attempt(turn, phrase, action="on"):
        cloud.said = (turn, phrase)
        try:
            await home.control(["heater"], action)
        except ToolError as exc:
            assert "НЕ выполнено" in str(exc)
        return len(cloud.sent)
    assert await attempt(1, "Включи обогреватель, подтверждаю") == 0
    assert await attempt(1, "Включи обогреватель, подтверждаю") == 0  # the agent repeats the call by itself
    assert await attempt(2, "Не подтверждаю") == 0
    assert await attempt(3, "Да") == 0
    assert await attempt(4, "Подтверждаю", "off") == 0  # another action
    assert await attempt(5, "Подтверждаю") == 0  # the request for "on" is two phrases old
    assert await attempt(6, "Подтверждаю!") == 1
    assert await attempt(6, "Подтверждаю!") == 1  # once
    for turn, refusal in enumerate(("Turn it on", "I don't confirm", "I can’t confirm that", "Do not confirm"), 7):
        assert await attempt(turn, refusal) == 1
    assert await attempt(11, "Confirm.") == 2


@scenario
async def test_risky_device_that_is_not_listed(cloud, home):
    home._allowed.clear()
    with pytest.raises(ToolError, match="TUYA_ALLOW_RISKY"):
        await home.control(["heater"], "on")
    assert not cloud.sent


@scenario
async def test_several_devices_report_separately(cloud, home):
    cloud.offline, cloud.deaf = {"double"}, True
    lamp, double = await home.control(["lamp", "double", "lamp"], "on")
    assert "ещё не сообщило" in lamp["result"] and "не в сети" in double["error"]


@scenario
async def test_cloud_failures(cloud, home):
    cloud.failures = [(429, {}), (502, {})]
    assert len(await home.devices()) == len(DEVICES)  # each was retried
    home._loaded = float("-inf")
    cloud.failures = [(200, {"success": False, "code": 1108, "msg": "uri path invalid"})]
    with pytest.raises(ToolError, match="1108"):
        await home.devices()
    home._headers = {}
    with pytest.raises(ToolError, match="TUYA_API_KEY"):
        await home.devices()
    home._url = "http://127.0.0.1:1"
    with pytest.raises(ToolError, match="нет связи"):
        await home.devices()


@scenario
async def test_tools_are_offered_only_with_a_key(cloud, home):
    without, server = (ToolServer(*[None] * 8, "k", item) for item in (None, home))
    assert without._tools == TOOLS and server._tools == TOOLS + HOME_TOOLS
    answer = await server._call("home_control", {"devices": ["ac"], "action": "temperature", "value": 21})
    assert not answer["isError"] and cloud.sent == [("ac", {"temp_set": 210})]
    assert "Люстра" in (await server._call("home_devices", {}))["content"][0]["text"]
    assert "23.5" in (await server._call("home_state", {"devices": ["sensor"]}))["content"][0]["text"]
    assert (await without._call("home_devices", {}))["isError"]


def test_categories_do_not_overlap():
    assert not (SAFE & NEVER or SAFE & SENSORS or NEVER & SENSORS)
