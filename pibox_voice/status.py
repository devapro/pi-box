"""What the assistant is doing, for everything that shows it: the LEDs now, a display later."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum


class State(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ALERTING = "alerting"  # a timer, an alarm or a reminder, with the pauses between its repeats


@dataclass(frozen=True)
class Status:
    """The defaults are what the assistant starts with; watchers hear only about changes."""
    state: State = State.IDLE
    recording: bool = False  # not all of LISTENING: during the tone nothing is recorded yet
    agent_ready: bool = True
    camera: bool = False  # a photo is being taken
    fault: bool = False  # a lasting one, of the microphone
    error: bool = False  # the last conversation failed: during the phrase about it and a while after
    # The last question and the answer to it so far, kept until the next question. Logs must never get them.
    question: str = field(default="", repr=False)
    answer: str = field(default="", repr=False)


# Called in the event loop with every new Status, so it must return at once: slow work belongs in its own task.
# It must not call the assistant back: the other watchers would get the changes out of order.
Watcher = Callable[[Status], None]
