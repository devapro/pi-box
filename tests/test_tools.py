"""Player, music library and MCP tools. Real: ffmpeg, HTTP, the speaker pipeline. Fake: aplay and the catalogs."""
import asyncio
import base64
import contextlib
import inspect
import os
import shutil
import subprocess
import time
import wave
from pathlib import Path

import aiohttp
import numpy as np
import pytest
from aiohttp import web

from pibox_voice.agent.hermes import NO_TOOLS, UNTRUSTED, HermesClient
from pibox_voice.config import Config
from pibox_voice.device.audio import Speaker
from pibox_voice.device.bluetooth import Bluetooth
from pibox_voice.device.camera import Camera
from pibox_voice.errors import ToolError
from pibox_voice.music.media import Library, safe_name, seconds
from pibox_voice.memory import Memory
from pibox_voice.music.player import Player, Track, probe
from pibox_voice.music.stations import MAX_STATIONS, Blacklist, Favorites
from pibox_voice.tools.base import ToolGroup, text, tool
from pibox_voice.tools.device import DeviceTools
from pibox_voice.tools.home import HomeTools
from pibox_voice.tools.music import MusicTools
from pibox_voice.tools.server import ToolServer
from pibox_voice.tools.timers import TimerTools
from pibox_voice.music.volume import Volume

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
HERE = Path(__file__).parent
KEY = "test-key"


def write_wav(path: Path, length: float, frequency: int = 440) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = np.sin(np.arange(int(length * 24000)) * 2 * np.pi * frequency / 24000) * 16000
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 24000, 0, "NONE", ""))
        output.writeframes(samples.astype("<i2").tobytes())
    return path


