"""Leds against a stand-in for the gpiod module."""
import enum
import sys
import types

import pytest

from pibox_voice.leds import LISTEN, THINK, Leds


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
    leds = Leds(23, 24)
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
    leds = Leds(-1, 24)
    leds.show(LISTEN)
    assert lines == {24: 0}
    assert not Leds(-1, -1).ready


def test_missing_gpio_is_not_fatal(lines, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("no chip")
    monkeypatch.setattr(sys.modules["gpiod"], "request_lines", fail)
    leds = Leds(23, 24)
    leds.show(LISTEN)
    leds.close()
    assert not leds.ready
