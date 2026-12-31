"""Finding music: internet radio, the Internet Archive, the local folder. And downloading it."""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import aiohttp

from ..errors import ToolError
from .player import Track, is_url, probe
from .stations import Blacklist, Blacklisted

log = logging.getLogger(__name__)

RADIO = ("https://all.api.radio-browser.info", "https://de1.api.radio-browser.info",
         "https://fi1.api.radio-browser.info")
ARCHIVE = "https://archive.org"
AGENT = {"User-Agent": "pi-box/1.0"}
AUDIO = {".mp3", ".ogg", ".oga", ".opus", ".flac", ".wav", ".m4a", ".aac", ".wma"}
MAX_TRACKS = 200
MAX_FILE = 500 * 2**20
NETWORK_ERRORS = (aiohttp.ClientError, TimeoutError)
MIN_FREE = 2**30  # the rest of the system needs room on the card


def words(text: str) -> str:
    """Drop everything that has a meaning in a search query."""
    return " ".join(re.findall(r"\w+", text.lower()))


def number(value: object) -> int:
    """A track number such as '3' or '3/12'."""
    match = re.match(r"\d+", str(value or ""))
    return int(match[0]) if match else 0


def seconds(value: object) -> float:
    """'328.05', '5:28' or '1:05:28'. Unknown is 0: known to be finite."""
    try:
        total = 0.0
        for part in str(value or 0).split(":"):
            total = total * 60 + float(part)
        return total
    except ValueError:
        return 0.0


def safe_name(name: str) -> str:
    return re.sub(r"[^\w .,()-]+", "_", name).strip(" ._")[:100].strip(" .") or "audio"


