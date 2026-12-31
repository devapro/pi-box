"""The two volumes that can be changed by voice, remembered across restarts."""
from __future__ import annotations

from ..device.audio import Speaker
from ..errors import ToolError
from ..memory import Memory
from .player import Player

QUIETEST = 10  # below that the assistant could not be heard to turn it up again


class Volume:
    def __init__(self, speaker: Speaker, player: Player | None, memory: Memory) -> None:
        self._memory = memory
        self._owners = {"all": speaker} | ({"music": player} if player else {})
        self._configured = {name: owner.volume for name, owner in self._owners.items()}  # from .env
        for name, owner in self._owners.items():
            owner.volume = memory.get(f"volume_{name}", self._configured[name])

    @property
    def levels(self) -> dict[str, int]:
        return {name: owner.volume for name, owner in self._owners.items()}

    def change(self, target: str, level: int | None = None, change: int | None = None) -> None:
        for value in (level, change):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
                raise ToolError("громкость – это целое число")
        value = (self._owners[target].volume if level is None else level) + (change or 0)
        value = max(QUIETEST if target == "all" else 0, min(100, value))
        self._owners[target].volume = value
        self._memory.set(f"volume_{target}", value, self._configured[target])
