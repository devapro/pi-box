"""The scheduler in virtual time, with a wall clock that the test can move."""
import asyncio
import json
import time
from datetime import datetime

import pytest
from virtual_time import scenario

from pibox_voice.errors import ToolError
from pibox_voice.memory import Memory
from pibox_voice.reminders import MAX_ENTRIES, MAX_TASKS, TRUST_SECONDS, Clock, Reminders, next_time

HOUR, DAY = 3600, 86400


@pytest.fixture(autouse=True)
def berlin(monkeypatch):
    """DST begins on 2026-03-29 at 2:00 and ends on 2026-10-25 at 3:00."""
    monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def moment(text):
    return datetime.fromisoformat(text).timestamp()


def local(seconds):
    return f"{datetime.fromtimestamp(seconds):%Y-%m-%d %H:%M}"


class FakeClock(Clock):
    def __init__(self, now, synchronized=True):
        self.shift, self.set = moment(now), synchronized

    def time(self):
        return self.shift + self.monotonic()

    def monotonic(self):
        return asyncio.get_running_loop().time()

    def synchronized(self):
        return self.set


class Box:
    """One run of the program; the memory file outlives it."""

    def __init__(self, folder, now="2026-06-01 12:00", synchronized=True, finish=True):
        self.clock, self.rang, self.finish = FakeClock(now, synchronized), [], finish
        self.memory = Memory(folder / "memory.json")
        self.reminders = Reminders(self.memory, self.on_due, self.clock)
        self.task = asyncio.create_task(self.reminders.run())

    def on_due(self, due):
        self.rang.append((round(self.clock.monotonic()), due))
        if self.finish:
            due.done()

    @property
    def times(self):
        return [when for when, _ in self.rang]

    def stop(self):
        self.task.cancel()


@scenario
async def test_countdown_rings_on_time_and_is_removed(tmp_path):
    box = Box(tmp_path)
    await asyncio.sleep(10)
    entry = box.reminders.add("timer", " паста ", seconds=300)
    assert (entry.number, entry.text) == (1, "паста")
    await asyncio.sleep(1000)
    assert box.times == [310] and not box.rang[0][1].missed
    assert box.reminders.list() == [] and box.reminders.recent() == [(700, entry)]
    assert json.loads((tmp_path / "memory.json").read_text())["reminders"] == [[], None]


@scenario
async def test_the_loop_does_not_poll(tmp_path):
    box = Box(tmp_path)
    looks, tick = [], box.reminders._tick
    box.reminders._tick = lambda: looks.append(1) or tick()
    box.reminders.add("timer", seconds=600)
    await asyncio.sleep(590)
    assert len(looks) <= 11


@scenario
async def test_local_time_with_and_without_a_date(tmp_path):
    box = Box(tmp_path)
    add = box.reminders.add
    assert local(add("alarm", at="18:30").due) == "2026-06-01 18:30"
    assert local(add("alarm", at="7:05").due) == "2026-06-02 07:05"
    assert local(add("reminder", "x", at="09:00", day="2026-06-10").due) == "2026-06-10 09:00"
    assert local(add("alarm", at="07:00", days=[5, 6]).due) == "2026-06-06 07:00"  # the 1st of June is a Monday
    assert local(add("alarm", at="11:00", days=[0]).due) == "2026-06-08 11:00"
    assert [entry.number for entry in box.reminders.list()] == [1, 2, 4, 5, 3]


@scenario
async def test_repeating_entry_has_its_next_time_before_it_rings(tmp_path):
    box = Box(tmp_path, finish=False)
    box.reminders.add("alarm", at="13:00", days=range(7))
    seen = []
    on_due = box.reminders._on_due
    box.reminders._on_due = lambda due: seen.append(Memory(tmp_path / "memory.json").get("reminders")[0]["due"]) \
        or on_due(due)
    await asyncio.sleep(2 * DAY)
    assert box.times == [HOUR, HOUR + DAY]
    assert [local(due) for due in seen] == ["2026-06-02 13:00", "2026-06-03 13:00"]
    box.rang[-1][1].done()
    assert len(box.reminders.list()) == 1 and len(box.reminders.recent()) == 1


@scenario
async def test_one_off_rings_again_after_a_restart_unless_it_was_done(tmp_path):
    first = Box(tmp_path, finish=False)
    first.reminders.add("reminder", "чай", seconds=60)
    await asyncio.sleep(100)
    assert first.times == [60] and len(first.reminders.list()) == 1
    first.stop()
    second = Box(tmp_path, "2026-06-01 12:10", finish=False)
    await asyncio.sleep(1)
    (_, due), = second.rang
    assert due.entry.text == "чай" and not due.missed
    due.done()
    second.stop()
    third = Box(tmp_path, "2026-06-01 12:11")
    await asyncio.sleep(HOUR)
    assert not third.rang


