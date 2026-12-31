"""Background playback of streams and files: ffmpeg decodes, the shared Speaker plays.

The sound card accepts one program at a time, so a conversation takes it over: hold() silences
the music at once, release() continues it. Live streams reconnect, files go on where they stopped.
When the network or the sound output is gone for long, the queue is paused, not lost.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import numpy as np

from ..device.audio import last_line, reap
from ..errors import SpeakerError, ToolError
from ..pcm import loudness

log = logging.getLogger(__name__)

RATE = 48000
CHUNK_BYTES = RATE // 10 * 2  # 100 ms of mono s16
# A remote playlist must not make ffmpeg open local files.
REMOTE = ["-protocol_whitelist", "http,https,httpproxy,tcp,tls,crypto", "-rw_timeout", "15000000"]
LOCAL = ["-protocol_whitelist", "file"]
# What ffmpeg says when a file is not there or is not sound: unlike an outage, waiting will not help.
BROKEN = re.compile("Server returned 40|Invalid data found")


@dataclass(frozen=True)
class Track:
    source: str  # a URL or an absolute path
    title: str
    seconds: float | None = None  # None: a live stream

    @property
    def live(self) -> bool:
        return self.seconds is None


def is_url(source: str) -> bool:
    return source.lower().startswith(("http://", "https://"))


def ffmpeg_input(source: str) -> list[str]:
    return [*REMOTE, "-i", source] if is_url(source) else [*LOCAL, "-i", f"file:{source}"]


async def probe(source: str, timeout: float = 20) -> tuple[float | None, dict[str, str]]:
    """Duration (None for a live stream) and tags. Raises ToolError if there is no sound in it."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags:stream=codec_type",
            "-of", "json", *ffmpeg_input(source),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError:
        raise ToolError("не установлен ffmpeg, нужно запустить ./install.sh") from None
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        raise ToolError("источник не отвечает") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    found = json.loads(output or b"{}")
    if process.returncode or not any(item.get("codec_type") == "audio" for item in found.get("streams", [])):
        detail = error.decode(errors="replace").strip().splitlines()
        raise ToolError("не удалось открыть как звук" + (f": {detail[-1][-200:]}" if detail else ""))
    info = found.get("format", {})
    seconds = float(info["duration"]) if "duration" in info else None
    return seconds, {key.lower(): value for key, value in info.get("tags", {}).items()}


class Player:
    RETRIES = 6  # in a row, for a source on the network that does not come back

    def __init__(self, speaker, volume: int) -> None:
        self._speaker = speaker
        self.volume = volume
        self.tracks: list[Track] = []
        self.index = 0
        self.position = 0.0
        self.paused = False
        self.stops = 0  # lets a slow request notice that the user has said "stop" meanwhile
        self._held = False
        self._error = ""  # why ffmpeg has not reached the end of the track
        self._task: asyncio.Task | None = None

    @property
    def track(self) -> Track | None:
        return self.tracks[self.index] if self.index < len(self.tracks) else None

    @property
    def active(self) -> bool:
        """Something will sound as soon as the conversation ends."""
        return self.track is not None and not self.paused

    # --- commands; none of them blocks ---

    def play(self, tracks: list[Track]) -> None:
        self._halt()
        self.tracks, self.index, self.position, self.paused = list(tracks), 0, 0.0, False
        self._start()

    def stop(self) -> None:
        self.stops += 1
        self._halt()
        self.tracks, self.index, self.position, self.paused = [], 0, 0.0, False

    def pause(self) -> None:
        self.paused = True
        self._halt()

    def resume(self) -> None:
        self.paused = False
        self._start()

    def skip(self, step: int) -> bool:
        """Move through the queue. False if there is nothing on that side."""
        if not 0 <= self.index + step < len(self.tracks):
            return False
        self._halt()
        self.index, self.position, self.paused = self.index + step, 0.0, False
        self._start()
        return True

    def drop(self, unwanted: Callable[[Track], bool]) -> None:
        """Take tracks out of the rest of the queue, on both sides of the current one."""
        before, now, after = (self.tracks[:self.index], self.tracks[self.index:self.index + 1],
                              self.tracks[self.index + 1:])
        before = [track for track in before if not unwanted(track)]
        self.tracks = before + now + [track for track in after if not unwanted(track)]
        self.index = len(before)

    def hold(self) -> None:
        self._held = True
        self._halt()

    def release(self) -> None:
        self._held = False
        self._start()

    async def close(self) -> None:
        task = self._task
        self.stop()
        if task:
            await asyncio.wait([task])

    # --- playback ---

    def _halt(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()

    def _start(self) -> None:
        if self.active and not self._held and self._task is None:
            self._task = asyncio.create_task(self._run())
            self._task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()):
            log.error("player crashed", exc_info=error)
        if task is self._task:  # otherwise a newer one has taken over
            self._task = None
            self.tracks, self.index, self.position = [], 0, 0.0

    async def _run(self) -> None:
        failures = 0
        while track := self.track:
            log.info("playing %d of %d", self.index + 1, len(self.tracks))
            begin = self.position
            # Closed here, not by the garbage collector: ffmpeg must not outlive the task.
            try:
                async with contextlib.aclosing(self._decode(track)) as chunks:
                    await self._speaker.play_stream(chunks, RATE)
            except SpeakerError as exc:
                return self._give_up(str(exc))
            if self._over(track, begin):
                self.index, self.position, failures = self.index + 1, 0.0, 0
                continue
            failures = 0 if self.position - begin > 30 else failures + 1
            if failures >= self.RETRIES:
                return self._give_up("the source does not come back")
            await asyncio.sleep(min(2 ** failures, 15) - 1)

    def _over(self, track: Track, begin: float) -> bool:
        """The track has been played or never will be. False: try to go on from the same position."""
        if track.live:
            return False
        if not self._error or not is_url(track.source):  # a broken local file stays broken
            return True
        return self.position == begin and bool(BROKEN.search(self._error))

    def _give_up(self, reason: str) -> None:
        """Keep the queue and the position for resume(). Without the task _finished() will not clear them."""
        log.error("the music is paused: %s", reason)
        self.paused, self._task = True, None

    async def _decode(self, track: Track) -> AsyncIterator[bytes]:
        seek = [] if track.live or self.position < 1 else ["-ss", f"{self.position:.1f}"]
        reconnect = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10"]
        begin, self._error = self.position, ""
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", *(reconnect if is_url(track.source) else []), *seek,
            *ffmpeg_input(track.source), "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        errors = asyncio.create_task(last_line(process.stderr))
        try:
            while data := await self._chunk(process.stdout):
                yield self._scale(data)
                self.position += len(data) / 2 / RATE
            code, detail = await process.wait(), await errors
            # After a lost connection ffmpeg may report success, but the track is far from its end.
            cut = detail and self.position > begin and self.position < (track.seconds or 0) - 5
            if code or cut:
                self._error = detail or str(code)
                log.warning("ffmpeg: %s", self._error)
        finally:
            if process.returncode is None:
                process.kill()
            await asyncio.shield(reap(process))
            errors.cancel()

    @staticmethod
    async def _chunk(stream: asyncio.StreamReader) -> bytes:
        try:
            return await stream.readexactly(CHUNK_BYTES)
        except asyncio.IncompleteReadError as exc:
            return exc.partial

    def _scale(self, pcm: bytes) -> bytes:
        return (np.frombuffer(pcm[:len(pcm) & ~1], "<i2") * loudness(self.volume)).astype("<i2").tobytes()
