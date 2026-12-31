"""The timer tools: what the model gives them and what it gets back."""
import asyncio

import pytest
from test_reminders import Box, berlin  # noqa: F401 (the time zone is a fixture)
from virtual_time import scenario

from pibox_voice.errors import ToolError
from pibox_voice.tools.timers import TimerTools


def tools(box, conversing=True):
    return TimerTools(box.reminders, lambda: conversing)


@scenario
async def test_countdown_and_time_of_day(tmp_path):
    group = tools(Box(tmp_path))
    assert await group.timer_set("timer", seconds=90) == {
        "set": {"number": 1, "kind": "timer", "due": "2026-06-01 12:01:30, понедельник", "seconds_left": 90},
        "now": "2026-06-01 12:00:00, понедельник"}
    # Models like to fill in everything, with nothing.
    created = await group.timer_set("reminder", seconds=0, time="09:00", date="", days=[], text="чай")
    assert created["set"]["due"] == "2026-06-02 09:00:00, вторник" and created["set"]["text"] == "чай"


@scenario
async def test_days_begin_with_one_on_monday(tmp_path):
    group = tools(Box(tmp_path))
    created = await group.timer_set("alarm", time="07:00", days=[7, 1])
    assert created["set"]["days"] == [1, 7] and created["set"]["due"].endswith("воскресенье")
    for days in ([0], [8], ["1"], [True]):
        with pytest.raises(ToolError, match="от 1"):
            await group.timer_set("alarm", time="07:00", days=days)


@scenario
async def test_list_cancel_and_recent(tmp_path):
    box = Box(tmp_path)
    group = tools(box)
    await group.timer_set("timer", seconds=10, text="паста")
    for seconds in (100, 200, 300):
        await group.timer_set("timer", seconds=seconds)
    await asyncio.sleep(40)
    listed = await group.timers("list")
    assert [entry["number"] for entry in listed["entries"]] == [2, 3, 4] and listed["now"]
    assert listed["recent"] == [{"kind": "timer", "text": "паста", "seconds_ago": 30}]
    assert (await group.timers("cancel", 3))["cancelled"]["number"] == 3
    assert (await group.timers("cancel_all"))["cancelled"] == 2
    for action, number in (("cancel", 3), ("cancel", None), ("snooze", None)):
        with pytest.raises(ToolError):
            await group.timers(action, number)


@scenario
async def test_refusal_without_a_conversation(tmp_path):
    box = Box(tmp_path)
    group = tools(box, conversing=False)
    with pytest.raises(ToolError, match="только во время разговора"):
        await group.timer_set("timer", seconds=5)
    assert not box.reminders.list() and (await group.timers("list"))["entries"] == []


@scenario
async def test_problems_are_told_to_the_model(tmp_path):
    group = tools(Box(tmp_path / "missing", synchronized=False))
    created = await group.timer_set("timer", seconds=60)
    assert "не удалось записать" in created["problem"] and "не сверены" in created["clock"]
    assert "problem" in await group.timers("cancel_all") and "problem" not in await group.timers("list")
