"""Alerts and scheduled tasks in every state of the assistant, in virtual time."""
import asyncio

import pytest
import test_assistant
from test_assistant import FRAME, Tts, spoke_an_error
from virtual_time import scenario

from pibox_voice.errors import AgentUnavailable, NetworkError, SpeakerError
from pibox_voice.music.player import Player, Track
from pibox_voice.pcm import SPEECH_RATE
from pibox_voice.status import State
from pibox_voice.voice.assistant import TONE_ALERT, TONE_LISTEN, TONE_WAIT, Alert

WORDS = b"\1\0" * SPEECH_RATE  # one second


class Speaker:
    """Takes as long as the sound lasts, one sound at a time, and remembers when each of them began."""

    def __init__(self):
        self.lock, self.sounds, self.floors, self.error = asyncio.Lock(), [], [], None

    @property
    def busy(self):
        return self.lock.locked()

    async def play(self, pcm, rate=SPEECH_RATE, floor=0):
        async def once():
            yield pcm
        await self.play_stream(once(), rate, floor=floor)

    async def play_stream(self, chunks, rate, on_start=None, floor=0):
        async for pcm in chunks:
            async with self.lock:
                if self.error:
                    raise self.error
                if on_start:
                    on_start()
                    on_start = None
                self.sounds.append((asyncio.get_running_loop().time(), pcm))
                self.floors.append(floor)
                await asyncio.sleep(len(pcm) / 2 / rate)

    def stop(self):
        pass

    def count(self, pcm):
        return sum(sound == pcm for _, sound in self.sounds)

    @property
    def played(self):
        return [pcm for _, pcm in self.sounds]


class Speech(Tts):
    hang = closing = 0
    closed = 0

    async def synthesize(self, text):
        await asyncio.sleep(self.hang)
        if self.error:
            raise self.error
        self.spoken.append((asyncio.get_running_loop().time(), text))
        yield WORDS

    async def close(self):
        await asyncio.sleep(self.closing)
        self.closed = asyncio.get_running_loop().time()

    @property
    def texts(self):
        return [text for _, text in self.spoken]


class World(test_assistant.World):
    def __init__(self, *watchers, **settings):
        super().__init__(*watchers, waiting_tone_seconds=4, **settings)
        self.speaker = self.box._speaker = Speaker()
        self.tts = self.box._tts = Speech()
        self.player = self.box._player = Player(self.speaker, 50)
        self.ended = []
        self.box._agent_answers = True  # as after the first check by watch_agent()

    def alert(self, text="Таймер", **options):
        alert = Alert(text, on_end=lambda: self.ended.append(text), **options)
        self.box.announce(alert)
        return alert

    async def until(self, condition):
        for _ in range(100_000):
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"timeout in {self.box.state}")

    def music(self):
        """An endless track that makes no sound of its own."""
        async def run():
            await asyncio.Event().wait()
        self.player._run = run
        self.player.play([Track("/song.wav", "song", 100.0)])

    @property
    def music_plays(self):
        return self.player._task is not None

    async def pause(self):
        """Until the wake word is listened for between the repeats."""
        await self.until(lambda: self.box._pausing)

    async def thinking(self, seconds):
        self.agent.delay = seconds
        self.box.on_button()
        await self.say()
        await self.until(lambda: self.agent.asked)


def now():
    return asyncio.get_running_loop().time()


@pytest.mark.parametrize("music", [False, True])
def test_idle(music):
    @scenario
    async def run():
        world = World()
        if music:
            world.music()
        world.alert("Чай готов")
        assert world.box.state is State.ALERTING and not world.music_plays
        await world.state(State.IDLE)
        assert world.speaker.played == [TONE_ALERT, WORDS] and world.speaker.floors == [50, 50]
        assert world.tts.texts == ["Чай готов"] and world.ended == ["Чай готов"]
        assert world.music_plays is music and world.tts.closed
        await world.box.close()
    run()


