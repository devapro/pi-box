"""Leds against a stand-in for the gpiod module."""
import asyncio
import enum
import sys
import types

import pytest

from pibox_voice.device.leds import ALERT, ERROR, LISTEN, THINK, Indicator, Leds, blink, pattern_for
from pibox_voice.status import State, Status


class Value(enum.Enum):
    INACTIVE, ACTIVE = 0, 1


@pytest.fixture
def lines(monkeypatch):
    state = {}

    class Request:
        def set_values(self, values):
            state.update({gpio: value.value for gpio, value in values.items()})

        def release(self):
            state["released"] = True

    def request_lines(chip, consumer, config):
        state.update({gpio: settings["output_value"].value for gpios, settings in config.items() for gpio in gpios})
        return Request()

    line = types.SimpleNamespace(Direction=types.SimpleNamespace(OUTPUT="out"), Value=Value)
    module = types.SimpleNamespace(request_lines=request_lines, LineSettings=lambda **kwargs: kwargs, line=line)
    monkeypatch.setitem(sys.modules, "gpiod", module)
    monkeypatch.setitem(sys.modules, "gpiod.line", line)
    return state


def test_only_one_is_lit(lines):
    leds = Leds("/dev/gpiochip0", 23, 24)
    assert lines == {23: 0, 24: 0}
    leds.show(LISTEN)
    assert lines == {23: 1, 24: 0}
    leds.show(THINK)
    assert lines == {23: 0, 24: 1}
    leds.show(LISTEN, THINK)
    assert lines == {23: 1, 24: 1}
    leds.close()
    assert lines == {23: 0, 24: 0, "released": True}
    leds.show(LISTEN)  # after close: ignored


def test_one_led_or_none(lines):
    leds = Leds("/dev/gpiochip0", -1, 24)
    leds.show(LISTEN)
    assert lines == {24: 0}
    assert not Leds("/dev/gpiochip0", -1, -1).ready


def test_missing_gpio_is_not_fatal(lines, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no chip")
    monkeypatch.setattr(sys.modules["gpiod"], "request_lines", fail)
    leds = Leds("/dev/gpiochip0", 23, 24)
    leds.show(LISTEN)
    leds.close()
    assert not leds.ready


def test_error_pattern_lights_them_in_turn(lines, monkeypatch):
    monkeypatch.setattr("pibox_voice.device.leds.STEP_SECONDS", 0)
    leds, seen = Leds("/dev/gpiochip0", 23, 24), []
    show = leds.show

    def record(*active):
        show(*active)
        seen.append((lines[23], lines[24]))
        if len(seen) == 4:
            asyncio.current_task().cancel()
    leds.show = record
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(blink(leds, ERROR))
    assert seen == [(1, 0), (0, 1), (1, 0), (0, 1)]


@pytest.mark.parametrize("status, lit", [
    (Status(State.LISTENING), (0, 0)),  # the tone still sounds
    (Status(State.LISTENING, recording=True, fault=True), (1, 0)),
    (Status(State.THINKING, fault=True), (0, 1)),
    (Status(State.LISTENING, recording=True, camera=True), (1, 1)),
    (Status(State.SPEAKING, agent_ready=False), (0, 0)),
])
def test_indicator_shows_the_most_important(lines, status, lit):
    Indicator(Leds("/dev/gpiochip0", 23, 24))(status)
    assert (lines[23], lines[24]) == lit


def test_alert_has_a_pattern_of_its_own():
    alerting = Status(State.ALERTING, error=True, fault=True, agent_ready=False)
    assert pattern_for(alerting) == ALERT == ((LISTEN,), ())
    assert pattern_for(Status(State.ALERTING, camera=True)) == ((LISTEN, THINK),)


@pytest.mark.parametrize("status", [Status(agent_ready=False), Status(error=True), Status(fault=True)])
def test_everything_is_off_after_closing(lines, monkeypatch, status):
    monkeypatch.setattr("pibox_voice.device.leds.STEP_SECONDS", 0.01)

    async def scenario():
        indicator = Indicator(Leds("/dev/gpiochip0", 23, 24))
        indicator(status)
        await asyncio.sleep(0.005)
        assert lines[23] == 1
        indicator.close()
        await asyncio.sleep(0.03)
        assert lines == {23: 0, 24: 0, "released": True}
        assert len(asyncio.all_tasks()) == 1
    asyncio.run(scenario())
