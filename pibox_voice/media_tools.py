"""The player as tools for Hermes: a minimal MCP server (stateless Streamable HTTP, JSON answers).

It lives in this process because only this process may open the sound card. Stateless means
that Hermes does not notice when the voice service restarts.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import random

from aiohttp import web

from .media import MAX_TRACKS, Library
from .player import MediaError, Player, is_url, probe

log = logging.getLogger(__name__)

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
DOWNLOAD_WAIT = 25  # seconds before a download goes on in the background


def tool(tool_name: str, about: str, required: tuple[str, ...] = (), /, **properties) -> dict:
    return {"name": tool_name, "description": about,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


def text(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


TOOLS = [
    tool("radio_search", "Найти интернет-радио по названию или жанру (каталог Radio Browser). Возвращает source для play. "
         "Если по-русски ничего нет, попробуй латиницей.", query=text("название станции или жанр, например jazz"),
         country=text("код страны из двух букв, например RU")),
    tool("music_search", "Найти музыку, концерты и аудиокниги в открытом архиве archive.org. Современных "
         "коммерческих песен там обычно нет. Возвращает source для play и download.", ("query",),
         query=text("исполнитель, произведение или название")),
    tool("library", "Список аудиофайлов на этом устройстве. Имя файла или папки – это source для play.",
         query=text("слова из имени файла; пусто – все")),
    tool("play", "Включить радио, поток, аудиофайл, альбом или папку на динамике. Заменяет то, что играло. "
         "Звук пойдёт сам, когда ты договоришь.", ("sources",),
         sources={"type": "array", "items": {"type": "string"}, "minItems": 1,
                  "description": "по порядку: source из поиска, адрес http(s) или имя из library; «.» – вся папка"},
         shuffle={"type": "boolean", "description": "перемешать"}),
    tool("control", "Управление воспроизведением.", ("action",),
         action=text("действие", enum=["pause", "resume", "stop", "next", "previous", "volume"]),
         volume={"type": "integer", "minimum": 0, "maximum": 100,
                 "description": "для volume: громкость музыки, громкость голоса не меняется"}),
    tool("status", "Что играет сейчас (для радио и текущая песня, если станция её сообщает), очередь, громкость, "
         "загрузки."),
    tool("download", "Скачать аудиофайл или запись archive.org в папку с музыкой. Прямой эфир скачать нельзя.",
         ("source",), source=text("прямой адрес аудиофайла или source из music_search"),
         name=text("имя файла или папки без расширения")),
]


class MediaServer:
    def __init__(self, player: Player, library: Library, key: str) -> None:
        self._player, self._library, self._key = player, library, key
        self._downloads: dict[str, asyncio.Task] = {}
        self._runner: web.AppRunner | None = None

    async def start(self, port: int) -> int:
        app = web.Application()
        app.router.add_post("/mcp", self._handle)  # GET gets 405: no server-sent events here
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        return site._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for task in self._downloads.values():
            task.cancel()
        if self._downloads:
            await asyncio.wait(self._downloads.values())
        if self._runner:
            await self._runner.cleanup()

    # --- MCP ---

    async def _handle(self, request: web.Request) -> web.Response:
        given = request.headers.get("Authorization", "")
        if not self._key or not hmac.compare_digest(given.encode(), f"Bearer {self._key}".encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            message = await request.json()
            method, params = message["method"], message.get("params") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({"jsonrpc": "2.0", "id": None,
                                      "error": {"code": -32700, "message": "bad request"}}, status=400)
        if "id" not in message:
            return web.Response(status=202)
        answer = {"jsonrpc": "2.0", "id": message["id"]}
        match method:
            case "initialize":
                asked = params.get("protocolVersion")
                answer["result"] = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {"name": "pibox", "version": "1.0"}}
            case "ping":
                answer["result"] = {}
            case "tools/list":
                answer["result"] = {"tools": TOOLS}
            case "tools/call":
                answer["result"] = await self._call(params.get("name", ""), params.get("arguments") or {})
            case _:
                answer["error"] = {"code": -32601, "message": f"unknown method {method}"}
        return web.json_response(answer)

    async def _call(self, name: str, arguments: dict) -> dict:
        failed = True
        try:
            if name not in {item["name"] for item in TOOLS}:
                raise MediaError(f"нет инструмента {name}")
            result = await getattr(self, f"tool_{name}")(**arguments)
            failed = False
        except MediaError as exc:
            result = str(exc)
        except TypeError as exc:  # the model invented an argument
            log.warning("%s: %s", name, exc)
            result = f"неверные аргументы: {exc}"
        except Exception as exc:
            log.exception("%s failed", name)
            result = f"внутренняя ошибка: {exc!r}"
        content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return {"content": [{"type": "text", "text": content}], "isError": failed}

    # --- tools ---

    async def tool_radio_search(self, query: str = "", country: str = "") -> list | str:
        return await self._library.find_radio(query, country) or "ничего не найдено"

    async def tool_music_search(self, query: str) -> list | str:
        return await self._library.find_music(query) or "ничего не найдено"

    async def tool_library(self, query: str = "") -> list | str:
        return await asyncio.to_thread(self._library.find_files, query) or "таких файлов нет"

    async def tool_play(self, sources: list[str], shuffle: bool = False) -> dict:
        if isinstance(sources, str):
            sources = [sources]
        stops = self._player.stops
        results = await asyncio.gather(*(self._library.tracks(source) for source in sources[:MAX_TRACKS]),
                                       return_exceptions=True)
        tracks, problems = [], []
        for source, result in zip(sources, results):
            if isinstance(result, MediaError):
                problems.append(f"{source}: {result}")
            elif isinstance(result, BaseException):
                raise result
            else:
                tracks += result
        if not tracks:
            raise MediaError("; ".join(problems) or "нечего играть")
        if stops != self._player.stops:
            raise MediaError("пользователь остановил воспроизведение")
        if shuffle:
            random.shuffle(tracks)
        self._player.play(tracks[:MAX_TRACKS])
        return {"will_play": tracks[0].title, "tracks": len(tracks[:MAX_TRACKS]), "live": tracks[0].live,
                "problems": problems}

    async def tool_control(self, action: str, volume: int | None = None) -> dict | str:
        player = self._player
        match action:
            case "volume":
                if not isinstance(volume, int) or not 0 <= volume <= 100:
                    raise MediaError("нужна громкость от 0 до 100")
                player.volume = volume
                return f"громкость музыки {volume}"
            case "stop":
                player.stop()
                return "выключено"
            case "pause" | "resume" | "next" | "previous" if not player.track:
                raise MediaError("сейчас ничего не включено")
            case "pause":
                player.pause()
            case "resume":
                player.resume()
            case "next" | "previous":
                if not player.skip(1 if action == "next" else -1):
                    raise MediaError("дальше в очереди ничего нет" if action == "next" else "это первая запись")
            case _:
                raise MediaError(f"нет действия {action}")
        return {"track": player.track.title, "paused": player.paused}

    async def tool_status(self) -> dict:
        player, track = self._player, self._player.track
        result: dict = {"volume": player.volume, "state": "ничего не включено"}
        if track:
            result |= {"state": "пауза" if player.paused else "играет", "title": track.title, "live": track.live,
                       "position_seconds": round(player.position), "duration_seconds": track.seconds or None,
                       "number": player.index + 1, "of": len(player.tracks),
                       "next": [item.title for item in player.tracks[player.index + 1:player.index + 6]]}
            if track.live and is_url(track.source):
                try:
                    result["song"] = (await probe(track.source, 8))[1].get("streamtitle", "").strip()
                except MediaError:
                    pass
        if self._downloads:
            result["downloads"] = {source: self._outcome(task) for source, task in self._downloads.items()}
        return result

    async def tool_download(self, source: str, name: str = "") -> dict:
        running = self._downloads.get(source)
        if not running or running.done():
            while len(self._downloads) >= 5:  # remember only the last few
                oldest = next(iter(self._downloads))
                if not self._downloads[oldest].done():
                    raise MediaError("уже идёт много загрузок")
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