@scenario
async def test_repeats():
    world = World()
    world.alert("Напоминание", times=2)
    await world.state(State.IDLE)
    assert world.speaker.played == [TONE_ALERT, WORDS] * 2
    world.speaker.sounds.clear()
    started = now()
    world.alert(urgent=True, times=0)
    await world.state(State.IDLE)
    assert 290 < max(when for when, _ in world.speaker.sounds) - started <= 301
    assert world.speaker.count(TONE_ALERT) == world.speaker.count(WORDS) > 30
    assert world.tts.texts == ["Напоминание", "Таймер"]  # the words are synthesized once
    assert world.ended == ["Напоминание", "Таймер"]


@scenario
async def test_listening_with_and_without_urgency():
    for urgent in (True, False):
        world = World()
        world.box.on_button()
        await world.listening()
        started = now()
        world.alert(urgent=urgent)
        await asyncio.sleep(19)
        assert world.box.state is State.LISTENING and not world.speaker.count(TONE_ALERT)
        await asyncio.sleep(2)
        assert world.box.state is (State.ALERTING if urgent else State.LISTENING)
        if urgent:
            assert world.speaker.sounds[-1][0] - started == pytest.approx(20, abs=1)
        await world.box.close()


@scenario
async def test_speaking_with_and_without_urgency():
    for urgent in (True, False):
        world = World()
        world.agent.deltas = ["Очередное предложение ответа. "] * 5
        world.box.on_button()
        await world.say()
        await world.state(State.SPEAKING)
        world.alert(urgent=urgent)
        await world.until(lambda: world.box.state is not State.SPEAKING)
        assert world.speaker.count(WORDS) == 5  # the answer was not cut
        # An urgent one does not wait for a follow-up question, the other one lets the user ask it.
        assert world.box.state is (State.ALERTING if urgent else State.LISTENING)
        if not urgent:
            await world.say(2, b"")
            await world.state(State.ALERTING)
        await world.state(State.IDLE)
        assert world.tts.texts[-1] == "Таймер"


@scenario
async def test_long_answer_is_interrupted_and_its_speech_is_closed_first():
    world = World()
    world.agent.deltas = ["Очередное предложение ответа. "] * 40
    world.tts.closing = 2
    world.music()
    world.box.on_button()
    await world.say()
    await world.state(State.SPEAKING)
    started = now()
    world.alert(urgent=True)
    await world.state(State.ALERTING)
    interrupted = now()
    assert interrupted - started == pytest.approx(20, abs=0.1) and world.player.active
    await world.until(lambda: world.tts.texts[-1] == "Таймер")
    assert world.tts.spoken[-1][0] >= interrupted + 2
    await world.state(State.IDLE)
    assert world.agent.stops == 1 and world.music_plays
    await world.box.close()


@scenario
async def test_thinking_gets_a_tone_at_once_if_urgent():
    for urgent in (True, False):
        world = World()
        await world.thinking(100)
        started = now()
        world.alert(urgent=urgent)
        await asyncio.sleep(0.1)  # after the tone that confirms the question
        assert world.speaker.count(TONE_ALERT) == urgent and world.box.state is State.THINKING
        if urgent:
            await world.state(State.ALERTING)
            assert now() - started == pytest.approx(20, abs=0.1) and world.agent.stops == 1
        else:
            await asyncio.sleep(60)
            assert world.box.state is State.THINKING
        await world.box.close()


@scenario
async def test_queue_puts_urgent_ones_first():
    world = World()
    for text, urgent in (("a", False), ("b", False), ("c", True), ("d", True)):
        world.alert(text, urgent=urgent)
    await world.until(lambda: len(world.ended) == 4)
    assert world.ended == ["a", "c", "d", "b"]
    await world.state(State.IDLE)