class Web:
    """Radio Browser, archive.org, a live stream and files on one local server."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.listeners, self.searches, self.drop = folder, 0, [], False
        self.down, self.ready = False, asyncio.Event()  # files answer 503; /live answers only when ready
        self.ready.set()
        self.mp3 = folder / "tone.mp3"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-i", write_wav(folder / "tone.wav", 3), "-b:a", "64k",
                        self.mp3], check=True)

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/live", self.live)
        app.router.add_get("/json/stations/search", self.stations)
        app.router.add_get("/advancedsearch.php", self.items)
        app.router.add_get("/metadata/{id}", self.metadata)
        for path in ("/tone.mp3", "/download/{id}/{name}"):
            app.router.add_get(path, self.file)
        app.router.add_get("/list.pls", self.playlist)
        app.router.add_get("/page.html", self.page)
        app.router.add_get("/evil.m3u8", self.evil)
        return app

    async def file(self, request):
        if self.down:
            raise web.HTTPServiceUnavailable
        return web.FileResponse(self.mp3)

    async def playlist(self, request):
        return web.Response(text=f"[playlist]\nFile1=http://{request.host}/live\n")

    async def page(self, request):
        return web.Response(text="<html>", content_type="text/html")

    async def evil(self, request):
        return web.Response(content_type="application/vnd.apple.mpegurl", text="#EXTM3U\n#EXT-X-TARGETDURATION:3\n"
                            f"#EXTINF:3,\nfile://{self.folder}/tone.wav\n#EXT-X-ENDLIST\n")

    async def live(self, request):
        self.listeners += 1
        await self.ready.wait()
        response = web.StreamResponse(headers={"Content-Type": "audio/mpeg", "icy-name": "Тест FM"})
        await response.prepare(request)
        data = self.mp3.read_bytes()
        with contextlib.suppress(ConnectionError):
            while not self.drop:
                await response.write(data)
                await asyncio.sleep(0.05)
        return response

    async def stations(self, request):
        self.searches.append(dict(request.query))
        if "tag" in request.query:
            return web.json_response([])
        return web.json_response([{"name": " Тест FM ", "url": "", "url_resolved": f"http://{request.host}/live",
                                   "tags": "jazz", "countrycode": "RU", "bitrate": 64}])

    async def items(self, request):
        self.searches.append(dict(request.query))
        return web.json_response({"response": {"docs": [{"identifier": "album-1", "title": "Альбом"}]}})

    async def metadata(self, request):
        def file(name, source, track):
            return {"name": name, "source": source, "track": track, "length": "0:03", "title": f"Песня {track}"}
        return web.json_response({"files": [
            file("b.mp3", "original", "2/2"), file("a.mp3", "original", "10"), file("c d.mp3", "original", "1"),
            file("b_64kb.mp3", "derivative", "2"), {"name": "cover.jpg", "source": "original"}]})


class Bench:
    def __init__(self, folder: Path) -> None:
        self.folder, self.music = folder, folder / "music"
        self.music.mkdir()
        self.web = Web(folder)

    @contextlib.asynccontextmanager
    async def running(self):
        runner = web.AppRunner(self.web.app(), shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        self.speaker = Speaker("fake", 100)
        self.player = Player(self.speaker, 100)
        memory = Memory(self.folder / "memory.json")
        self.bluetooth, self.shots = Bluetooth(self.speaker, memory), []
        async with aiohttp.ClientSession() as self.http:
            blacklist = Blacklist(memory)
            self.library = Library(self.music, self.http, blacklist)
            self.library.radio, self.library.archive = (self.url,), self.url
            volume = Volume(self.speaker, self.player, memory)
            server = ToolServer(KEY, [
                MusicTools(self.player, self.library, Favorites(memory), blacklist, volume, self.bluetooth),
                DeviceTools(volume, self.bluetooth, Camera(180), self.shots.append)])
            self.mcp = f"http://127.0.0.1:{await server.start(0)}/mcp"
            try:
                yield self
            finally:
                await server.close()
                await self.player.close()
                await self.bluetooth.close()
        await runner.cleanup()

    async def rpc(self, method: str, key: str = KEY, **params) -> dict:
        async with self.http.post(self.mcp, headers={"Authorization": f"Bearer {key}"}, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params}) as response:
            return await response.json() | {"status": response.status}

    async def call(self, tool: str, error: bool = False, **arguments) -> str:
        result = (await self.rpc("tools/call", name=tool, arguments=arguments))["result"]
        assert result["isError"] is error, result
        return result["content"][0]["text"]

    async def until(self, condition, timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "timeout"
            await asyncio.sleep(0.01)

    def heard(self) -> list[float]:
        """Seconds of sound for each aplay run."""
        result = []
        for path in sorted(self.folder.glob("played-*.raw")):
            data = path.read_bytes()
            samples = np.frombuffer(data[:len(data) // 8 * 8], "<i4")[::2]
            # a sine is near zero for a moment in every period: count 10 ms blocks instead of samples
            blocks = np.abs(samples[:len(samples) // 480 * 480].reshape(-1, 480).astype(np.int64)).max(axis=1)
            result.append(float((blocks > 2**20).sum() / 100))
        return result

    def peak(self) -> int:
        data = sorted(self.folder.glob("played-*.raw"))[-1].read_bytes()
        return int(np.abs(np.frombuffer(data[-48000 // 960 * 960 * 8:], "<i4").astype(np.int64)).max())


def scenario(function):
    def test(tmp_path, monkeypatch):
        monkeypatch.setenv("PIBOX_FAKE_AUDIO", str(tmp_path))
        monkeypatch.setenv("PATH", f"{HERE / 'bin'}:{os.environ['PATH']}")

        async def run():
            async with Bench(tmp_path).running() as bench:
                await function(bench)
        asyncio.run(asyncio.wait_for(run(), 15))
    test.__name__ = function.__name__
    return test


@scenario
async def test_files_play_one_after_another_and_the_queue_ends(bench):
    tracks = [Track(str(write_wav(bench.folder / f"{n}.wav", 0.5)), str(n), 0.5) for n in range(2)]
    bench.player.play([tracks[0], Track(str(bench.folder / "missing.wav"), "x", 1.0), tracks[1]])
    await bench.until(lambda: not bench.player.track)
    assert bench.heard() == [pytest.approx(0.5, abs=0.05)] * 2


def web_and_local(bench, seconds=3.0) -> list[Track]:
    return [Track(bench.url + "/tone.mp3", "web", seconds),
            Track(str(write_wav(bench.folder / "local.wav", 0.5)), "local", 0.5)]


@scenario
async def test_a_track_goes_on_after_an_outage(bench):
    bench.player.play(web_and_local(bench))
    await bench.until(lambda: bench.player.position > 1.5)
    bench.player.hold()
    bench.web.down, position = True, bench.player.position
    bench.player.release()
    await asyncio.sleep(0.7)
    assert bench.player.index == 0 and bench.player.position == position
    bench.web.down = False
    await bench.until(lambda: not bench.player.track)
    first, second, local = bench.heard()
    assert first + second == pytest.approx(3, abs=0.5) and local == pytest.approx(0.5, abs=0.05)


@scenario
async def test_a_long_outage_pauses_the_queue(bench):
    bench.player.RETRIES = 2
    bench.web.down = True
    tracks = web_and_local(bench)
    bench.player.play(tracks)
    await bench.until(lambda: bench.player.paused)
    assert bench.player.tracks == tracks and bench.player.index == 0 and not bench.heard()
    bench.web.down = False
    bench.player.resume()
    await bench.until(lambda: not bench.player.track)
    assert bench.heard() == [pytest.approx(3, abs=0.2), pytest.approx(0.5, abs=0.05)]


@scenario
async def test_a_missing_file_on_the_network_is_skipped(bench):
    missing = [Track(bench.url + path, path, 3.0) for path in ("/nothing.mp3", "/page.html")]
    bench.player.play([*missing, web_and_local(bench)[1]])
    await bench.until(lambda: not bench.player.track, 5)
    assert bench.heard() == [pytest.approx(0.5, abs=0.05)]


@scenario
async def test_a_lost_connection_is_not_the_end_of_the_track(bench):
    """Real ffmpeg needs 11 s to give up in the middle of a file; it exits with 0 then."""
    fake = bench.folder / "bin" / "ffmpeg"
    fake.parent.mkdir()
    fake.write_text(f"""#!/bin/sh
