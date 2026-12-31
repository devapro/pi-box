"""The smart home as tools. Offered only with TUYA_API_KEY."""
from __future__ import annotations

from ..home import MAX_DEVICES, Home
from .base import ToolGroup, text, tool

IDS = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_DEVICES,
       "description": "id из home_devices"}


class HomeTools(ToolGroup):
    prompt = (
        "Умным домом управляй только инструментами home_devices, home_state и home_control, id устройств не произноси. "
        "О сделанном говори одной короткой фразой и только по результату инструмента."
    )

    def __init__(self, home: Home) -> None:
        self._home = home

    @tool("Устройства умного дома: id, название, комната, тип. Вызови перед управлением, если id ещё "
          "не знаешь. Если подходит несколько и непонятно, какое нужно, переспроси.")
    async def home_devices(self) -> list | str:
        return await self._home.devices() or "в аккаунте Tuya нет устройств"

    @tool("Состояние устройств умного дома, показания датчиков и свойства, которые можно менять.",
          ("devices",), devices=IDS)
    async def home_state(self, devices: list[str]) -> list:
        return await self._home.state(devices)

    @tool("Управлять устройствами умного дома. Одно действие сразу для всех указанных устройств.",
          ("devices", "action"), devices=IDS,
          action=text("on, off – включить, выключить; brightness, color_temperature – яркость и белый оттенок (0 – "
                      "тёплый, 100 – холодный) в процентах; temperature – температура в градусах; open, close, stop – "
                      "шторы; set – любое другое свойство из home_state: режим, скорость, отдельная клавиша",
                      enum=["on", "off", "brightness", "color_temperature", "temperature", "open", "close", "stop",
                            "set"]),
          value=text("новое значение для brightness, color_temperature, temperature и set"),
          change={"type": "number",
                  "description": "вместо value: на сколько изменить, например -2 градуса; «поярче» – 20"},
          property=text("код свойства для set, например mode"))
    async def home_control(self, devices: list[str], action: str, value: str = "", change: float | None = None,
                           property: str = "") -> list:
        return await self._home.control(devices, action, "" if value is None else str(value), change, property)