@scenario
async def test_button_dismisses_only_the_current_alert():
    world = World()
    world.music()
    world.alert("a", urgent=True, times=0)
    world.alert("b", urgent=True, times=0)
    await world.until(lambda: "a" in world.tts.texts)
    world.box.on_button()
    assert world.ended == ["a"] and world.box.state is State.ALERTING
    await world.until(lambda: "b" in world.tts.texts)
    world.box.on_button()
    assert world.ended == ["a", "b"] and world.box.state is State.IDLE
    assert world.music_plays and not world.agent.stops
    world.box.on_button()
    world.box.on_button()  # in a conversation it still means silence
    assert not world.player.active


@scenario
async def test_urgent_alerts_take_turns():
    world = World()
    world.alert("a", urgent=True, times=0)
    await asyncio.sleep(100)
    world.alert("b", urgent=True, times=0)
    asked = now()
    await world.until(lambda: "b" in world.tts.texts)
    assert now() - asked < 10  # not after five minutes
    said, sound = [], world.box._sound

    async def spy(alert):
        said.append((alert.text, now()))
        return await sound(alert)
    world.box._sound = spy
    await world.until(lambda: "a" in world.ended)
    assert now() == pytest.approx(300, abs=15)
    assert [text for text, _ in said[:4]] in (["a", "b"] * 2, ["b", "a"] * 2)
    await world.state(State.IDLE)
    assert world.ended == ["a", "b"] and now() == pytest.approx(400, abs=15)
    assert max(when for _, when in said) - asked < 310 and world.tts.texts == ["a", "b"]


@scenario
async def test_one_of_several_is_dismissed():
    world = World()
    world.alert("a", urgent=True, times=0)
    world.alert("b", urgent=True, times=0)
    await world.until(lambda: "b" in world.tts.texts)
    await world.pause()
    world.box.on_button()  # the pause after "b" belongs to it
    assert world.ended == ["b"] and world.box.state is State.ALERTING
    await asyncio.sleep(60)
    await world.pause()
    world.box.on_button()
    assert world.ended == ["b", "a"] and world.box.state is State.IDLE


@scenario
async def test_urgent_alert_cuts_in_between_the_repeats_of_a_reminder():
    world = World()
    world.alert("чай", times=2)
    await world.pause()
    world.alert("таймер", urgent=True, times=2)
    await world.state(State.IDLE)
    assert world.tts.texts == ["чай", "таймер"] and world.ended == ["таймер", "чай"]
    assert world.speaker.count(TONE_ALERT) == 4


@scenario
async def test_wake_word_between_repeats_starts_a_conversation():
    world = World()
    world.music()
    world.alert(urgent=True, times=0)
    world.alert("следующий", urgent=True)
    fed = world.wake.fed
    await asyncio.sleep(0.1)  # our own tone
    world.wake.hit = True
    world.box.on_frame(FRAME)
    await world.until(lambda: world.tts.spoken)  # and our own words
    world.box.on_frame(FRAME)
    assert world.wake.fed == fed and world.box.state is State.ALERTING
    await world.pause()
    world.box.on_frame(FRAME)
    assert world.box.state is State.LISTENING and world.ended == ["Таймер"]
    await world.say()
    await world.until(lambda: world.agent.asked)
    assert world.box.heard == (1, "Вопрос") and world.speaker.count(TONE_LISTEN) == 1
    await world.until(lambda: len(world.ended) == 2)  # the other one waited for the end of the conversation
    await world.state(State.IDLE)
    assert world.music_plays
    await world.box.close()


@scenario
async def test_tail_of_our_own_sound_is_not_listened_to():
    world = World()
    world.box._config = type(world.box._config)(tail_seconds=0.5)
    world.alert(times=2)
    await world.pause()
    resets = world.wake.resets
    assert resets == 1
    world.box.on_frame(FRAME)
    assert not world.wake.fed
    await asyncio.sleep(0.5)
    world.box.on_frame(FRAME)
    assert world.wake.fed == 1


