"""Push button between a GPIO and ground, through the kernel's GPIO character device."""
from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from datetime import timedelta

log = logging.getLogger(__name__)

CHIP = "/dev/gpiochip0"  # the 40-pin header on Raspberry Pi 4
DEBOUNCE = timedelta(milliseconds=20)


def watch(gpio: int, on_press: Callable[[], None]) -> None:
    """Call on_press in the event loop on every press. A missing button is not an error."""
    if gpio < 0:
        return
    loop = asyncio.get_running_loop()
    try:
        import gpiod
        from gpiod.line import Bias, Edge
        request = gpiod.request_lines(CHIP, consumer="pibox", config={gpio: gpiod.LineSettings(
            edge_detection=Edge.FALLING, bias=Bias.PULL_UP, debounce_period=DEBOUNCE)})
    except (ImportError, OSError, ValueError) as exc:
        log.error("button on GPIO%d is unavailable: %s", gpio, exc)
        return

    def wait() -> None:
        try:
            while True:
                for _ in request.read_edge_events():
                    loop.call_soon_threadsafe(on_press)
        except OSError as exc:
            log.error("button on GPIO%d has stopped working: %s", gpio, exc)

    threading.Thread(target=wait, name="button", daemon=True).start()
    log.info("button on GPIO%d is ready", gpio)
