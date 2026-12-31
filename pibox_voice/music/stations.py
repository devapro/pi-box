"""Radio stations the user likes and those they never want to hear. A number is a place in the list."""
from __future__ import annotations

import re

from ..errors import ToolError
from ..memory import Memory
from .player import is_url

MAX_STATIONS = 50


def plain(text: str) -> str:
    """Only the words, with spaces around: 'Jazz-FM!' -> ' jazz fm '."""
    return f" {' '.join(re.findall(r'\w+', text.casefold()))} "


class Blacklisted(ToolError):
    def __init__(self, name: str) -> None:
        super().__init__(f"{name}: станция в чёрном списке пользователя")


class Stations:
    key = title = ""

    def __init__(self, memory: Memory) -> None:
        self._memory = memory
        self._items: list[dict] = list(memory.get(self.key) or [])  # {"name", "source"}

    def list(self) -> list[dict]:
        return [{"number": number, "name": item["name"]} for number, item in enumerate(self._items, 1)]

    def _add(self, source: str, name: str) -> dict:
        name = " ".join(name.split())[:80]
        if plain(name).isspace():
            raise ToolError("нужно название")
        new = {"name": name, "source": source}
        for place, known in enumerate(self._items):
            if known["source"] == source and (source or plain(known["name"]) == plain(name)):
                self._items[place] = new  # a new name for the same station
                break
        else:
            if len(self._items) >= MAX_STATIONS:
                raise ToolError(f"{self.title} уже {MAX_STATIONS} записей, сначала нужно что-то убрать")
            self._items.append(new)
        return self._save({"saved": name, "number": self._items.index(new) + 1})

    def remove(self, wanted: str) -> dict:
        item = self.find(wanted)
        self._items.remove(item)
        return self._save({"removed": item["name"], "stations": self.list()})

    def find(self, wanted: str) -> dict:
        """By number or by name, whole or in part."""
        wanted = wanted.strip().casefold()
        if not self._items:
            raise ToolError(f"{self.title} пока ничего нет")
        if wanted.isdecimal() and 1 <= int(wanted) <= len(self._items):
            return self._items[int(wanted) - 1]
        exact = [item for item in self._items if item["name"].casefold() == wanted]
        found = exact or [item for item in self._items if wanted and wanted in item["name"].casefold()]
        if len(found) == 1:
            return found[0]
        names = ", ".join(f"{item['number']} – {item['name']}" for item in self.list())
        raise ToolError(f"{'подходит несколько записей' if found else 'такой записи нет'}. Есть {self.title}: {names}")

    def _save(self, result: dict) -> dict:
        if not self._memory.set(self.key, self._items):
            result["problem"] = "не удалось записать на карту, после перезапуска изменение пропадёт"
        return result


class Favorites(Stations):
    key, title = "favorites", "в избранном"

    def add(self, source: str, name: str) -> dict:
        if not is_url(source):
            raise ToolError("нужен адрес станции")
        return self._add(source, name)

    def drop(self, blacklist: Blacklist) -> list[str]:
        """Remove everything that is blacklisted now; return the names."""
        dropped = [item for item in self._items if blacklist.blocks(item["source"], item["name"])]
        if dropped:
            self._items = [item for item in self._items if item not in dropped]
            self._save({})
        return [item["name"] for item in dropped]


class Blacklist(Stations):
    """An entry with a source is one station, an entry without it is a word in names and genres."""
    key, title = "radio_blacklist", "в чёрном списке"

    def add_station(self, source: str, name: str) -> dict:
        if not is_url(source):
            raise ToolError("нужен адрес станции")
        return self._add(source, name)

    def add_word(self, word: str) -> dict:
        if len(plain(word)) < 5:  # three letters: a shorter word would hide half of the catalog
            raise ToolError("слово слишком короткое")
        return self._add("", word)

    def blocks(self, source: str, name: str, tags: str = "") -> bool:
        for item in self._items:
            if item["source"]:  # the catalog has the same station at several addresses
                if item["source"] == source or plain(item["name"]) == plain(name):
                    return True
            elif plain(item["name"]) in plain(name) or plain(item["name"]) in plain(tags):
                return True
        return False