@scenario
async def test_failing_speech_is_tried_again_after_the_tone():
    world = World()
    world.tts.error = NetworkError("x")
    world.alert(urgent=True, times=0)
    await world.until(lambda: world.speaker.count(TONE_ALERT) == 3)
    world.tts.error = None
    await world.until(lambda: world.speaker.count(TONE_ALERT) == 4)
    assert world.speaker.count(WORDS) == 1 and not world.box.status.error
    await world.box.close()


@scenario
async def test_hanging_speech_leaves_the_tone_and_shows_an_error():
    world = World()
    world.tts.hang = 1000
    started = now()
    world.alert(times=2)
    assert world.box.state is State.ALERTING
    await world.state(State.IDLE)
    assert world.speaker.played == [TONE_ALERT] * 2 and 21 < now() - started < 23  # twice 8 s and a pause
    assert world.box.status.error and world.ended == ["Таймер"]
    await asyncio.sleep(5.1)
    assert not world.box.status.error


@scenario
async def test_broken_speaker_is_shown_and_everything_goes_on():
    world = World()
    world.speaker.error = SpeakerError("no sound card")
    world.alert(times=2)
    await world.until(lambda: world.leds.shown[-1] == "listen")
    await asyncio.sleep(0.3)
    assert world.leds.shown[-2:] == ["listen", None]
    await world.state(State.IDLE)
    assert world.box.status.error and world.ended
    world.speaker.error = None
    world.alert()
    await world.state(State.IDLE)
    assert world.speaker.count(WORDS) == 1
    await world.box.close()


@scenario
async def test_alert_leaves_the_conversation_as_it_was():
    world = World()
    world.box.on_button()
    await world.say()
    await world.say(2, b"")
    await world.state(State.IDLE)
    box = world.box
    before = box.heard, box._session_id, box._last_turn, box.status.question, box.status.answer
    world.alert(times=2)
    await world.state(State.IDLE)
    assert before == (box.heard, box._session_id, box._last_turn, box.status.question, box.status.answer)
    box.perform("Погода")
    await world.state(State.IDLE)
    assert before[:3] == (box.heard, box._session_id, box._last_turn)


@scenario
async def test_closing_during_an_alert():
    world = World()
    world.alert("a", urgent=True, times=0)
    world.alert("b")
    world.alert("c", later=True)
    await world.until(lambda: world.tts.spoken)
    await world.box.close()
    sounds = len(world.speaker.sounds)
    world.alert("d")
    await asyncio.sleep(60)
    assert world.box.state is State.IDLE and len(world.speaker.sounds) == sounds
    assert not world.ended  # they are still to be said after the restart


@scenario
async def test_missed_alert_waits_for_a_conversation():
    world = World()
    world.alert("ночью", later=True)
    await asyncio.sleep(1000)
    assert world.box.state is State.IDLE and not world.speaker.sounds
    world.box.on_button()
    await world.say(1, b"")
    await world.state(State.ALERTING)
    await world.state(State.IDLE)
    assert world.ended == ["ночью"]


@scenario
async def test_alert_cancelled_by_the_conversation_is_not_said():
    world = World()
    wanted = True
    await world.thinking(1)
    world.alert(urgent=True, wanted=lambda: wanted)
    wanted = False
    await world.listening(2)  # and it does not shorten the conversation either
    await world.say(2, b"")
    await world.state(State.IDLE)
    assert "Таймер" not in world.tts.texts and not world.ended


def test_failing_handler_of_the_end_is_logged(caplog):
    @scenario
    async def run():
        world = World()

        def broken():
            raise RuntimeError("cannot save")
        world.box.announce(Alert("x", on_end=broken))
        await world.state(State.IDLE)
    run()
    assert "cannot save" in caplog.text


