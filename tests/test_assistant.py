"""The state machine with in-memory fakes: every state, every way out of it."""
import asyncio

from pibox_voice.assistant import TONE_NOTHING, Assistant, State
from pibox_voice.config import Config
from pibox_voice.errors import AgentUnavailable, KeyRejected, NetworkError
from pibox_voice.player import Player, Track

FRAME = bytes(640)


class Wake:
    phrase, hit, resets, fed = "test", False, 0, 0

    def feed(self, frame):
        self.fed += 1
        hit, self.hit = self.hit, False
        return hit

    def reset(self):
        self.resets += 1


class Stt:
    text, error, delay = "Вопрос", None, 0.0

    async def transcribe(self, pcm):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.text


class Agent:
    def __init__(self):
        self.deltas, self.delay, self.error = ["Первый ответ готов. ", "Второй тоже готов."], 0.0, None
        self.asked, self.stops, self.down = [], 0, False

    async def ask(self, text, session_id):
        self.asked.append((text, session_id))
        for delta in self.deltas:
            await asyncio.sleep(self.delay)
            yield delta
        if self.error:
            raise self.error

    async def stop(self):
        self.stops += 1

    async def health(self):
        if self.down:
            raise AgentUnavailable("starting")


class Tts:
    def __init__(self):
        self.spoken, self.error = [], None

    async def prepare(self):
        pass

    async def synthesize(self, text):
        if self.error:
            raise self.error
        self.spoken.append(text)
        yield b"\1\0" * 100

    async def close(self):
        pass


class Speaker:
    def __init__(self):
        self.played, self.stops, self.seconds = [], 0, 0.0

    async def play(self, pcm, rate=24000):
        self.played.append(pcm)

    async def play_stream(self, chunks, rate, on_start=None):
        async for _ in chunks:
            if on_start:
                on_start()
                on_start = None
            await asyncio.sleep(self.seconds)

    def stop(self):
        self.stops += 1


class Leds:
    def __init__(self):
        self.shown = [None]

    def show(self, *active):
        active = "+".join(active) or None
        if active != self.shown[-1]:
            self.shown.append(active)


class Recorder:
    """The test decides when recording ends."""
    outcome = None

    def __init__(self, config, no_speech_seconds):
        self.limit = no_speech_seconds
        World.recorders.append(self)

    def feed(self, frame):
        return self.outcome is not None

    def result(self):
        return self.outcome or None


class World:
    recorders = []

    def __init__(self, **settings):
        World.recorders = []
        self.wake, self.stt, self.agent, self.tts, self.speaker = Wake(), Stt(), Agent(), Tts(), Speaker()
        self.leds = Leds()
        config = Config(**{"tail_seconds": 0.0, "waiting_tone_seconds": 0.02, **settings})
        self.player = Player(self.speaker, 50)
        self.box = Assistant(config, self.wake, self.stt, self.agent, self.tts, self.speaker, self.player, self.leds,
                             Recorder)

    async def until(self, condition):
        for _ in range(1000):
            if condition():
                return
            await asyncio.sleep(0.001)
        raise AssertionError(f"timeout in {self.box.state}")

    async def state(self, state):
        await self.until(lambda: self.box.state is state)

    async def listening(self, number=1):
        await self.until(lambda: len(World.recorders) == number and self.box._recorder)

    async def say(self, number=1, audio=b"pcm"):
        await self.listening(number)
        World.recorders[-1].outcome = audio
        self.box.on_frame(FRAME)


def scenario(function):
    def test():
        asyncio.run(asyncio.wait_for(function(), 10))
    test.__name__ = function.__name__
    return test


@scenario
async def test_wake_word_question_answer_followup_idle():
    world = World()
    world.box.on_frame(FRAME)
    assert world.box.state is State.IDLE
    world.wake.hit = True
    world.box.on_frame(FRAME)
    assert world.box.state is State.LISTENING
    await world.say()
    await world.say(2)  # a follow-up without the wake word
    await world.listening(3)
    assert [recorder.limit for recorder in World.recorders] == [6.0, 6.0, 6.0]
    assert world.tts.spoken == ["Первый ответ готов.", "Второй тоже готов."] * 2
    assert len({session for _, session in world.agent.asked}) == 1
    await world.say(3, b"")  # silence
    await world.state(State.IDLE)
    assert world.wake.resets == 1 and len(world.agent.asked) == 2


@scenario
async def test_leds_follow_the_conversation():
    world = World()
    world.box.on_button()
    await world.say()
    await world.listening(2)
    await world.say(2, b"")
    await world.state(State.IDLE)
    assert world.leds.shown == [None, "listen", "think", None, "listen", None]
    world.agent.delay = 5
    world.box.on_button()
    await world.say(3)
    await world.until(lambda: world.leds.shown[-1] == "think")
    world.box.on_button()  # cancelled: off at once
    assert world.leds.shown[-1] is None


@scenario
async def test_leds_blink_twice_a_second_until_hermes_is_ready():
    world = World()
    world.agent.down = True
    shown, loop = world.leds.shown, asyncio.get_running_loop()
    watching = asyncio.create_task(world.box.watch_agent(0.01, 0.01))
    await world.until(lambda: len(shown) == 2)
    started = loop.time()
    await asyncio.sleep(1.1)
    assert shown == [None, "listen+think", None, "listen+think", None, "listen+think"]
    assert 1.0 < loop.time() - started < 1.24
    world.box.on_button()  # a conversation takes the LEDs over
    await world.listening()
    await asyncio.sleep(0.6)
    assert shown[-2:] == [None, "listen"]
    world.box.on_button()
    await asyncio.sleep(0.6)
    assert "listen+think" in shown[-2:]
    world.agent.down = False
    await asyncio.sleep(0.1)
    count = len(shown)
    await asyncio.sleep(0.6)
    assert shown[-1] is None and len(shown) == count
    world.agent.down = True  # Hermes restarted
    await asyncio.sleep(0.1)
    assert shown[-1] == "listen+think"
    watching.cancel()
    await asyncio.sleep(0.01)
    assert shown[-1] is None