@scenario
async def test_restart_keeps_the_time_and_the_numbers(tmp_path):
    first = Box(tmp_path)
    first.reminders.add("timer", seconds=60)
    first.reminders.add("timer", "суп", seconds=600)
    first.reminders.cancel(1)
    first.stop()
    now = asyncio.get_running_loop().time()
    second = Box(tmp_path, "2026-06-01 12:05")
    second.clock.shift -= now
    assert [(entry.number, entry.text) for entry in second.reminders.list()] == [(2, "суп")]
    await asyncio.sleep(HOUR)
    assert second.times == [300]


@scenario
async def test_missed_while_the_power_was_off(tmp_path):
    first = Box(tmp_path)
    first.reminders.add("reminder", "один раз", at="13:00")
    first.reminders.add("alarm", "каждый день", at="13:00", days=range(7))
    first.reminders.add("task", "задание", at="13:00")
    first.stop()
    second = Box(tmp_path, "2026-06-01 14:01", finish=False)
    await asyncio.sleep(1)
    (_, due), = second.rang
    assert due.missed and due.entry.text == "один раз"
    assert [entry.text for entry in second.reminders.list()] == ["один раз", "каждый день"]
    assert local(second.reminders.list()[1].due) == "2026-06-02 13:00"


@scenario
async def test_less_than_an_hour_late_rings_at_once(tmp_path):
    first = Box(tmp_path)
    for kind in ("reminder", "task"):
        first.reminders.add(kind, "x", at="13:00")
    first.reminders.add("alarm", at="13:00", days=range(7))
    first.stop()
    second = Box(tmp_path, "2026-06-01 13:59")
    await asyncio.sleep(1)
    assert [(due.entry.kind, due.missed) for _, due in second.rang] == [
        ("reminder", False), ("task", False), ("alarm", False)]


@scenario
async def test_clock_jumps_do_not_move_a_countdown(tmp_path):
    for jump in (5 * HOUR, -5 * HOUR):
        box = Box(tmp_path)
        started = box.clock.monotonic()
        entry = box.reminders.add("timer", seconds=600)
        await asyncio.sleep(100)
        box.clock.shift += jump
        await asyncio.sleep(61)
        assert entry.due == pytest.approx(box.clock.shift + started + 600)  # right after a restart as well
        assert Memory(tmp_path / "memory.json").get("reminders")[0]["due"] == entry.due
        await asyncio.sleep(600)
        assert box.times == [started + 600]
        box.stop()


@scenario
async def test_clock_jumps_and_repeating_entries(tmp_path):
    box = Box(tmp_path)
    entry = box.reminders.add("alarm", at="13:00", days=range(7))
    box.clock.shift += HOUR + 600  # over the alarm: ten minutes late
    await asyncio.sleep(61)
    assert len(box.rang) == 1 and local(entry.due) == "2026-06-02 13:00"
    box.clock.shift -= 900  # before the alarm again: it must not ring twice
    await asyncio.sleep(HOUR)
    assert len(box.rang) == 1 and local(entry.due) == "2026-06-02 13:00"
    box.clock.shift -= 3 * DAY  # the date was wrong all the time
    await asyncio.sleep(61)
    assert local(entry.due) == "2026-05-30 13:00"


@scenario
async def test_unsynchronised_clock(tmp_path):
    first = Box(tmp_path)
    first.reminders.add("reminder", "по часам", at="13:00")
    first.stop()
    # The clock shows the time of the last shutdown, far behind or ahead.
    second = Box(tmp_path, "2026-06-01 20:00", synchronized=False)
    second.reminders.add("timer", seconds=20)
    with pytest.raises(ToolError, match="не сверены"):
        second.reminders.add("alarm", at="18:00")
    await asyncio.sleep(30)
    assert [due.entry.kind for _, due in second.rang] == ["timer"]
    second.clock.shift, second.clock.set = moment("2026-06-01 12:59"), True
    await asyncio.sleep(40)
    assert [due.entry.kind for _, due in second.rang] == ["timer", "reminder"]
    assert not second.rang[1][1].missed
    second.reminders.add("alarm", at="18:00")


def test_without_a_network_the_clock_is_trusted_later(tmp_path, caplog):
    @scenario
    async def run():
        box = Box(tmp_path, synchronized=False)
        box.memory.set("reminders", [{"number": 7, "kind": "reminder", "text": "x", "due": moment("2026-06-01 12:01"),
                                      "at": "", "days": []}])
        box.reminders._load()
        await asyncio.sleep(TRUST_SECONDS - 10)
        assert not box.rang and "not synchronised" not in caplog.text
        await asyncio.sleep(20)
        assert box.times == [TRUST_SECONDS] and "not synchronised" in caplog.text
    run()


