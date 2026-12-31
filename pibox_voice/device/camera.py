"""A photo from the Raspberry Pi camera, straight into memory: nothing is written to the SD card."""
from __future__ import annotations

import asyncio
import re

from ..errors import ToolError

PROGRAM = "rpicam-still"
TIMEOUT = 20


async def _run(*arguments: str) -> tuple[int, bytes, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            PROGRAM, *arguments, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError:
        raise ToolError("не установлена программа камеры, нужно запустить ./install.sh") from None
    try:
        output, error = await asyncio.wait_for(process.communicate(), TIMEOUT)
    except TimeoutError:
        raise ToolError("камера не отвечает") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, output, error.decode(errors="replace").strip()


class Camera:
    """The camera is open only while a photo is being taken."""

    def __init__(self, rotation: int = 0) -> None:
        self._rotation = rotation
        self._model = ""
        self._lock = asyncio.Lock()

    async def detect(self) -> str:
        """The sensor name, such as imx708_wide."""
        if not self._model:
            _, output, error = await _run("--list-cameras")
            found = re.search(r"^\s*0\s*:\s*(\S+)", output.decode(errors="replace") + "\n" + error, re.MULTILINE)
            if not found:
                raise ToolError("камера не найдена: нужно проверить шлейф при выключенном питании")
            self._model = found[1]
        return self._model

    async def photo(self, detailed: bool = False) -> bytes:
        """A JPEG. `detailed` is for small text; it costs more tokens."""
        async with self._lock:
            model = await self.detect()
            autofocus = model.startswith("imx708")  # Camera Module 3, the only one with a wide 16:9 sensor
            width = 1536 if detailed else 1024
            height = width * 9 // 16 if autofocus else width * 3 // 4
            # The first second is for exposure and white balance.
            code, output, error = await _run(
                "--nopreview", "--timeout", "1000", *(["--autofocus-on-capture"] if autofocus else []),
                "--width", str(width), "--height", str(height), "--rotation", str(self._rotation),
                "--quality", "80", "--thumb", "none", "--encoding", "jpg", "--output", "-")
            if code or not output.startswith(b"\xff\xd8"):
                self._model = ""  # it may have been unplugged
                raise ToolError("не удалось сделать снимок" + (f": {error.splitlines()[-1][-200:]}" if error else ""))
            return output
