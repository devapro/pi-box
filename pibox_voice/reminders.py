"""Timers, alarms, reminders and scheduled tasks: when each is due, kept across restarts. Others say them aloud."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .errors import ToolError
from .memory import Memory

log = logging.getLogger(__name__)

KINDS = ("timer", "alarm", "reminder", "task")
MAX_ENTRIES = 30
MAX_TASKS = 5  # each of them costs a request to the model
MAX_TEXT = 300
MAX_SECONDS = 366 * 86400
RECENT = 5
LATE_SECONDS = 3600  # later than that nobody expects it any more
JUMP_SECONDS = 2
TRUST_SECONDS = 600
CHECK_SECONDS = 60  # how soon a jump of the clock is noticed
SYNC_CHECK_SECONDS = 5  # the same until the clock has been set


class Clock:
    """The board has no clock of its own that runs without power: after a start the time is wrong until NTP sets it."""

    SYNCHRONIZED = Path("/run/systemd/timesync/synchronized")

    def time(self) -> float:
        return time.time()

    def monotonic(self) -> float:
        """On Linux: since the board was started."""
        return time.monotonic()

    def synchronized(self) -> bool:
        return self.SYNCHRONIZED.exists()


@dataclass(eq=False)
class Entry:
    number: int
    kind: str
    text: str
    due: float  # by the wall clock, seconds since the epoch
    at: str = ""  # HH:MM of a repeating one
    days: tuple[int, ...] = ()  # and its weekdays, 0 is Monday; empty: not repeating


@dataclass(frozen=True)
class Due:
    """`done` has to be called when it was dismissed or has been said: without that it rings again after a restart."""
    entry: Entry
    missed: bool  # hours ago, while the power was off: not to be said before somebody is there
    wanted: Callable[[], bool]  # False: it was cancelled after it had become due
    done: Callable[[], None]


def next_time(at: str, days: Iterable[int], after: float) -> float:
    """The first moment later than `after` with this local time and, if there are any, one of these weekdays."""
    today, clock = datetime.fromtimestamp(after).date(), datetime.strptime(at, "%H:%M").time()
    # Eight days: the same weekday may be over for today. timestamp() moves a time skipped by DST forward.
    moments = (datetime.combine(today + timedelta(shift), clock).timestamp() for shift in range(8)
               if not days or (today + timedelta(shift)).weekday() in days)
    return next(moment for moment in moments if moment > after)


class Reminders:
    KEY = "reminders"

    def __init__(self, memory: Memory, on_due: Callable[[Due], None], clock: Clock | None = None) -> None:
        self._memory, self._on_due, self._clock = memory, on_due, clock or Clock()
        self._entries: dict[int, Entry] = {}
        self._deadlines: dict[int, float] = {}  # countdowns by the monotonic clock; after a restart only `due` is left
        self._announced: set[int] = set()  # due, but not done yet
        self._recent: deque[tuple[float, Entry]] = deque(maxlen=RECENT)  # and when, by the monotonic clock
        self._changed = asyncio.Event()
        self._offset = self._clock.time() - self._clock.monotonic()
        self._trusted = False
        self.saved = True  # False: the last change could not be written and will be lost at the restart
        self._load()

    # --- commands; ToolError explains to the user what is wrong ---

    def add(self, kind: str, text: str = "", *, seconds: float | None = None, at: str = "", day: str = "",
            days: Iterable[int] = ()) -> Entry:
        """Either `seconds` from now, or the local time `at` (HH:MM) with an optional `day` (YYYY-MM-DD) or weekdays."""
        text, days = " ".join(text.split()), tuple(sorted(set(days)))
        self._check(kind, text)
        self._follow_clock()
        if (seconds is None) == (not at):
            raise ToolError("нужно либо число секунд, либо время")
        if seconds is not None:
            if day or days:
                raise ToolError("дата и дни недели указываются только вместе со временем")
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= MAX_SECONDS:
                raise ToolError("отсчёт – от одной секунды до года")
            due = self._clock.time() + seconds
        else:
            at, due = self._moment(at, day, days)
        number = max([0, *self._entries, *(entry.number for _, entry in self._recent)]) + 1
        entry = self._entries[number] = Entry(number, kind, text, due, at if days else "", days)
        if seconds is not None:
            self._deadlines[number] = self._clock.monotonic() + seconds
        self._save()
        return entry

    def cancel(self, number: int) -> Entry:
        if number not in self._entries:
            raise ToolError("записи с таким номером нет")
        entry = self._remove(number)
        self._save()
        return entry

    def cancel_all(self) -> int:
        count = len(self._entries)
        for number in list(self._entries):
            self._remove(number)
        self._save()
        return count

    def list(self) -> list[Entry]:
        return sorted(self._entries.values(), key=lambda entry: entry.due)

    def recent(self) -> list[tuple[float, Entry]]:
        """What was said or dismissed lately and how many seconds ago, the last one first: it may be set again."""
        now = self._clock.monotonic()
        return [(now - when, entry) for when, entry in reversed(self._recent)]

    def now(self) -> tuple[float, bool]:
        """The time that `due` is compared with, and whether it can be believed."""
        self._follow_clock()
        return self._clock.time(), self._trusted

    def _check(self, kind: str, text: str) -> None:
        if kind not in KINDS:
            raise ToolError(f"вид записи: {', '.join(KINDS)}")
        if not text and kind in ("reminder", "task"):
            raise ToolError("нужен текст")
        if len(text) > MAX_TEXT:
            raise ToolError(f"текст длиннее {MAX_TEXT} символов")
        if len(self._entries) >= MAX_ENTRIES:
            raise ToolError(f"уже {MAX_ENTRIES} записей, сначала нужно что-то убрать")
        if kind == "task" and sum(entry.kind == "task" for entry in self._entries.values()) >= MAX_TASKS:
            raise ToolError(f"уже {MAX_TASKS} заданий, сначала нужно что-то убрать")

    def _moment(self, at: str, day: str, days: tuple[int, ...]) -> tuple[str, float]:
        """The time as HH:MM and the first moment for it."""
        if not self._trusted:  # "tomorrow" would be counted from a wrong day
            raise ToolError("часы ещё не сверены по сети, пока можно только отсчитать время от этой минуты")
        if day and days:
            raise ToolError("нужна либо дата, либо дни недели")
        if not set(days) <= set(range(7)):
            raise ToolError("дни недели – числа от 0 (понедельник) до 6")
        try:
            clock = datetime.strptime(at, "%H:%M").time()
            date_ = date.fromisoformat(day) if day else None
        except ValueError:
            raise ToolError("время пишется как ЧЧ:ММ, дата – как ГГГГ-ММ-ДД") from None
        at, now = f"{clock:%H:%M}", self._clock.time()
        if not date_:
            return at, next_time(at, days, now)
        ahead = (date_ - datetime.fromtimestamp(now).date()).days
        if ahead > 366:
            raise ToolError("дата – не дальше года")
        if ahead < 0 or (due := datetime.combine(date_, clock).timestamp()) <= now:
            raise ToolError("это время уже прошло")
        return at, due

    # --- waiting ---

    async def run(self) -> None:
        """Runs until cancelled. Wakes up when something is due, when the entries change and to check the clock."""
        while True:
            self._changed.clear()
            delay = self._tick()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._changed.wait()

    def _tick(self) -> float:
        """Announce what is due; return the seconds until the next look."""
        self._follow_clock()
        delay = CHECK_SECONDS if self._trusted else SYNC_CHECK_SECONDS
        for entry in self.list():
            if entry.number in self._announced or (left := self._left(entry)) is None:
                continue
            if left <= 0:
                self._fire(entry, -left)
                left = self._left(entry) if entry.days else delay
            delay = min(delay, left)
        return delay

    def _left(self, entry: Entry) -> float | None:
        """None: unknown, because the clock may be wrong."""
        if entry.number in self._deadlines:
            return self._deadlines[entry.number] - self._clock.monotonic()
        return entry.due - self._clock.time() if self._trusted else None

    def _fire(self, entry: Entry, late: float) -> None:
        missed = late > LATE_SECONDS
        if entry.days:  # first of all: a failure while it rings must not cost the next time
            entry.due = next_time(entry.at, entry.days, self._clock.time())
            self._save()
        elif missed and entry.kind == "task":
            self._remove(entry.number)
            self._save()
        else:
            self._announced.add(entry.number)
        if missed and (entry.days or entry.kind == "task"):
            log.warning("%s %d is skipped: it is %.0f minutes late", entry.kind, entry.number, late / 60)
            return
        log.info("%s %d is due", entry.kind, entry.number)
        self._on_due(Due(entry, missed, lambda: self._entries.get(entry.number) is entry, lambda: self._done(entry)))

    def _done(self, entry: Entry) -> None:
        self._recent.append((self._clock.monotonic(), entry))
        if not entry.days and self._entries.get(entry.number) is entry:
            self._remove(entry.number)
            self._save()

    def _follow_clock(self) -> None:
        offset = self._clock.time() - self._clock.monotonic()
        jump = offset - self._offset
        if abs(jump) > JUMP_SECONDS:
            log.info("the clock has jumped by %.0f s", jump)
            self._offset = offset
            for number, deadline in self._deadlines.items():
                self._entries[number].due = deadline + offset
            if self._deadlines:
                self._save()
        known = self._trusted
        if not known and (self._clock.synchronized() or self._clock.monotonic() >= TRUST_SECONDS):
            self._trusted = True
            if not self._clock.synchronized():
                log.warning("the clock is not synchronised, alarms rely on it as it is")
        # The next time of repeating entries may have been found by a clock that was ahead. After a small step
        # back they stay: they would ring twice.
        if self._trusted and (not known or jump < -LATE_SECONDS):
            now = self._clock.time()
            for entry in self._entries.values():
                if entry.days and entry.due > now:
                    entry.due = next_time(entry.at, entry.days, now)

    # --- storage ---

    def _remove(self, number: int) -> Entry:
        self._deadlines.pop(number, None)
        self._announced.discard(number)
        return self._entries.pop(number)

    def _save(self) -> None:
        self.saved = self._memory.set(self.KEY, [asdict(entry) for entry in self._entries.values()])
        self._changed.set()

    def _load(self) -> None:
        for item in self._memory.get(self.KEY) or []:
            try:
                entry = Entry(**item)
                entry.days = tuple(entry.days)
                if entry.days:
                    next_time(entry.at, entry.days, entry.due)
                self._entries[entry.number] = entry
            except (TypeError, ValueError, OverflowError, StopIteration) as exc:
                log.warning("a saved reminder is ignored: %s", type(exc).__name__)
