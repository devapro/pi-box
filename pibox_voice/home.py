"""Smart home devices through Tuya's cloud: the end-user API, one key from the owner's account.

https://github.com/tuya/tuya-openclaw-skills describes it. What may be controlled is decided here and not in
the prompt: a web page the agent reads could tell it to open the garage.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

import aiohttp

from .errors import CONNECTION_ERRORS, ToolError

log = logging.getLogger(__name__)

# Tuya category codes: https://developer.tuya.com/en/docs/iot/standarddescription?id=K9i5ql6waswzq
SAFE = frozenset((
    "dj dd fwd dc xdd gyd tyndj dsd hcdd hxd mbd tgkg tgq "  # lights and dimmers
    "kg tdq cz pc "  # switches, sockets, power strips
    "kt ktkzq cs jsq kj fs fsd fskg ks xfj ntq xxj wk wkf cwjwq "  # climate and air
    "cl clkg jdcljqr sd ds tyy bzyd").split())  # curtains, robot vacuum, TV, projector, white noise
SENSORS = frozenset("co2bj cobj hps hjjcy jqbj jwbj ldcg mcs pir pm2.5 rqbj sj sos wsdcg ylcg ywbj zd zndb znsb".split())
NEVER = frozenset((
    "ms jtmspro jtmsbh gyms hotelms photolock videolock ms_category mk bxx "  # locks, access control, safes
    "mal dgnbj sgbj sp dghsxj cdsxj").split())  # alarms and cameras

POWER = (r"switch_led", r"switch", r"switch(_led)?_\d+", r"power_go", r"fan_switch|switch_fan", r"power")
BRIGHTNESS = (r"bright_value_v2", r"bright_value", r"bright_value_\d+")
WHITE = (r"temp_value_v2", r"temp_value")
TEMPERATURE = (r"temp_set",)
COVER = (r"control", r"control_\d+")

CACHE_SECONDS = 60
CONFIRM_SECONDS = 120
CONFIRM_WORDS = {"подтверждаю", "confirm"}
REFUSAL_WORDS = {"не", "not", "no", "never", "cannot", "t"}  # "t" is left of "don't" and "can't"
MAX_DEVICES = 20
GAP = 0.5  # between commands, as Tuya advises


@dataclass(frozen=True)
class Property:
    """One value of a device. Numbers travel as integers: real value = raw / 10 ** scale."""
    code: str
    name: str
    kind: str  # bool, enum, value; others can only be read
    writable: bool
    low: float = 0
    high: float = 0
    step: float = 1
    scale: int = 0
    unit: str = ""
    options: tuple[str, ...] = ()

    def real(self, raw):
        if self.kind != "value" or isinstance(raw, bool) or not isinstance(raw, int | float) or not self.scale:
            return raw
        return round(raw / 10 ** self.scale, self.scale)

    def percent(self, raw: float) -> int:
        return round((raw - self.low) * 100 / (self.high - self.low)) if self.high > self.low else 0

    def nearest(self, raw: float) -> int:
        """A raw value the device accepts."""
        raw = self.low + round((raw - self.low) / self.step) * self.step
        return round(min(max(raw, self.low), self.high))

    @property
    def allowed(self) -> str | list[str]:
        if self.kind == "value":
            return f"{self.real(self.low):g}…{self.real(self.high):g} {self.unit}".strip()
        return list(self.options) if self.kind == "enum" else "true, false"

    def parse(self, text: str) -> bool | int | str:
        if self.kind == "bool" and text.lower() in ("true", "false", "on", "off", "1", "0"):
            return text.lower() in ("true", "on", "1")
        if self.kind == "enum" and text in self.options:
            return text
        if self.kind == "value":
            raw = decimal(text) * 10 ** self.scale
            if self.low <= raw <= self.high:
                return self.nearest(raw)
        raise ToolError(f"{self.code}: недопустимое значение {text}, можно: {self.allowed}")


def decimal(text: str) -> float:
    try:
        value = float(text.replace(",", ".").rstrip("%° "))
    except ValueError:
        value = float("nan")
    if not abs(value) < 1e9:  # also false for NaN
        raise ToolError(f"нужно число, а не «{text}»")
    return value


def parse_model(text: str) -> dict[str, Property]:
    result = {}
    for service in json.loads(text).get("services") or []:
        for item in service.get("properties") or []:
            try:
                spec = item["typeSpec"]
                result[item["code"]] = Property(
                    item["code"], item.get("name") or "", spec["type"], "w" in item.get("accessMode", ""),
                    float(spec.get("min") or 0), float(spec.get("max") or 0), float(spec.get("step") or 1) or 1,
                    int(spec.get("scale") or 0), spec.get("unit") or "", tuple(map(str, spec.get("range") or ())))
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                log.debug("skipped a property: %r", exc)
    return result


def find(properties: dict[str, Property], patterns: tuple[str, ...], kind: str) -> list[Property]:
    """Writable properties for the first pattern that has any: a double switch has two."""
    for pattern in patterns:
        found = [item for code, item in properties.items()
                 if item.writable and item.kind == kind and re.fullmatch(pattern, code)]
        if found:
            return found
    return []


def changes(properties: dict[str, Property], now: dict, action: str, value: str, change: float | None,
            code: str) -> dict:
    """Translate an action into the device's own property codes and raw values."""
    match action:
        case "on" | "off":
            return {item.code: action == "on" for item in find(properties, POWER, "bool")}
        case "open" | "close" | "stop":
            return {item.code: action for item in find(properties, COVER, "enum") if action in item.options}
        case "set":
            item = properties.get(code)
            if not item or not item.writable or item.kind not in ("bool", "enum", "value") or "reset" in code:
                raise ToolError(f"свойство {code or '(не указано)'} изменить нельзя, список есть в home_state")
            return {code: item.parse(value)}
        case "brightness" | "color_temperature" | "temperature":
            if not value and change is None:
                raise ToolError("нужно value или change")
        case _:
            raise ToolError(f"нет действия {action}")
    result = {}
    for item in find(properties, {"brightness": BRIGHTNESS, "color_temperature": WHITE}.get(action, TEMPERATURE),
                     "value"):
        if value and action == "temperature":
            result[item.code] = item.parse(value)
            continue
        unit = 10 ** item.scale if action == "temperature" else (item.high - item.low) / 100
        if value:
            wanted = item.low + min(max(decimal(value), 0), 100) * unit
        elif isinstance(now.get(item.code), int | float):
            wanted = now[item.code] + change * unit
        else:
            raise ToolError("текущее значение неизвестно, нужно value")
        result[item.code] = item.nearest(wanted)
    if result and action != "temperature":  # a lamp that is off or shows a colour would ignore it
        result |= {item.code: True for item in find(properties, POWER, "bool") if not now.get(item.code)}
        mode = properties.get("work_mode")
        if mode and mode.writable and "white" in mode.options and now.get("work_mode") != "white":
            result["work_mode"] = "white"
    return result