echo "$*" >> {bench.folder}/calls
head -c 192000 /dev/zero
echo "Input/output error" >&2
""")
    fake.chmod(0o755)
    os.environ["PATH"] = f"{fake.parent}:{os.environ['PATH']}"  # restored by scenario()
    bench.player.play(web_and_local(bench, 60.0))
    await bench.until(lambda: len((bench.folder / "calls").read_text().splitlines()) == 2
                      if (bench.folder / "calls").exists() else False)
    assert bench.player.index == 0
    assert "-ss 2.0" in (bench.folder / "calls").read_text().splitlines()[1]


@scenario
async def test_a_broken_output_pauses_the_queue(bench):
    (bench.folder / "amp-broken").touch()
    tracks = web_and_local(bench)[::-1]
    bench.player.play(tracks)
    await bench.until(lambda: bench.player.paused)
    assert bench.player.tracks == tracks and bench.player.index == 0
    (bench.folder / "amp-broken").unlink()
    bench.player.resume()
    await bench.until(lambda: not bench.player.track)


@scenario
async def test_a_conversation_interrupts_and_the_file_goes_on_from_the_same_place(bench):
    bench.player.play([Track(str(write_wav(bench.folder / "long.wav", 4)), "long", 4.0)])
    await bench.until(lambda: bench.player.position > 1.5)
    bench.player.hold()
    started = time.monotonic()
    await Speaker.play(bench.player._speaker, b"\0\0" * 240)  # the card is free for speech at once
    assert time.monotonic() - started < 0.7
    assert len(bench.heard()) == 2 and bench.player.active
    bench.player.release()
    await bench.until(lambda: not bench.player.track)
    first, _, second = bench.heard()
    assert first > 1 and first + second == pytest.approx(4, abs=0.5)


@scenario
async def test_live_stream_is_probed_resumed_and_reconnected(bench):
    length, tags = await probe(bench.url + "/live")
    assert length is None and tags["icy-name"] == "Тест FM"
    assert "Тест FM" in await bench.call("play", sources=[bench.url + "/list.pls"])
    await bench.until(lambda: bench.player.position > 0.5)
    connections = bench.web.listeners
    bench.player.hold()
    bench.player.release()
    await bench.until(lambda: bench.web.listeners > connections)
    bench.web.drop = True  # the station closes the connection
    await asyncio.sleep(0.3)
    bench.web.drop = False
    connections = bench.web.listeners
    await bench.until(lambda: bench.web.listeners > connections, 20)
    assert bench.player.active


@scenario
async def test_volume_changes_while_playing(bench):
    bench.player.play([Track(str(write_wav(bench.folder / "long.wav", 20)), "long", 20.0)])
    await bench.until(lambda: bench.player.position > 1.2)
    loud = bench.peak()
    assert await bench.call("volume", target="music", level=50) == '{"all": 100, "music": 50}'
    await asyncio.sleep(1.8)
    assert bench.peak() == pytest.approx(loud / 4, rel=0.1)
    assert await bench.call("volume", change=-50) == '{"all": 50, "music": 50}'
    await asyncio.sleep(1.8)
    assert bench.peak() == pytest.approx(loud / 16, rel=0.1)
    assert '"all": 10,' in await bench.call("volume", level=0)  # it must stay audible
    assert await bench.call("volume") == '{"all": 10, "music": 50}'
    await bench.call("volume", error=True, level="громко")


def test_volume_is_remembered_until_the_setting_changes(tmp_path):
    def start(configured):
        speaker = Speaker("fake", configured)
        return speaker, Volume(speaker, None, Memory(tmp_path / "memory.json"))
    speaker, volume = start(70)
    volume.change("all", change=15)
    assert speaker.volume == 85 and start(70)[0].volume == 85
    assert start(40)[0].volume == 40
    (tmp_path / "memory.json").write_text("{broken")
    assert start(70)[0].volume == 70


@scenario
async def test_photo(bench):
    result = (await bench.rpc("tools/call", name="look", arguments={"detailed": True}))["result"]
    text, image = result["content"]
    assert not result["isError"] and image["type"] == "image" and image["mimeType"] == "image/jpeg"
    photo = base64.b64decode(image["data"])
    assert photo.startswith(b"\xff\xd8")
    for option in (b"--rotation 180", b"--width 1536 --height 864", b"--autofocus-on-capture"):
        assert option in photo
    assert bench.shots == [True, False]


@scenario
async def test_photo_without_a_camera(bench):
    os.environ["PIBOX_FAKE_CAMERA"] = "none"
    try:
        assert "камера не найдена" in await bench.call("look", error=True)
    finally:
        del os.environ["PIBOX_FAKE_CAMERA"]
    assert bench.shots == [True, False]


@scenario
async def test_queue_control(bench):
    for name in ("a/1.wav", "a/2.wav", "b.wav"):
        write_wav(bench.music / name, 5)
    assert "сейчас ничего" in await bench.call("control", error=True, action="next")
    assert await bench.call("library", query="A 2") == '["a/2.wav"]'
    assert '"tracks": 3' in await bench.call("play", sources=["a", "b.wav"])
    assert '"2"' in await bench.call("control", action="next")
    assert '"paused": true' in await bench.call("control", action="pause")
    assert not bench.player.active and "пауза" in await bench.call("status")
    bench.player.hold()
    bench.player.release()
    assert bench.player._task is None  # a conversation does not end the pause
    await bench.call("control", action="resume")
    assert bench.player.active
    await bench.call("control", action="next")
    assert "ничего нет" in await bench.call("control", error=True, action="next")
    await bench.call("control", action="stop")
    assert not bench.player.track


@scenario
async def test_stop_wins_over_a_request_that_is_still_loading(bench):
    bench.web.ready.clear()
    request = asyncio.create_task(bench.call("play", error=True, sources=[bench.url + "/live"]))
    await bench.until(lambda: bench.web.listeners)
    bench.player.stop()
    bench.web.ready.set()
    assert "остановил" in await request and not bench.player.track


@scenario
async def test_search(bench):
    assert '"Тест FM"' in await bench.call("radio_search", query="Jazz", country="ru")
    assert [item.get("name") or item["tag"] for item in bench.web.searches] == ["Jazz", "jazz"]
    assert bench.web.searches[0]["countrycode"] == "RU"
    assert "archive:album-1" in await bench.call("music_search", query='шопен") OR (x:"')
    assert bench.web.searches[-1]["q"].startswith(
        "(title:(шопен) OR creator:(шопен)) AND (title:(or) OR creator:(or)) AND (title:(x)")


@scenario
async def test_favorite_station_from_what_is_playing(bench):
    assert "не играет радио" in await bench.call("favorites", error=True, action="add")
    assert "ничего нет" in await bench.call("favorites", error=True, action="play", station="1")
    await bench.call("play", sources=[bench.url + "/live"])
    assert await bench.call("favorites", action="add") == '{"saved": "Тест FM", "number": 1}'
    await bench.call("control", action="stop")
    assert await bench.call("favorites", action="add", source=bench.url + "/live", name="Джаз") \
        == '{"saved": "Джаз", "number": 1}'  # the same station gets a new name
    assert await bench.call("favorites", action="play", station="джаз") == '{"will_play": "Джаз"}'
    assert bench.player.track.title == "Джаз" and bench.player.track.live
    await bench.until(lambda: bench.player.position > 0.3)
    assert "нужен адрес" in await bench.call("favorites", error=True, action="add", source="/etc/passwd", name="x")


def test_favorites_are_kept_and_found(tmp_path):
    path = tmp_path / "memory.json"
    favorites = Favorites(Memory(path))
    for name in ("Радио Джаз", "Маяк", "Джаз FM"):
        favorites.add(f"http://radio/{name}", name)
    favorites = Favorites(Memory(path))  # after a restart
    assert favorites.find("2")["name"] == favorites.find("маяк")["name"] == "Маяк"
    with pytest.raises(ToolError, match="несколько.*3 – Джаз FM"):
        favorites.find("джаз")
    for wanted in ("0", "4", "", "рок"):
        with pytest.raises(ToolError, match="такой записи нет"):
            favorites.find(wanted)
    assert favorites.remove("1")["stations"][0] == {"number": 1, "name": "Маяк"}
    assert [item["name"] for item in Favorites(Memory(path)).list()] == ["Маяк", "Джаз FM"]
    for number in range(MAX_STATIONS - 2):
        favorites.add(f"http://radio/{number}", str(number))
    with pytest.raises(ToolError, match="уже"):
        favorites.add("http://radio/more", "more")
    path.with_suffix(".tmp").mkdir()  # the card refuses to write
    assert "problem" in favorites.remove("Маяк")


@scenario
async def test_blacklisted_station_disappears(bench):
    await bench.call("play", sources=[bench.url + "/live"])
    await bench.call("favorites", action="add")
    answer = await bench.call("radio_blacklist", action="add")
    assert '"removed_from_favorites": ["Тест FM"]' in answer and '"stopped": "Тест FM"' in answer
    assert not bench.player.track and "ничего нет" in await bench.call("favorites", action="list")
    assert "чёрном списке" in await bench.call("radio_search", query="jazz")
    for source in ("/live", "/list.pls"):
        assert "чёрном списке" in await bench.call("play", error=True, sources=[bench.url + source])
    assert "чёрном списке" in await bench.call("favorites", error=True, action="add", source=bench.url + "/live",
                                               name="Другое имя")
    assert not bench.player.track
    await bench.call("radio_blacklist", action="remove", station="1")
    assert "Тест FM" in await bench.call("radio_search", query="jazz")
    assert "stopped" not in await bench.call("radio_blacklist", action="add", word="Jazz")  # a genre from the catalog
    assert "чёрном списке" in await bench.call("radio_search", query="fm")
    write_wav(bench.music / "Jazz.wav", 1)
    await bench.call("play", sources=["Jazz.wav"])  # the list is about radio, not about own files


@scenario
async def test_a_queued_station_is_dropped_when_it_is_blacklisted(bench):
    bad, one, two = Track("http://a/1", "Шансон FM"), Track("http://b/2", "Маяк"), Track("/m/Шансон.mp3", "Шансон", 9.0)
    bench.player.hold()  # nothing has to sound here
    bench.player.play([bad, one, bad, two])
    bench.player.skip(1)
    assert "stopped" not in await bench.call("radio_blacklist", action="add", word="шансон")
    assert bench.player.tracks == [one, two] and bench.player.track == one


@scenario
async def test_a_favorite_that_leads_to_a_blacklisted_station_does_not_play(bench):
    await bench.call("favorites", action="add", source=bench.url + "/list.pls", name="Джаз")
    await bench.call("radio_blacklist", action="add", source=bench.url + "/live", name="Тест")
    assert "чёрном списке" in await bench.call("favorites", error=True, action="play", station="1")
    assert not bench.player.track


def test_what_the_blacklist_blocks(tmp_path):
    blacklist = Blacklist(Memory(tmp_path / "memory.json"))
    blacklist.add_station("http://a/1", "Радио Маяк")
    blacklist.add_word("Шансон")
    blacklist.add_word("шансон")
    blacklist = Blacklist(Memory(tmp_path / "memory.json"))
    assert len(blacklist.list()) == 2
    for blocked in (("http://a/1", "x"), ("http://b/2", "РАДИО-МАЯК"), ("http://c", "Русский шансон 24"),
                    ("http://d", "Хиты", "pop,шансон")):
        assert blacklist.blocks(*blocked), blocked
    for allowed in (("http://e", "Маяк Вести"), ("http://f", "Шансонье"), ("http://g", "", "")):
        assert not blacklist.blocks(*allowed), allowed
    for word in ("", "fm", "!!!"):
        with pytest.raises(ToolError):
            blacklist.add_word(word)


@scenario
async def test_archive_item_becomes_an_ordered_queue(bench):
    tracks = await bench.library.tracks("archive:album-1")
    assert [track.title for track in tracks] == ["Песня 1", "Песня 2/2", "Песня 10"]
    assert tracks[0].source.endswith("/download/album-1/c%20d.mp3") and tracks[0].seconds == 3


@scenario
async def test_download(bench):
    assert await bench.call("download", source=bench.url + "/tone.mp3", name="../../Моя песня.mp3") \
        == '{"saved": ["Моя песня.mp3"]}'
    assert "Моя песня (2).mp3" in await bench.call("download", source=bench.url + "/tone.mp3", name="Моя песня")
    assert "album-1/01 Песня 1.mp3" in await bench.call("download", source="archive:album-1")
    assert len(bench.library.find_files()) == 5
    assert "прямой эфир" in await bench.call("download", error=True, source=bench.url + "/live")
    for bad in ("/page.html", "/nothing.mp3"):
        await bench.call("download", error=True, source=bench.url + bad)
    assert not list(bench.music.rglob("*.part"))


@scenario
async def test_nothing_outside_the_music_folder(bench):
    write_wav(bench.folder / "secret.wav", 1)
    (bench.music / "link.wav").symlink_to(bench.folder / "secret.wav")
    for source in ("../secret.wav", str(bench.folder / "secret.wav"), "link.wav"):
        with pytest.raises(ToolError, match="вне папки"):
            await bench.library.tracks(source)
    with pytest.raises(ToolError):  # a remote playlist that points to a local file
        await probe(bench.url + "/evil.m3u8")


@scenario
async def test_mcp_protocol(bench):
    assert (await bench.rpc("tools/list", key="wrong"))["status"] == 401
    result = (await bench.rpc("initialize", protocolVersion="2025-06-18"))["result"]
    assert result["protocolVersion"] == "2025-06-18" and "tools" in result["capabilities"]
    assert (await bench.rpc("server/discover"))["error"]["code"] == -32601
    names = [tool["name"] for tool in (await bench.rpc("tools/list"))["result"]["tools"]]
    assert names == ["radio_search", "favorites", "radio_blacklist", "music_search", "library", "play", "control",
                     "status", "download", "volume", "bluetooth", "look"]
    assert "неверные аргументы" in await bench.call("play", error=True, nonsense=1)
    await bench.call("nonsense", error=True)


def test_names_and_durations():
    assert safe_name("../a/b:c?.mp3") == "a_b_c_.mp3" and safe_name("///") == "audio"
    assert [seconds(value) for value in ("328.05", "5:28", "1:00:01", None, "?")] == [328.05, 328, 3601, 0, 0]


# --- the contract of a group ---

class Lights(ToolGroup):
    """The smallest group: what tools/<new>.py has to contain."""
    prompt = "Свет включай инструментом light."

    def __init__(self):
        self.closed = False

    @tool("Включить свет.", ("room",), room=text("комната"), level={"type": "integer", "description": "яркость"})
    async def light(self, room: str, level: int = 100) -> dict:
        if room == "нигде":
            raise ToolError("нет такой комнаты")
        return {"on": room, "level": level + 0}  # a level that is not a number is a TypeError in here

    async def close(self):
        self.closed = True


class Broken(ToolGroup):
    async def close(self):
        raise RuntimeError("stuck")


def answer(server, name, **arguments):
    result = asyncio.run(server._call(name, arguments))
    return result["isError"], result["content"][0]["text"]


def test_a_new_group_needs_nothing_else():
    server = ToolServer(KEY, [Lights()])
    assert answer(server, "light", room="кухня") == (False, '{"on": "кухня", "level": 100}')
    assert answer(server, "light", room="нигде") == (True, "нет такой комнаты")
    assert [handler.schema for handler in server._tools.values()] == [{
        "name": "light", "description": "Включить свет.", "inputSchema": {
            "type": "object", "required": ["room"], "properties": {
                "room": {"type": "string", "description": "комната"},
                "level": {"type": "integer", "description": "яркость"}}}}]


@pytest.mark.parametrize("arguments", [{}, {"room": "кухня", "colour": "red"}])
def test_a_mistake_of_the_model_is_not_a_bug(caplog, arguments):
    failed, said = answer(ToolServer(KEY, [Lights()]), "light", **arguments)
    assert failed and "неверные аргументы" in said
    assert [(record.levelname, record.exc_info) for record in caplog.records] == [("WARNING", None)]


def test_a_type_error_inside_a_tool_is_a_bug(caplog):
    failed, said = answer(ToolServer(KEY, [Lights()]), "light", room="кухня", level="ярко")
    assert failed and "внутренняя ошибка" in said and "неверные аргументы" not in said
    assert "Traceback" in caplog.text and "level + 0" in caplog.text


def test_two_tools_with_one_name_fail_at_start():
    with pytest.raises(ValueError, match="light"):
        ToolServer(KEY, [Lights(), Lights()])


@pytest.mark.parametrize("group", [MusicTools, DeviceTools, HomeTools, TimerTools, Lights])
def test_schemas_match_the_methods(group):
    handlers = object.__new__(group).tools()
    assert handlers and group.prompt
    for handler in handlers:
        schema, expected = handler.schema["inputSchema"], inspect.signature(handler).parameters
        assert set(schema["properties"]) == set(expected), handler
        assert schema["required"] == [name for name, item in expected.items() if item.default is item.empty], handler
        assert inspect.iscoroutinefunction(handler) and handler.schema["description"], handler


def test_tools_are_promised_only_while_the_server_runs(caplog):
    async def run():
        lights = Lights()
        first, second = ToolServer(KEY, [Broken(), lights]), ToolServer(KEY, [Lights()])
        agent = HermesClient(Config(), None, lambda: first.prompts)
        assert NO_TOOLS in agent.instructions() and Lights.prompt not in agent.instructions()
        port = await first.start(0)
        assert f" {Lights.prompt} {UNTRUSTED}" in agent.instructions() and NO_TOOLS not in agent.instructions()
        with pytest.raises(OSError):
            await second.start(port)
        assert second.prompts == []
        await second.close()
        await first.close()
        assert lights.closed and "Broken cannot be closed" in caplog.text
    asyncio.run(run())
    alone = HermesClient(Config(), None).instructions()  # ./pibox ask
    assert NO_TOOLS in alone and UNTRUSTED in alone
