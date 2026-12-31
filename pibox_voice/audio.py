"""Microphone and speaker through arecord/aplay, plus sample format conversion.

The googlevoicehat driver accepts only 48 kHz stereo S32_LE in both directions,
so everything is converted here: 16 kHz mono s16 for the microphone side,
any mono s16 rate for the speaker side.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import math
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import numpy as np

from .errors import SpeakerError

log = logging.getLogger(__name__)

HW_RATE = 48000
MIC_RATE = 16000
FRAME_MS = 20
HW_FRAME_BYTES = HW_RATE * FRAME_MS // 1000 * 2 * 4  # stereo, 32 bit
F_SETPIPE_SZ = 1031


def find_device(override: str = "") -> str:
    """Find the voiceHAT card by name; its number may change between boots."""
    if override:
        return override
    with contextlib.suppress(OSError):
        for line in Path("/proc/asound/cards").read_text().splitlines():
            if "googlevoi" in line.lower() and "[" in line:
                return f"hw:CARD={line.split('[', 1)[1].split(']', 1)[0].strip()},DEV=0"
    return "hw:CARD=sndrpigooglevoi,DEV=0"


def _lowpass(taps: int, cutoff_hz: float, rate: int) -> np.ndarray:
    n = np.arange(taps) - (taps - 1) / 2
    kernel = np.sinc(2 * cutoff_hz / rate * n) * np.hamming(taps)
    return (kernel / kernel.sum()).astype(np.float32)


class MicConverter:
    """48 kHz stereo S32 -> 16 kHz mono s16. Stateful, one instance per stream."""

    def __init__(self, channel: str = "left", gain_db: float = 0.0) -> None:
        self._channel = channel
        self._gain = 10 ** (gain_db / 20) / 65536
        self._kernel = _lowpass(48, 7200, HW_RATE)
        self._history = np.zeros(len(self._kernel) - 1, np.float32)
        self._offset: float | None = None

    def convert(self, data: bytes) -> bytes:
        """`data` must hold a multiple of 3 stereo frames."""
        stereo = np.frombuffer(data, "<i4").reshape(-1, 2).astype(np.float32)
        if self._channel == "mix":
            mono = stereo.mean(axis=1)
        else:
            mono = stereo[:, 0 if self._channel == "left" else 1]
        # INMP441 has a constant offset: track it slowly and remove it.
        mean = float(mono.mean())
        self._offset = mean if self._offset is None else self._offset * 0.98 + mean * 0.02
        signal = np.concatenate([self._history, mono - self._offset]).astype(np.float32)
        self._history = signal[-(len(self._kernel) - 1):]
        filtered = np.convolve(signal, self._kernel, "valid")[::3]
        return np.clip(filtered * self._gain, -32768, 32767).astype("<i2").tobytes()


class SpeakerConverter:
    """Mono s16 up to 48 kHz -> 48 kHz stereo S32. Stateful, one instance per stream."""

    def __init__(self, rate: int, volume: int = 100) -> None:
        self._step = rate / HW_RATE
        self.volume = volume  # may change while the stream plays
        self._gain = self._target()
        self._position = 0.0
        self._last = 0.0
        self._carry = b""
        # Linear interpolation leaves images above the source band; filter them out.
        self._kernel = _lowpass(33, rate * 0.46, HW_RATE)
        self._history = np.zeros(len(self._kernel) - 1, np.float32)

    def _target(self) -> float:
        return (self.volume / 100) ** 2 * 65536  # squared: closer to perceived loudness

    def convert(self, data: bytes) -> bytes:
        data = self._carry + data
        even = len(data) & ~1
        data, self._carry = data[:even], data[even:]
        if not data:
            return b""
        samples = np.frombuffer(data, "<i2").astype(np.float32)
        source = np.concatenate([[self._last], samples])
        count = max(0, math.ceil((len(samples) - self._position) / self._step))
        positions = self._position + np.arange(count) * self._step
        output = np.interp(positions, np.arange(len(source)), source)
        self._position += count * self._step - len(samples)
        self._last = float(samples[-1])
        signal = np.concatenate([self._history, output])
        self._history = signal[-(len(self._kernel) - 1):]
        filtered = np.convolve(signal, self._kernel, "valid")
        gain, self._gain = self._gain, self._target()
        if gain != self._gain:
            gain = np.linspace(gain, self._gain, len(filtered))  # a sudden step would click
        mono = np.clip(filtered * gain, -(2**31), 2**31 - 256).astype("<i4")
        return np.repeat(mono, 2).tobytes()


def tone(*notes: tuple[float, float], rate: int = 24000, level: float = 0.25) -> bytes:
    """Build a signal from (frequency Hz, seconds) notes. Frequency 0 is a pause."""
    parts = []
    for frequency, seconds in notes:
        index = np.arange(int(rate * seconds))
        fade = np.minimum(1, np.minimum(index, index[::-1]) / (rate * 0.008))
        parts.append(np.sin(2 * np.pi * frequency * index / rate) * fade * level)
    return (np.concatenate(parts) * 32767).astype("<i2").tobytes()


def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()


async def last_line(stream: asyncio.StreamReader) -> str:
    """Keep reading, or a program that logs for days would fill the pipe and stall."""
    last = b""
    while data := await stream.read(4096):
        last = (last + data)[-300:]
    return last.decode(errors="replace").strip()


async def reap(process: asyncio.subprocess.Process) -> None:
    """wait() returns only after the pipes are closed, and a full one is not being read any more."""
    while await process.stdout.read(65536):
        pass
    await process.wait()


class Microphone:
    """Runs arecord forever and passes 20 ms frames of 16 kHz mono s16 to a callback.

    `on_fault` gets True when the frames stop and False when they flow again, each once per fault.
    """

    STALL_SECONDS = 2.0  # a frame is due every 20 ms, but the first one takes a while on a busy board

    def __init__(self, device: str, channel: str, gain_db: float,
                 on_fault: Callable[[bool], None] | None = None) -> None:
        self._device, self._channel, self._gain_db = device, channel, gain_db
        self._on_fault, self._faulty = on_fault, False

    def _report(self, faulty: bool) -> None:
        if faulty != self._faulty:
            self._faulty = faulty
            if self._on_fault:
                self._on_fault(faulty)

    async def run(self, on_frame: Callable[[bytes], None]) -> None:
        loop, delay = asyncio.get_running_loop(), 1.0
        while True:
            started = loop.time()
            reason = await self._record(on_frame)
            if loop.time() - started > 30:
                delay = 1.0
            log.error("microphone stream stopped (%s), retry in %.0f s", reason, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def _record(self, on_frame: Callable[[bytes], None]) -> str:
        converter = MicConverter(self._channel, self._gain_db)
        process = await asyncio.create_subprocess_exec(
            "arecord", "-q", "-D", self._device, "-t", "raw", "-f", "S32_LE", "-c", "2", "-r", str(HW_RATE),
            "--period-time=20000", "--buffer-time=500000",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        errors = asyncio.create_task(last_line(process.stderr))
        try:
            while True:
                async with asyncio.timeout(self.STALL_SECONDS):
                    data = await process.stdout.readexactly(HW_FRAME_BYTES)
                self._report(False)
                on_frame(converter.convert(data))
        except asyncio.IncompleteReadError:
            reason = "end of stream"
        except TimeoutError:
            reason = "no sound data"
        finally:
            _kill(process)
            if not asyncio.current_task().cancelling():
                self._report(True)  # before the wait: a process stuck in the driver may take long to die
            await asyncio.shield(reap(process))
        return await errors or reason


class Speaker:
    """Plays PCM through a fresh aplay per utterance, so that stop() can simply kill it.

    The sound goes to the built-in amplifier or to a Bluetooth speaker. The output may change in the
    middle of a stream, and if the Bluetooth one fails, the rest is played by the amplifier.
    If the amplifier fails, there is nothing left to play on: SpeakerError.
    """

    LEAD_FRAMES = 3  # the driver enables the amplifier 5 ms after the stream starts
    TAIL_FRAMES = 8  # and mutes it at once on stop
    WIRELESS_LEAD_FRAMES = 15  # a Bluetooth speaker needs longer to wake up
    WIRELESS_TAIL_SECONDS = 0.3  # and still plays its own buffer after aplay has finished

    def __init__(self, device: str, volume: int) -> None:
        self._builtin = self._device = device
        self.volume = volume
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._moving = False  # aplay was killed to continue on another output

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def output(self) -> str:
        """The ALSA device in use now, empty for the built-in amplifier."""
        return "" if self._device == self._builtin else self._device

    def route(self, device: str | None) -> None:
        """Send the sound to another ALSA device, None is the built-in amplifier. Works during playback."""
        device = device or self._builtin
        if device != self._device:
            log.info("sound output: %s", "built-in" if device == self._builtin else "bluetooth")
            self._device = device
            if self._process:
                self._moving = True
                _kill(self._process)

    def stop(self) -> None:
        """Silence immediately. After SIGKILL the kernel drops the queued samples."""
        self._moving = False
        if self._process:
            _kill(self._process)

    async def play(self, pcm: bytes, rate: int = 24000) -> None:
        async def once():
            yield pcm
        await self.play_stream(once(), rate)

    async def play_stream(self, chunks: AsyncIterator[bytes], rate: int,
                          on_start: Callable[[], None] | None = None) -> None:
        """Play until `chunks` ends and the last sample is heard. Gaps are filled with silence."""
        first = await anext(chunks, None)
        if first is None:
            return
        async with self._lock:
            if on_start:
                on_start()
            source = _Source(first, chunks)
            converter = SpeakerConverter(rate, self.volume)
            try:
                while not await self._play(source, converter, rate):
                    pass
            finally:
                await source.close()

    async def _play(self, source: _Source, converter: SpeakerConverter, rate: int) -> bool:
        """Play on the current output. False: go on with the rest on another one."""
        device, self._moving = self._device, False
        wireless = device != self._builtin
        silence = bytes(HW_FRAME_BYTES)
        try:
            process = self._process = await asyncio.create_subprocess_exec(
                "aplay", "-q", "-D", device, "-t", "raw", "-f", "S32_LE", "-c", "2", "-r", str(HW_RATE),
                "--period-time=20000", "--buffer-time=200000",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except OSError as exc:
            raise SpeakerError(f"cannot start aplay: {exc}") from None
        errors = asyncio.create_task(last_line(process.stderr))
        if self._device != device:  # route() was called while aplay was starting
            self._moving = True
            _kill(process)
        try:
            pipe = process.stdin.transport.get_extra_info("pipe")
            with contextlib.suppress(OSError):
                fcntl.fcntl(pipe.fileno(), F_SETPIPE_SZ, 16384)  # ~40 ms of sound, keeps gaps short
            process.stdin.transport.set_write_buffer_limits(high=0)

            async def write(data: bytes) -> None:
                process.stdin.write(data)
                await process.stdin.drain()

            await write(silence * (self.WIRELESS_LEAD_FRAMES if wireless else self.LEAD_FRAMES))
            step = rate // 10 * 2  # 100 ms
            while True:
                while not source.next.done():
                    # Let ready data win over silence; drain() paces this loop at real time.
                    await asyncio.wait([source.next], timeout=0.005)
                    if not source.next.done():
                        await write(silence)
                if source.next.result() is None:
                    break
                while part := source.rest(step):
                    converter.volume = self.volume
                    await write(converter.convert(part))
                    source.advance(step)
            await write(silence * self.TAIL_FRAMES)
            process.stdin.close()
            await process.wait()
        except (BrokenPipeError, ConnectionResetError):
            await process.wait()  # aplay died; the reason is handled below
        finally:
            _kill(process)
            await asyncio.shield(process.wait())
            self._process = None
        if self._moving:
            return False
        if process.returncode not in (0, -9):  # -9 is our own stop()
            error = f"aplay failed: {await errors or process.returncode}"
            if not wireless:
                raise SpeakerError(error)
            log.error("%s", error)
            if self._device == device:
                self._device = self._builtin
            return False
        elif wireless and process.returncode == 0:
            await asyncio.sleep(self.WIRELESS_TAIL_SECONDS)
        return True


class _Source:
    """The chunks of one stream and how much of the current one has been played."""

    def __init__(self, first: bytes, chunks: AsyncIterator[bytes]) -> None:
        self._chunks, self._position = chunks, 0
        self.next: asyncio.Future = asyncio.get_running_loop().create_future()  # the current chunk; None is the end
        self.next.set_result(first)

    def rest(self, size: int) -> bytes:
        """The next part of the current chunk. Empty: the chunk is over and `next` waits for another."""
        part = self.next.result()[self._position:self._position + size]
        if not part:
            self._position = 0
            self.next = asyncio.ensure_future(anext(self._chunks, None))
        return part

    def advance(self, size: int) -> None:
        self._position += size

    async def close(self) -> None:
        if not self.next.done():
            self.next.cancel()
            await asyncio.wait([self.next])
