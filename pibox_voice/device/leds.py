"""Two optional LEDs: "listening" and "preparing an answer". Each sits between a GPIO, a resistor and ground."""
from __future__ import annotations

import asyncio
import itertools
import logging

from ..status import State, Status
from .button import CHIP

log = logging.getLogger(__name__)

LISTEN, THINK = "listen", "think"

# A pattern is a sequence of steps, a step is the LEDs lit together. One step is steady light, several are blinking.
Pattern = tuple[tuple[str, ...], ...]
OFF: Pattern = ((),)
NOT_READY: Pattern = ((LISTEN, THINK), ())
ERROR: Pattern = ((LISTEN,), (THINK,))
ALERT: Pattern = ((LISTEN,), ())
STEP_SECONDS = 0.25  # two blinks a second


class Leds:
    def __init__(self, listen_gpio: int, think_gpio: int) -> None:
        self._gpios = {name: gpio for name, gpio in ((LISTEN, listen_gpio), (THINK, think_gpio)) if gpio >= 0}
        self._request = None
        if not self._gpios:
            return
        try:
            import gpiod
            from gpiod.line import Direction, Value
            self._values = {True: Value.ACTIVE, False: Value.INACTIVE}
            self._request = gpiod.request_lines(CHIP, consumer="pibox-leds", config={
                tuple(self._gpios.values()): gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.INACTIVE)})
        except (ImportError, OSError, ValueError) as exc:
            log.error("LEDs on %s are unavailable: %s", self._gpios, exc)

    @property
    def ready(self) -> bool:
        return self._request is not None

    def show(self, *active: str) -> None:
        """Light these LEDs and switch the others off."""
        if self._request is None:
            return
        try:
            self._request.set_values({gpio: self._values[name in active] for name, gpio in self._gpios.items()})
        except OSError as exc:  # an indicator must never break the conversation
            log.error("LEDs: %s", exc)

    def close(self) -> None:
        self.show()
        if self._request is not None:
            self._request.release()
            self._request = None


async def blink(leds: Leds, pattern: Pattern) -> None:
    """Runs until cancelled and leaves the LEDs as they are."""
    for step in itertools.cycle(pattern):
        leds.show(*step)
        await asyncio.sleep(STEP_SECONDS)


def pattern_for(status: Status) -> Pattern:
    """The order of the checks is the priority."""
    if status.camera:  # people nearby must notice every photo
        return ((LISTEN, THINK),)
    if status.recording:
        return ((LISTEN,),)
    if status.state is State.THINKING:
        return ((THINK,),)
    if status.state is State.ALERTING:  # above an error: with a broken speaker nothing else shows the alert
        return ALERT
    if status.fault or status.error:
        return ERROR
    if not status.agent_ready and status.state is State.IDLE:
        return NOT_READY
    return OFF


class Indicator:
    """Shows the status of the assistant with the LEDs: one of its watchers."""

    def __init__(self, leds: Leds) -> None:
        self._leds = leds
        self._shown: Pattern = OFF
        self._blinking: asyncio.Task | None = None

    def __call__(self, status: Status) -> None:
        pattern = pattern_for(status)
        if pattern == self._shown:  # blinking must not start over
            return
        self._shown = pattern
        self._stop_blinking()
        if len(pattern) == 1:
            self._leds.show(*pattern[0])
        else:
            self._blinking = asyncio.create_task(blink(self._leds, pattern))

    def _stop_blinking(self) -> None:
        if self._blinking:
            self._blinking.cancel()
            self._blinking = None

    def close(self) -> None:
        self._stop_blinking()
        self._leds.close()