class Home:
    """`heard` returns the number of the user's last phrase and its text."""

    def __init__(self, http: aiohttp.ClientSession, url: str, key: str, allowed: str,
                 heard: Callable[[], tuple[int, str]]) -> None:
        self._http, self._url, self._heard = http, url.rstrip("/"), heard
        self._headers = {"Authorization": f"Bearer {key}"}
        self._allowed = {name.strip().casefold() for name in allowed.split(",") if name.strip()}
        self._devices: dict[str, dict] = {}
        self._loaded = float("-inf")
        self._models: dict[str, dict[str, Property]] = {}
        self._pending: dict[tuple, tuple[int, float]] = {}
        self.settle = 1.0  # seconds a device gets to report its new state

    # --- the cloud ---

    async def _request(self, method: str, path: str, body: dict | None = None):
        for attempt in range(2):
            try:
                async with self._http.request(method, f"{self._url}/v1.0/end-user/{path}", json=body,
                                              headers=self._headers, allow_redirects=False,
                                              timeout=aiohttp.ClientTimeout(total=10)) as response:
                    status, pause = response.status, response.headers.get("Retry-After", "")
                    try:
                        answer = await response.json(content_type=None)
                    except ValueError:
                        answer = None
            except CONNECTION_ERRORS as exc:
                log.warning("Tuya %s: %r", path, exc)
                raise ToolError("нет связи с облаком Tuya") from exc
            if not isinstance(answer, dict):
                answer = {}
            if answer.get("success") and status < 400:
                return answer.get("result")
            code = str(answer.get("code") or status)
            if attempt or not (code in ("429", "500") or status == 429 or status >= 500):
                break
            await asyncio.sleep(min(int(pause), 5) if pause.isdigit() else 1)
        log.warning("Tuya %s: HTTP %d, code %s, %s", path, status, code, str(answer.get("msg"))[:200])
        if code in ("1010", "10010") or status == 401:
            raise ToolError("Tuya не приняла ключ: он истёк или неверный. Владельцу нужно обновить TUYA_API_KEY в .env")
        if code == "429" or status == 429:
            raise ToolError("Tuya временно ограничила число запросов, попробуйте позже")
        raise ToolError(f"ошибка Tuya {code}: {str(answer.get('msg'))[:200]}")

    async def _load(self, max_age: float) -> None:
        if time.monotonic() - self._loaded < max_age:
            return
        everything, homes = await asyncio.gather(self._request("GET", "devices/all"), self._request("GET", "homes/all"))
        found = {item["device_id"]: item for item in (everything or {}).get("devices") or []}
        homes = (homes or {}).get("homes") or []

        async def details(home: dict) -> None:
            rooms, devices = await asyncio.gather(self._request("GET", f"homes/{home['home_id']}/rooms"),
                                                  self._request("GET", f"homes/{home['home_id']}/devices"))
            names = {str(room["room_id"]): room["name"] for room in (rooms or {}).get("rooms") or []}
            for item in (devices or {}).get("devices") or []:
                place = {"room": names.get(str(item.get("room_id")), "")}
                if len(homes) > 1:
                    place["home"] = home.get("name", "")
                found[item["device_id"]] = found.get(item["device_id"], {}) | item | place

        await asyncio.gather(*map(details, homes))
        self._devices, self._loaded = found, time.monotonic()

    async def _known(self, ids: list[str]) -> list[str]:
        ids = list(dict.fromkeys([ids] if isinstance(ids, str) else ids))
        if not ids or len(ids) > MAX_DEVICES:
            raise ToolError(f"нужно от 1 до {MAX_DEVICES} устройств")
        await self._load(float("inf") if all(item in self._devices for item in ids) else 0)
        if unknown := [item for item in ids if item not in self._devices]:
            raise ToolError(f"нет устройств с id {', '.join(map(str, unknown))}, список даёт home_devices")
        return ids

    async def _detail(self, device: str) -> dict:
        detail = await self._request("GET", f"devices/{device}/detail")
        if not detail:
            raise ToolError("устройство не найдено или к нему нет доступа")
        return detail

    async def _model(self, device: str) -> dict[str, Property]:
        if device not in self._models:
            try:
                self._models[device] = parse_model((await self._request("GET", f"devices/{device}/model"))["model"])
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise ToolError("Tuya не описывает возможности этого устройства") from exc
        return self._models[device]

    # --- what may be controlled ---

    def _permitted(self, device: str, *names: str) -> bool:
        return not self._allowed.isdisjoint({device.casefold(), *(name.strip().casefold() for name in names)})

    def limits(self, item: dict) -> str:
        """Why the device cannot be controlled freely, or an empty string."""
        category = item.get("category") or ""
        if category in NEVER:
            return "управлять голосом запрещено"
        if category in SENSORS:
            return "только показания"
        if category in SAFE:
            return ""
        if self._permitted(item["device_id"], item.get("name") or ""):
            return "нужно подтверждение"
        return "управление выключено: владелец может добавить название в TUYA_ALLOW_RISKY в .env"

    def _confirm(self, request: tuple) -> None:
        """Only the user's own next phrase counts, so the agent cannot confirm for them."""
        turn, phrase = self._heard()
        asked, when = self._pending.pop(request, (None, 0.0))
        if asked is not None and turn == asked + 1 and time.monotonic() - when < CONFIRM_SECONDS:
            words = re.findall(r"\w+", phrase.casefold())
            if CONFIRM_WORDS & set(words) and not REFUSAL_WORDS & set(words):
                return
        self._pending[request] = turn, time.monotonic()
        raise ToolError("НЕ выполнено, нужно подтверждение. Назови пользователю устройство и действие и попроси сказать "
                        "«подтверждаю», а если он говорит не по-русски – английское confirm. После его ответа повтори этот же вызов")

    # --- tools ---

    async def devices(self) -> list[dict]:
        await self._load(CACHE_SECONDS)
        result = []
        for device, item in self._devices.items():
            row = {"id": device, "name": item.get("name", ""), "room": item.get("room", ""), "home": item.get("home", ""),
                   "type": item.get("category_name", ""), "control": self.limits(item)}
            result.append({key: value for key, value in row.items() if value}
                          | ({} if item.get("online") else {"online": False}))
        return result

    async def state(self, devices: list[str]) -> list[dict]:
        return await self._each(await self._known(devices), self._state, 0)

    async def control(self, devices: list[str], action: str, value: str = "", change: float | None = None,
                      code: str = "") -> list[dict]:
        async def one(device: str) -> dict:
            return await self._control(device, action, value, change, code)
        return await self._each(await self._known(devices), one, GAP)

    async def _each(self, ids: list[str], work, gap: float) -> list[dict]:
        async def one(place: int, device: str) -> dict:
            await asyncio.sleep(place * gap)
            try:
                return {"device": self._devices[device].get("name", "")} | await work(device)
            except ToolError as exc:
                return {"device": self._devices[device].get("name", ""), "error": str(exc)}
        results = await asyncio.gather(*(one(place, device) for place, device in enumerate(ids)))
        if all("error" in item for item in results):
            raise ToolError("; ".join(f"{item['device']}: {item['error']}" for item in results))
        return results

    async def _state(self, device: str) -> dict:
        detail, model = await asyncio.gather(self._detail(device), self._model(device))
        now, result = detail.get("properties") or {}, {"online": bool(detail.get("online"))}
        for title, patterns in (("brightness_percent", BRIGHTNESS), ("color_temperature_percent", WHITE)):
            for item in find(model, patterns, "value")[:1]:
                if isinstance(now.get(item.code), int | float):
                    result[title] = item.percent(now[item.code])
        result["properties"] = rows = {}
        for item in model.values():
            if item.kind not in ("bool", "enum", "value"):
                continue
            row = {"name": item.name, "value": item.real(now.get(item.code))}
            if item.writable:
                row["allowed"] = item.allowed
            elif item.unit:
                row["unit"] = item.unit
            rows[item.code] = row
        return result

    async def _control(self, device: str, action: str, value: str, change: float | None, code: str) -> dict:
        detail, model = await asyncio.gather(self._detail(device), self._model(device))
        limits = self.limits(self._devices[device] | {"category": detail.get("category")})
        if limits and limits != "нужно подтверждение":
            raise ToolError(limits)
        if not detail.get("online"):
            raise ToolError("не в сети, проверьте питание и связь")
        now = detail.get("properties") or {}
        wanted = changes(model, now, action, value, change, code)
        if not wanted:
            able = ", ".join(item.code for item in model.values() if item.writable)
            raise ToolError(f"не умеет {action}. Через set доступны: {able or 'ничего'}")
        if limits:
            self._confirm((device, action, value, change, code))
        await self._request("POST", f"devices/{device}/shadow/properties/issue", {"properties": json.dumps(wanted)})
        done = False
        for _ in range(2):  # success above means "accepted", so look at the device
            await asyncio.sleep(self.settle)
            now = (await self._detail(device)).get("properties") or {}
            if done := all(now.get(key) == sent for key, sent in wanted.items()):
                break
        return {"result": "выполнено" if done else "команда отправлена, но устройство ещё не сообщило новое состояние",
                "set": {key: model[key].real(sent) for key, sent in wanted.items()}}