@scenario
async def test_no_followup_when_disabled():
    world = World(followup_seconds=0)
    world.box.on_button()
    await world.say()
    await world.state(State.IDLE)
    assert len(World.recorders) == 1 and world.tts.spoken


@scenario
async def test_button_while_listening():
    world = World()
    world.box.on_button()
    await world.listening()
    world.box.on_button()
    assert world.box.state is State.IDLE
    await asyncio.sleep(0.01)
    assert not world.agent.asked


@scenario
async def test_button_while_transcribing():
    world = World()
    world.stt.delay = 5
    world.box.on_button()
    await world.say()
    await world.state(State.THINKING)
    world.box.on_button()
    assert world.box.state is State.IDLE
    await asyncio.sleep(0.01)
    assert not world.agent.asked


@scenario
async def test_button_while_waiting_for_the_agent():
    world = World()
    world.agent.delay = 5
    world.box.on_button()
    await world.say()
    await world.until(lambda: world.agent.asked)
    assert world.box.state is State.THINKING
    world.box.on_button()
    assert world.box.state is State.IDLE and world.speaker.stops == 1
    await world.until(lambda: world.agent.stops == 1)


@scenario
async def test_button_while_speaking_then_a_new_question():
    world = World()
    world.speaker.seconds = 5
    world.box.on_button()
    await world.say()
    await world.state(State.SPEAKING)
    world.box.on_button()
    assert world.box.state is State.IDLE and world.speaker.stops == 1
    world.box.on_button()  # at once, while the old task is still unwinding
    await world.listening(2)
    assert world.box.state is State.LISTENING and world.agent.stops == 1


@scenario
async def test_microphone_is_ignored_while_thinking_and_speaking():
    world = World()
    world.agent.delay, world.speaker.seconds = 0.02, 0.05
    world.box.on_button()
    await world.say()
    for state in (State.THINKING, State.SPEAKING):
        await world.state(state)
        fed = world.wake.fed
        world.wake.hit = True
        world.box.on_frame(FRAME)
        assert world.wake.fed == fed and world.box.state is state


@scenario
async def test_waiting_tones():
    world = World()
    world.agent.delay = 0.1
    world.box.on_button()
    await world.say()
    await world.state(State.SPEAKING)
    heard = len(world.speaker.played)
    assert heard >= 4  # listen, heard, and at least two waiting tones
    await world.listening(2)
    assert len(world.speaker.played) == heard + 1


@scenario
async def test_empty_transcript_is_not_sent():
    world = World()
    world.stt.text = " ... "
    world.box.on_button()
    await world.say()
    await world.state(State.IDLE)
    assert not world.agent.asked and world.speaker.played[-1] == TONE_NOTHING


@scenario
async def test_errors_are_spoken_and_end_in_idle():
    for target, error in (("stt", NetworkError("x")), ("stt", KeyRejected("x")),
                          ("agent", AgentUnavailable("x")), ("tts", NetworkError("x"))):
        world = World()
        getattr(world, target).error = error
        world.box.on_button()
        await world.say()
        await world.until(lambda: len(world.speaker.played[-1]) > 20000)  # a recorded phrase, not a beep
        await world.state(State.IDLE)


@scenario
async def test_long_answer_is_cut_and_the_run_is_stopped():
    world = World(max_answer_chars=100)
    world.agent.deltas = ["Очередное предложение ответа. "] * 50
    world.box.on_button()
    await world.say()
    await world.listening(2)
    assert len(world.tts.spoken) == 5 and "Остальное" in world.tts.spoken[-1]
    assert world.agent.stops == 1


@scenario
async def test_new_session_after_idle_time():
    world = World(session_idle_minutes=0)
    world.box.on_button()
    await world.say()
    await world.say(2)
    await world.listening(3)
    assert len({session for _, session in world.agent.asked}) == 2


@scenario
async def test_music_waits_for_the_conversation_and_skips_the_followup():
    world = World()
    world.speaker.seconds = 0.001
    ask = world.agent.ask

    async def starts_music(text, session_id):
        world.player.play([Track("/missing.wav", "song", 100.0)])
        async for delta in ask(text, session_id):
            yield delta
    world.agent.ask = starts_music
    world.box.on_button()
    await world.say()
    await world.state(State.SPEAKING)
    assert world.player.active and world.player._task is None
    await world.state(State.IDLE)
    assert len(World.recorders) == 1 and world.player._task  # no second recording
    world.wake.hit = True
    world.box.on_frame(FRAME)  # the wake word works over the music and silences it
    assert world.box.state is State.LISTENING and world.player.active and world.player._task is None
    world.box.on_button()  # the button stops everything
    assert not world.player.track
    await world.box.close()


@scenario
async def test_every_phrase_is_counted_for_confirmations():
    world = World(followup_seconds=5)
    world.box.on_button()
    await world.say(1)
    await world.listening(2)
    assert world.box.heard == (1, "Вопрос")
    world.stt.text = "Подтверждаю"
    await world.say(2)
    await world.listening(3)
    assert world.box.heard == (2, "Подтверждаю")
    await world.box.close()