def test_dst():
    everyday = range(7)
    # 2:30 does not exist on this day and moves forward, the day after it is there again.
    skipped = next_time("02:30", everyday, moment("2026-03-28 12:00"))
    assert local(skipped) == "2026-03-29 03:30"
    assert local(next_time("02:30", everyday, skipped)) == "2026-03-30 02:30"
    # 2:30 comes twice and rings once.
    first = next_time("02:30", everyday, moment("2026-10-24 12:00"))
    assert local(first) == "2026-10-25 02:30"
    assert next_time("02:30", everyday, first) - first == 25 * HOUR
    # The hour on the wall stays, whatever the number of hours between.
    assert next_time("07:00", everyday, moment("2026-03-28 07:00")) - moment("2026-03-28 07:00") == 23 * HOUR
    assert next_time("07:00", everyday, moment("2026-10-24 07:00")) - moment("2026-10-24 07:00") == 25 * HOUR


@scenario
async def test_repeating_through_both_dst_changes(tmp_path):
    for start in ("2026-03-27 12:00", "2026-10-23 12:00"):
        box = Box(tmp_path, start)
        box.clock.shift -= box.clock.monotonic()
        rang = []
        box.reminders._on_due = lambda due: rang.append(local(box.clock.time())[-5:])
        box.reminders.add("alarm", at="07:00", days=range(7))
        await asyncio.sleep(4 * DAY)
        assert rang == ["07:00"] * 4
        box.reminders.cancel_all()
        box.stop()


@scenario
async def test_cancelled_while_it_waits_to_be_said(tmp_path):
    box = Box(tmp_path, finish=False)
    box.reminders.add("timer", seconds=5)
    box.reminders.add("alarm", at="12:01", days=[0])
    await asyncio.sleep(70)
    timer, alarm = (due for _, due in box.rang)
    assert timer.wanted() and alarm.wanted()
    box.reminders.cancel(1)
    assert not timer.wanted()
    assert box.reminders.cancel_all() == 1 and not alarm.wanted()
    timer.done()  # harmless
    with pytest.raises(ToolError):
        box.reminders.cancel(1)


@scenario
async def test_limits_and_wrong_values(tmp_path):
    box = Box(tmp_path)
    add = box.reminders.add
    for kind, text, options in [
            ("melody", "", {"seconds": 5}), ("reminder", " ", {"seconds": 5}), ("timer", "x" * 301, {"seconds": 5}),
            ("timer", "", {}), ("timer", "", {"seconds": 5, "at": "12:00"}), ("timer", "", {"seconds": 0}),
            ("timer", "", {"seconds": float("nan")}), ("timer", "", {"seconds": 1e12}),
            ("timer", "", {"seconds": True}),
            ("timer", "", {"seconds": 5, "days": [1]}), ("alarm", "", {"at": "25:00"}), ("alarm", "", {"at": "утром"}),
            ("alarm", "", {"at": "07:00", "days": [7]}), ("alarm", "", {"at": "07:00", "day": "завтра"}),
            ("alarm", "", {"at": "11:00", "day": "2026-06-01"}), ("alarm", "", {"at": "11:00", "day": "0001-01-01"}),
            ("alarm", "", {"at": "11:00", "day": "9999-12-31"}),
            ("alarm", "", {"at": "07:00", "day": "2026-06-02", "days": [1]})]:
        with pytest.raises(ToolError):
            add(kind, text, **options)
    assert not box.reminders.list()
    for _ in range(MAX_TASKS):
        add("task", "x" * 300, seconds=100)
    with pytest.raises(ToolError, match="заданий"):
        add("task", "x", seconds=100)
    for _ in range(MAX_ENTRIES - MAX_TASKS):
        add("timer", seconds=100)
    with pytest.raises(ToolError, match="30 записей"):
        add("timer", seconds=100)


@scenario
async def test_failed_saving_is_reported(tmp_path):
    box = Box(tmp_path / "missing")
    box.reminders.add("timer", seconds=5)
    assert not box.reminders.saved
    (tmp_path / "missing").mkdir()
    box.reminders.add("timer", seconds=5)
    assert box.reminders.saved


@scenario
async def test_damaged_memory_is_ignored(tmp_path):
    good = {"number": 3, "kind": "timer", "text": "", "due": moment("2026-06-01 12:01"), "at": "", "days": []}
    Memory(tmp_path / "memory.json").set("reminders", [
        1, {"number": 1}, good, {**good, "number": 4, "days": [9], "at": "07:00"}, {**good, "days": [1], "at": "x"}])
    box = Box(tmp_path)
    assert [entry.number for entry in box.reminders.list()] == [3]