class Library:
    def __init__(self, folder: Path, http: aiohttp.ClientSession, blacklist: Blacklist) -> None:
        self.folder, self._http, self._blacklist = folder, http, blacklist
        self.radio, self.archive = RADIO, ARCHIVE  # replaced in tests

    # --- search ---

    async def _json(self, url: str, params: dict | None = None):
        try:
            async with self._http.get(url, params=params, headers=AGENT,
                                      timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status != 200:
                    raise ToolError(f"каталог ответил HTTP {response.status}")
                return await response.json(content_type=None)
        except (*NETWORK_ERRORS, ValueError) as exc:  # ValueError: not JSON
            raise ToolError(f"каталог недоступен: {exc!r}") from exc

    async def find_radio(self, query: str, country: str = "", limit: int = 30) -> list[dict]:
        """By name first, then by genre."""
        common = {"limit": str(limit), "hidebroken": "true", "order": "clickcount", "reverse": "true"}
        if country:
            common["countrycode"] = country.upper()
        searches = [{"name": query}, {"tag": query.lower()}] if query else [{}]
        for attempt, server in enumerate(self.radio, 1):
            try:
                found = await asyncio.gather(*(self._json(f"{server}/json/stations/search", common | search)
                                               for search in searches))
                break
            except ToolError:
                if attempt == len(self.radio):
                    raise
        stations = {station["url_resolved"] or station["url"]: station for part in found for station in part}
        return [{"name": station["name"].strip(), "source": url, "tags": station["tags"][:80],
                 "country": station["countrycode"], "kbps": station["bitrate"]}
                for url, station in list(stations.items())[:limit]]

    async def find_music(self, query: str, limit: int = 8) -> list[dict]:
        # Every word in the title or the author: descriptions mention everything.
        text = " AND ".join(f"(title:({word}) OR creator:({word}))" for word in words(query).split())
        if not text:
            raise ToolError("пустой запрос")
        # Items with restricted access can only be borrowed in a browser.
        found = await self._json(f"{self.archive}/advancedsearch.php", {
            "q": f"{text} AND mediatype:audio AND NOT access-restricted-item:true",
            "fl[]": "identifier,title,creator,year", "rows": str(limit), "output": "json"})
        return [{"title": item.get("title", item["identifier"]), "source": "archive:" + item["identifier"],
                 "creator": item.get("creator", ""), "year": item.get("year", "")}
                for item in found["response"]["docs"]]

    def find_files(self, query: str = "", limit: int = 50) -> list[str]:
        wanted = words(query).lower().split()
        names = [str(path.relative_to(self.folder)) for path in self._scan(self.folder)]
        return [name for name in names if all(word in name.lower() for word in wanted)][:limit]

    def _scan(self, folder: Path) -> list[Path]:
        return sorted(path for path in folder.rglob("*")
                      if path.suffix.lower() in AUDIO and path.is_file() and not path.name.startswith("."))

    # --- what the agent asks to play -> tracks ---

    async def tracks(self, source: str) -> list[Track]:
        """What to give to the player. Everything that plays comes from here, so a blacklisted station never does."""
        tracks = await self._find(source)
        station = tracks[0]
        if station.live and (self._blacklist.blocks(station.source, station.title)
                             or self._blacklist.blocks(source, "")):
            raise Blacklisted(station.title)
        return tracks

    async def _find(self, source: str) -> list[Track]:
        source = source.strip()
        if is_url(source):
            url = await self._unwrap(source)
            length, tags = await probe(url)
            title = tags.get("icy-name") or tags.get("title") or unquote(Path(urlsplit(url).path).stem) or url
            return [Track(url, title, length)]
        if source.startswith("archive:"):
            return await self._archive_tracks(source.removeprefix("archive:"))
        return await asyncio.to_thread(self._local_tracks, source)

    async def _unwrap(self, url: str) -> str:
        """Radio sites often link to a small .m3u or .pls file with the address inside. HLS is left to ffmpeg."""
        if not urlsplit(url).path.lower().endswith((".m3u", ".pls")):
            return url
        try:
            async with self._http.get(url, headers=AGENT, timeout=aiohttp.ClientTimeout(total=15)) as response:
                text = (await response.content.read(65536)).decode(errors="replace")
        except NETWORK_ERRORS as exc:
            raise ToolError(f"не удалось открыть плейлист: {exc!r}") from exc
        for line in text.splitlines():
            line = re.sub(r"^File\d+=", "", line.strip())
            if is_url(line):
                return line
        return url

    async def _archive_tracks(self, identifier: str) -> list[Track]:
        if not re.fullmatch(r"[\w.-]+", identifier):
            raise ToolError(f"неверный идентификатор archive.org: {identifier}")
        item = await self._json(f"{self.archive}/metadata/{identifier}")
        files = [file for file in item.get("files", []) if file["name"].lower().endswith(".mp3")]
        # The same recording may be there in several qualities; keep one set.
        for wanted in ({"original"}, {"derivative"}):
            if chosen := [file for file in files if file.get("source") in wanted]:
                files = chosen
                break
        if not files:
            raise ToolError("в этой записи нет mp3")
        files.sort(key=lambda file: (number(file.get("track")), file["name"]))
        base = f"{self.archive}/download/{identifier}/"
        return [Track(base + quote(file["name"]), file.get("title") or Path(file["name"]).stem,
                      seconds(file.get("length"))) for file in files]

    def _inside(self, name: str) -> Path:
        """A path in the music folder; links and '..' must not lead out of it."""
        root = self.folder.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ToolError("файл вне папки с музыкой")
        return path

    def _local_tracks(self, name: str) -> list[Track]:
        path = self._inside(name)
        if path.is_dir():
            files = self._scan(path)
        elif path.is_file():
            files = [path]
        else:
            raise ToolError(f"нет такого файла в папке с музыкой: {name}")
        if not files:
            raise ToolError("в папке нет музыки")
        return [Track(str(file), file.stem, 0.0) for file in files]

    # --- download ---

    async def download(self, source: str, name: str = "") -> list[str]:
        """Save a file or a whole archive.org item. Returns names relative to the music folder."""
        if not is_url(source) and not source.startswith("archive:"):
            raise ToolError("скачать можно только адрес http или archive:")
        tracks = await self._find(source)
        if tracks[0].live:
            raise ToolError("это прямой эфир, у него нет конца: его можно только слушать")
        folder, saved = self.folder, []
        if len(tracks) > 1:
            folder = self._inside(safe_name(name or source.removeprefix("archive:")))
            folder.mkdir(parents=True, exist_ok=True)
        for index, track in enumerate(tracks[:MAX_TRACKS], 1):
            stem = f"{index:02} {track.title}" if len(tracks) > 1 else name or track.title
            saved.append(str((await self._fetch(track.source, folder, stem)).relative_to(self.folder)))
        return saved

    async def _fetch(self, url: str, folder: Path, stem: str) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        suffix = Path(unquote(urlsplit(url).path)).suffix.lower()
        stem = safe_name(stem.removesuffix(suffix) if suffix else stem)
        temp = folder / f".{stem}.part"
        try:
            async with self._http.get(url, headers=AGENT, timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=15, sock_read=60)) as response:
                if response.status != 200:
                    raise ToolError(f"сервер ответил HTTP {response.status}")
                if suffix not in AUDIO:
                    suffix = {"audio/mpeg": ".mp3", "audio/ogg": ".ogg", "audio/flac": ".flac", "audio/mp4": ".m4a",
                              "audio/x-m4a": ".m4a", "audio/aac": ".aac", "audio/wav": ".wav",
                              "audio/x-wav": ".wav"}.get(response.content_type, "")
                if not suffix:
                    raise ToolError(f"это не аудиофайл ({response.content_type})")
                size = 0
                with temp.open("wb") as output:
                    async for chunk in response.content.iter_chunked(2**18):
                        size += len(chunk)
                        if size > MAX_FILE:
                            raise ToolError("файл больше 500 МБ")
                        if shutil.disk_usage(folder).free < MIN_FREE:
                            raise ToolError("на карте осталось меньше 1 ГБ")
                        await asyncio.to_thread(output.write, chunk)
            await probe(str(temp.resolve()))
            target = folder / (stem + suffix)
            copy = 2
            while target.exists():
                target = folder / f"{stem} ({copy}){suffix}"
                copy += 1
            temp.rename(target)
            return target
        except NETWORK_ERRORS as exc:
            raise ToolError(f"скачивание прервалось: {exc!r}") from exc
        except OSError as exc:
            raise ToolError(f"не удалось записать файл: {exc.strerror or exc}") from exc
        finally:
            temp.unlink(missing_ok=True)
