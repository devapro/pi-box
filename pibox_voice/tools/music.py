"""Radio, music and downloads as tools, and the status of all that sounds."""
from __future__ import annotations

import asyncio
import random
from dataclasses import replace

from ..device.bluetooth import Bluetooth
from ..errors import ToolError
from ..music.media import MAX_TRACKS, Library
from ..music.player import Player, Track, is_url, probe
from ..music.stations import Blacklist, Blacklisted, Favorites
from ..music.volume import Volume
from .base import ToolGroup, text, tool

MAX_FOUND = 8
DOWNLOAD_WAIT = 25  # seconds before a download goes on in the background


class MusicTools(ToolGroup):
    prompt = (
        "Музыку, радио и аудиофайлы ищи, включай и скачивай только инструментами pibox; сам звук начнётся после "
        "ответа, поэтому говори о нём одной короткой фразой."
    )

    def __init__(self, player: Player, library: Library, favorites: Favorites, blacklist: Blacklist,
                 volume: Volume, bluetooth: Bluetooth) -> None:
        self._player, self._library = player, library
        self._favorites, self._blacklist = favorites, blacklist
        self._volume, self._bluetooth = volume, bluetooth  # only for status
        self._downloads: dict[str, asyncio.Task] = {}

    async def close(self) -> None:
        for task in self._downloads.values():
            task.cancel()
        if self._downloads:
            await asyncio.wait(self._downloads.values())

    @tool("Найти интернет-радио по названию или жанру (каталог Radio Browser). Возвращает source для play. "
          "Если по-русски ничего нет, попробуй латиницей.", query=text("название станции или жанр, например jazz"),
          country=text("код страны из двух букв, например RU"))
    async def radio_search(self, query: str = "", country: str = "") -> list | str:
        found = await self._library.find_radio(query, country, 30)
        allowed = [item for item in found if not self._blacklist.blocks(item["source"], item["name"], item["tags"])]
        return allowed[:MAX_FOUND] or (
            "всё найденное в чёрном списке пользователя" if found else "ничего не найдено")

    @tool("Избранные радиостанции пользователя. Список читай с номерами.", ("action",),
          action=text("list – показать; play – включить; add – сохранить станцию, которая играет сейчас, или source из "
                      "radio_search; remove – убрать", enum=["list", "play", "add", "remove"]),
          station=text("номер или название из избранного; для play и remove"),
          source=text("для add: source из radio_search; пусто – то, что играет сейчас"),
          name=text("для add: короткое название станции, понятное на слух"))
    async def favorites(self, action: str, station: str = "", source: str = "", name: str = "") -> dict | str:
        match action:
            case "list":
                return {"stations": self._favorites.list()} if self._favorites.list() else "в избранном пока ничего нет"
            case "play":
                chosen, stops = self._favorites.find(str(station)), self._player.stops
                [track, *_] = await self._library.tracks(chosen["source"])
                self._start([replace(track, title=chosen["name"])], stops)
                return {"will_play": chosen["name"]}
            case "add":
                source, name = self._station(source, name)
                if self._blacklist.blocks(source, name):
                    raise ToolError("эта станция в чёрном списке")
                return self._favorites.add(source, name)
            case "remove":
                return self._favorites.remove(str(station))
        raise ToolError(f"нет действия {action}")

    @tool("Чёрный список радио: эти станции не находятся поиском и не включаются. Убирай из него, "
          "только если пользователь сам попросил.", ("action",),
          action=text("list – показать; add – исключить станцию, которая играет сейчас, или source из radio_search, "
                      "или word; remove – вернуть", enum=["list", "add", "remove"]),
          word=text("для add: исключить все станции с этим словом в названии или жанре. Жанры в каталоге обычно "
                    "по-английски, поэтому жанр добавляй двумя вызовами, например шансон и chanson"),
          source=text("для add: source из radio_search; пусто – то, что играет сейчас"),
          name=text("для add с source: название станции из radio_search"),
          station=text("для remove: номер или название из списка"))
    async def radio_blacklist(self, action: str, word: str = "", source: str = "", name: str = "",
                              station: str = "") -> dict | str:
        match action:
            case "list":
                return {"stations": self._blacklist.list()} if self._blacklist.list() else "чёрный список пуст"
            case "add":
                result = (self._blacklist.add_word(word) if word
                          else self._blacklist.add_station(*self._station(source, name)))
                if dropped := self._favorites.drop(self._blacklist):
                    result["removed_from_favorites"] = dropped
                track = self._player.track
                if track and track.live and self._blacklist.blocks(track.source, track.title):
                    self._player.stop()
                    result["stopped"] = track.title
                self._player.drop(lambda item: item.live and self._blacklist.blocks(item.source, item.title))
                return result
            case "remove":
                return self._blacklist.remove(str(station))
        raise ToolError(f"нет действия {action}")

    def _station(self, source: str, name: str) -> tuple[str, str]:
        """The given station or, without a source, the one that is playing."""
        if source:
            return source, name
        track = self._player.track
        if not track or not track.live:
            raise ToolError("сейчас не играет радио: включи станцию или найди её через radio_search")
        return track.source, name or track.title

    @tool("Найти музыку, концерты и аудиокниги в открытом архиве archive.org. Современных "
          "коммерческих песен там обычно нет. Возвращает source для play и download.", ("query",),
          query=text("исполнитель, произведение или название"))
    async def music_search(self, query: str) -> list | str:
        return await self._library.find_music(query) or "ничего не найдено"

    @tool("Список аудиофайлов на этом устройстве. Имя файла или папки – это source для play.",
          query=text("слова из имени файла; пусто – все"))
    async def library(self, query: str = "") -> list | str:
        return await asyncio.to_thread(self._library.find_files, query) or "таких файлов нет"

    @tool("Включить радио, поток, аудиофайл, альбом или папку на динамике. Заменяет то, что играло. "
          "Звук пойдёт сам, когда ты договоришь.", ("sources",),
          sources={"type": "array", "items": {"type": "string"}, "minItems": 1,
                   "description": "по порядку: source из поиска, адрес http(s) или имя из library; «.» – вся папка"},
          shuffle={"type": "boolean", "description": "перемешать"})
    async def play(self, sources: list[str], shuffle: bool = False) -> dict:
        if isinstance(sources, str):
            sources = [sources]
        stops = self._player.stops
        results = await asyncio.gather(*(self._library.tracks(source) for source in sources[:MAX_TRACKS]),
                                       return_exceptions=True)
        tracks, problems = [], []
        for source, result in zip(sources, results):
            if isinstance(result, Blacklisted):
                problems.append(str(result))
            elif isinstance(result, ToolError):
                problems.append(f"{source}: {result}")
            elif isinstance(result, BaseException):
                raise result
            else:
                tracks += result
        if not tracks:
            raise ToolError("; ".join(problems) or "нечего играть")
        if shuffle:
            random.shuffle(tracks)
        self._start(tracks[:MAX_TRACKS], stops)
        return {"will_play": tracks[0].title, "tracks": len(tracks[:MAX_TRACKS]), "live": tracks[0].live,
                "problems": problems}

    def _start(self, tracks: list[Track], stops: int) -> None:
        if stops != self._player.stops:
            raise ToolError("пользователь остановил воспроизведение")
        self._player.play(tracks)

    @tool("Управление воспроизведением.", ("action",),
          action=text("действие", enum=["pause", "resume", "stop", "next", "previous"]))
    async def control(self, action: str) -> dict | str:
        player = self._player
        match action:
            case "stop":
                player.stop()
                return "выключено"
            case "pause" | "resume" | "next" | "previous" if not player.track:
                raise ToolError("сейчас ничего не включено")
            case "pause":
                player.pause()
            case "resume":
                player.resume()
            case "next" | "previous":
                if not player.skip(1 if action == "next" else -1):
                    raise ToolError("дальше в очереди ничего нет" if action == "next" else "это первая запись")
            case _:
                raise ToolError(f"нет действия {action}")
        return {"track": player.track.title, "paused": player.paused}

    @tool("Что играет сейчас (для радио и текущая песня, если станция её сообщает), очередь, громкость, "
          "загрузки.")
    async def status(self) -> dict:
        player, track = self._player, self._player.track
        result: dict = {"volume": self._volume.levels, "output": self._bluetooth.output, "state": "ничего не включено"}
        if track:
            result |= {"state": "пауза" if player.paused else "играет", "title": track.title, "live": track.live,
                       "position_seconds": round(player.position), "duration_seconds": track.seconds or None,
                       "number": player.index + 1, "of": len(player.tracks),
                       "next": [item.title for item in player.tracks[player.index + 1:player.index + 6]]}
            if track.live and is_url(track.source):
                try:
                    result["song"] = (await probe(track.source, 8))[1].get("streamtitle", "").strip()
                except ToolError:
                    pass
        if self._downloads:
            result["downloads"] = {source: self._outcome(task) for source, task in self._downloads.items()}
        return result

    @tool("Скачать аудиофайл или запись archive.org в папку с музыкой. Прямой эфир скачать нельзя.",
          ("source",), source=text("прямой адрес аудиофайла или source из music_search"),
          name=text("имя файла или папки без расширения"))
    async def download(self, source: str, name: str = "") -> dict:
        running = self._downloads.get(source)
        if not running or running.done():
            while len(self._downloads) >= 5:  # remember only the last few
                oldest = next(iter(self._downloads))
                if not self._downloads[oldest].done():
                    raise ToolError("уже идёт много загрузок")
                del self._downloads[oldest]
            running = self._downloads[source] = asyncio.create_task(self._library.download(source, name))
        await asyncio.wait([running], timeout=DOWNLOAD_WAIT)
        if running.done():
            return {"saved": running.result()}
        return {"state": "ещё скачивается, результат будет в status"}

    @staticmethod
    def _outcome(task: asyncio.Task) -> str | list[str]:
        if not task.done():
            return "скачивается"
        if task.cancelled():
            return "отменено"
        return f"ошибка: {task.exception()}" if task.exception() else task.result()
