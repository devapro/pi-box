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
        self._gain = (volume / 100) ** 2 * 65536  # squared: closer to perceived loudness
        self._position = 0.0
        self._last = 0.0
        self._carry = b""
        # Linear interpolation leaves images above the source band; filter them out.
        self._kernel = _lowpass(33, rate * 0.46, HW_RATE)
        self._history = np.zeros(len(self._kernel) - 1, np.float32)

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
        mono = np.clip(filtered * self._gain, -(2**31), 2**31 - 256).astype("<i4")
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


class Microphone:
    """Runs arecord forever and passes 20 ms frames of 16 kHz mono s16 to a callback."""

    def __init__(self, device: str, channel: str, gain_db: float) -> None:
        self._device, self._channel, self._gain_db = device, channel, gain_db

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
        try:
            while True:
                on_frame(converter.convert(await process.stdout.readexactly(HW_FRAME_BYTES)))
        except asyncio.IncompleteReadError:
            return (await process.stderr.read()).decode(errors="replace").strip() or "end of stream"
        finally:
            _kill(process)
            await process.wait()


class Speaker:
    """Plays PCM through a fresh aplay per utterance, so that stop() can simply kill it."""

    LEAD_FRAMES = 3  # the driver enables the amplifier 5 ms after the stream starts
    TAIL_FRAMES = 8  # and mutes it at once on stop

    def __init__(self, device: str, volume: int) -> None:
        self._device, self._volume = device, volume
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None

    def stop(self) -> None:
        """Silence immediately. After SIGKILL the kernel drops the queued samples."""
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
            await self._play(first, chunks, rate)

    async def _play(self, first: bytes, chunks: AsyncIterator[bytes], rate: int) -> None:
        converter = SpeakerConverter(rate, self._volume)
        silence = bytes(HW_FRAME_BYTES)
        process = self._process = await asyncio.create_subprocess_exec(
            "aplay", "-q", "-D", self._device, "-t", "raw", "-f", "S32_LE", "-c", "2", "-r", str(HW_RATE),
            "--period-time=20000", "--buffer-time=200000",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        pending: asyncio.Future | None = None
        try:
            pipe = process.stdin.transport.get_extra_info("pipe")
            with contextlib.suppress(OSError):
                fcntl.fcntl(pipe.fileno(), F_SETPIPE_SZ, 16384)  # ~40 ms of sound, keeps gaps short
            process.stdin.transport.set_write_buffer_limits(high=0)

            async def write(data: bytes) -> None:
                process.stdin.write(data)
                await process.stdin.drain()

            await write(silence * self.LEAD_FRAMES)
            chunk: bytes | None = first
            step = rate // 10 * 2  # 100 ms
            while chunk is not None:
                for start in range(0, len(chunk), step):
                    await write(converter.convert(chunk[start:start + step]))
                pending = asyncio.ensure_future(anext(chunks, None))
                while not pending.done():
                    # Let ready data win over silence; drain() paces this loop at real time.
                    await asyncio.wait([pending], timeout=0.005)
                    if not pending.done():
                        await write(silence)
                chunk = pending.result()
            await write(silence * self.TAIL_FRAMES)
            process.stdin.close()
            await process.wait()
        except (BrokenPipeError, ConnectionResetError):
            await process.wait()  # aplay died; the reason is logged below
        finally:
            if pending and not pending.done():
                pending.cancel()
                await asyncio.wait([pending])
            _kill(process)
            await asyncio.shield(process.wait())
            self._process = None
        if process.returncode not in (0, -9):  # -9 is our own stop()
            error = (await process.stderr.read()).decode(errors="replace").strip()
            log.error("aplay failed: %s", error or process.returncode)