@scenario
async def test_scheduled_task():
    world = World()
    world.music()
    world.agent.delay = 10
    states = []
    world.box._watchers += (lambda status: states.append(status.state),)
    world.box.perform("Погода", lambda: world.ended.append("task"))
    await world.state(State.IDLE)
    assert list(dict.fromkeys(states)) == [State.THINKING, State.SPEAKING, State.IDLE]
    assert world.speaker.played == [WORDS] * 2  # no tones
    assert world.tts.texts == ["Первый ответ готов.", "Второй тоже готов."]
    (text, session), = world.agent.asked
    assert text == "Погода" and session.startswith("pibox-task-") and world.box.heard == (0, "")
    assert world.ended == ["task"] and world.music_plays and not world.recorders
    await world.box.close()


@scenario
async def test_scheduled_task_waits_for_idle():
    world = World()
    await world.thinking(1)
    world.box.perform("Погода")
    await world.listening(2)
    assert len(world.agent.asked) == 1
    await world.say(2, b"")
    await world.until(lambda: len(world.agent.asked) == 2)
    assert world.agent.asked[1][0] == "Погода" and not world.speaker.count(TONE_WAIT)
    await world.box.close()


@scenario
async def test_scheduled_task_waits_for_hermes_to_start():
    world = World()
    world.box._agent_answers, world.agent.down = False, True
    world.box.perform("Погода", lambda: world.ended.append("task"))  # before the first check of Hermes
    watching = asyncio.create_task(world.box.watch_agent())
    await asyncio.sleep(120)
    assert world.box.state is State.IDLE and not world.agent.asked and not world.speaker.sounds
    world.alert()  # does not wait with it
    await world.state(State.IDLE)
    assert world.ended == ["Таймер"]
    world.agent.down = False
    await world.until(lambda: "task" in world.ended)
    assert len(world.agent.asked) == 1 and now() < 140 and not world.box.status.error
    await asyncio.sleep(1000)
    assert len(world.agent.asked) == 1
    watching.cancel()


@scenario
async def test_scheduled_task_gives_up_waiting_for_hermes():
    world = World()
    world.box._agent_answers, world.agent.down = False, True
    world.agent.deltas, world.agent.error = [], AgentUnavailable("x")
    watching = asyncio.create_task(world.box.watch_agent())
    world.box.perform("Погода", lambda: world.ended.append("task"))
    await asyncio.sleep(599)
    assert not world.speaker.sounds and not world.ended
    await asyncio.sleep(1000)
    assert len(world.speaker.sounds) == 1 and spoke_an_error(world) and world.ended == ["task"]
    watching.cancel()


@scenario
async def test_only_the_users_own_question_is_a_conversation():
    world = World()
    seen = []
    ask = world.agent.ask

    def spy(text, session_id):
        seen.append(world.box.conversing)
        return ask(text, session_id)
    world.agent.ask = spy
    assert not world.box.conversing
    world.box.on_button()
    await world.say()
    await world.state(State.SPEAKING)
    assert world.box.conversing
    await world.say(2, b"")
    await world.state(State.IDLE)
    world.box.perform("Погода")
    await world.state(State.SPEAKING)
    assert not world.box.conversing
    await world.state(State.IDLE)
    assert seen == [True, False]


@scenario
async def test_button_stops_a_scheduled_task():
    world = World()
    world.agent.delay = 100
    world.box.perform("Погода", lambda: world.ended.append("task"))
    await world.until(lambda: world.agent.asked)
    world.box.on_button()
    assert world.box.state is State.IDLE and world.ended == ["task"]
    await asyncio.sleep(1000)
    assert world.agent.stops == 1 and not world.speaker.sounds


@scenario
async def test_scheduled_task_without_the_agent_says_an_error_once():
    world = World()
    world.agent.deltas, world.agent.error = [], AgentUnavailable("x")
    world.box.perform("Погода", lambda: world.ended.append("task"))
    await world.state(State.IDLE)
    await asyncio.sleep(1000)
    assert len(world.speaker.sounds) == 1 and spoke_an_error(world) and world.ended == ["task"]
