"""The state machine: IDLE -> LISTENING -> THINKING -> SPEAKING -> LISTENING ... -> IDLE.

Alerts and scheduled tasks start by themselves: IDLE -> ALERTING -> IDLE and IDLE -> THINKING -> SPEAKING -> IDLE.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import traceback
import uuid
import wave
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass, field, replace
from typing import Protocol

from ..config import ROOT, Config
from ..errors import VoiceError
from ..music.player import Player
from ..pcm import SPEECH_RATE, tone
from ..speech.stt import Transcriber
from ..speech.tts import Synthesizer
from ..status import State, Status, Watcher
from .recorder import Recorder
from .text import SentenceSplitter, cut_notice, is_stop
from .wake import WakeWord

log = logging.getLogger(__name__)

ASSETS = ROOT / "assets"
TONE_LISTEN = tone((660, 0.07), (990, 0.09))
TONE_HEARD = tone((880, 0.06))
TONE_WAIT = tone((520, 0.05), (0, 0.07), (520, 0.05), level=0.15)
TONE_PHOTO = tone((1800, 0.03), (0, 0.04), (1300, 0.05))
TONE_NOTHING = tone((440, 0.08), (330, 0.10), level=0.2)
TONE_ALERT = tone((1050, 0.12), (0, 0.06), (1050, 0.12), (0, 0.06), (1400, 0.25), level=0.35)

ALERT_VOLUME = 50  # at least, however quiet the voice has been made
ALERT_SECONDS = 300.0  # how long a timer or an alarm repeats
ALERT_PAUSE_SECONDS = 5.0  # between repeats: time to say the wake word
ALERT_SPEECH_SECONDS = 8.0  # without a sound from the speech engine
ALERT_PATIENCE_SECONDS = 20.0  # how long an urgent alert lets a conversation go on
AGENT_START_SECONDS = 600.0  # how long a task waits for Hermes, which takes a minute or more after power-on


@dataclass(eq=False)
class Alert:
    """Something to say without being asked. The assistant keeps its progress here, so each one is used once."""
    text: str
    urgent: bool = False  # a timer or an alarm: does not wait for a long conversation to end
    times: int = 1  # how often it is said; 0 is again and again for ALERT_SECONDS
    later: bool = False  # only after the next conversation: nobody may be awake now
    on_end: Callable[[], None] = lambda: None  # it was dismissed or has been said; not called by close()
    wanted: Callable[[], bool] = lambda: True  # asked before it sounds: it may have been cancelled while waiting
    said: int = field(default=0, init=False)
    failed: bool = field(default=False, init=False)  # the last time it was said
    end: float = field(default=0, init=False)  # when to stop repeating, known once it has begun
    speech: list[bytes] = field(default_factory=list, init=False, repr=False)  # kept for the next repeats


@dataclass(eq=False)
class _Task(Alert):
    """The text is for the agent, and its answer is what will be said."""
    patient: bool = True  # waits for Hermes to start


class Agent(Protocol):
    def ask(self, text: str, session_id: str) -> AsyncIterator[str]: ...
    async def stop(self) -> None: ...
    async def health(self) -> dict: ...


async def prefetch[T](source: AsyncIterator[T], size: int) -> AsyncIterator[T]:
    """Run `source` ahead of its consumer in a task, with a bounded queue in between."""
    queue: asyncio.Queue = asyncio.Queue(size)
    end = object()

    async def pump() -> None:
        async with contextlib.aclosing(source):
            async for item in source:
                await queue.put(item)

    async def run() -> None:
        try:
            await pump()
        finally:
            if not asyncio.current_task().cancelling():
                await queue.put(end)

    task = asyncio.create_task(run())
    try:
        while (item := await queue.get()) is not end:
            yield item
        await task  # raises the source's error
    finally:
        task.cancel()
        # Not `await task`: its CancelledError could not be told from a cancellation of our own caller.
        await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # the consumer has left, nobody else needs it


class Assistant:
    def __init__(self, config: Config, wake: WakeWord, stt: Transcriber, agent: Agent, tts: Synthesizer,
                 speaker, player: Player, watchers: Iterable[Watcher] = (), recorder=Recorder) -> None:
        self._config = config
        self._wake, self._stt, self._agent, self._tts = wake, stt, agent, tts
        self._speaker, self._player, self._new_recorder = speaker, player, recorder
        self._watchers, self.status = tuple(watchers), Status()
        self._task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._recorder: Recorder | None = None
        self._recorded = asyncio.Event()
        self._muted_until = 0.0
        self._session_id = ""
        self._last_turn = float("-inf")
        self._error_timer: asyncio.TimerHandle | None = None
        self._queue: list[Alert] = []  # waiting for IDLE
        self._later: list[Alert] = []  # waiting for a conversation
        self._alert: Alert | None = None  # the one that `_task` is busy with
        self._patience: asyncio.TimerHandle | None = None
        self._pausing = False  # between the repeats of an alert the wake word is listened for
        self._unwinding: set[asyncio.Task] = set()  # what was stopped and may still be closing its speech connection
        self._closed = False
        self._agent_answers = False  # unlike `agent_ready` in the status, only after it has really been checked
        self.heard = (0, "")  # number and text of the last question: a risky action needs the user's own words

    @property
    def state(self) -> State:
        return self.status.state

    @property
    def conversing(self) -> bool:
        """The agent may be working on the user's own question now, not on a scheduled task."""
        return self.state in (State.THINKING, State.SPEAKING) and self._alert is None

    # --- inputs: both run in the event loop and never block ---

    def on_frame(self, frame: bytes) -> None:
        """20 ms from the microphone. Dropped while thinking and speaking."""
        if self.state is State.IDLE or self._pausing and self._hearing:
            if self._wake.feed(frame):
                log.info("wake word")
                if self.state is State.ALERTING:
                    self._abandon()
                self._start()
        elif self._recorder and self._hearing:
            if self._recorder.feed(frame):
                self._recorded.set()

    @property
    def _hearing(self) -> bool:
        return asyncio.get_running_loop().time() >= self._muted_until

    def on_button(self) -> None:
        log.info("button in state %s", self.state.value)
        if self.state is State.IDLE:
            self._start()
        elif self.state is State.ALERTING:  # only this alert: the music and the other alerts go on
            self._abandon()
            self._idle()
        else:
            self._cancel()

    def announce(self, alert: Alert) -> None:
        """Say it now or as soon as the conversation allows. Never blocks."""
        if self._closed:
            return
        if alert.later and self.state in (State.IDLE, State.ALERTING):
            self._later.append(alert)
            return
        self._queue.append(alert)
        if alert.urgent and self.state is State.THINKING:
            self._spawn(self._speaker.play(TONE_ALERT, floor=ALERT_VOLUME))
        self._limit_patience()
        self._next()

    def perform(self, text: str, on_end: Callable[[], None] = lambda: None,
                wanted: Callable[[], bool] = lambda: True) -> None:
        """Give the agent a scheduled task when the state is IDLE and Hermes is ready, say the answer. Never blocks."""
        task = _Task(text, on_end=on_end, wanted=wanted)
        self.announce(task)
        asyncio.get_running_loop().call_later(AGENT_START_SECONDS, self._lose_patience, task)

    def on_fault(self, active: bool) -> None:
        """A lasting fault of the microphone has begun or is over."""
        if active:
            self._recorded.set()  # _listen() must not wait for a recording that will never end
        self._update(fault=active)

    # --- state changes ---

    def _update(self, **changes) -> None:
        """The only way to change the status: tells the watchers if anything has really changed."""
        old, new = self.status, replace(self.status, recording=self._recorder is not None, **changes)
        if new == old:
            return
        if new.state is not old.state:
            log.info("%s -> %s", old.state.value, new.state.value)
        self.status = new
        for watcher in self._watchers:
            try:
                watcher(new)
            except Exception as exc:  # an output must never break the conversation
                # Without the message of the exception: it may quote the question or the answer.
                log.error("watcher %r failed: %s\n%s", watcher, type(exc).__name__,
                          "".join(traceback.format_tb(exc.__traceback__)))

    def _start(self) -> None:
        self._queue += self._later  # somebody is here to listen to them
        self._later = []
        self._run(State.LISTENING, self._guard(self._conversation))
        self._clear_error()
        self._limit_patience()

    def _run(self, state: State, activity: Coroutine) -> None:
        self._player.hold()  # the sound card is needed, and the microphone must not hear the music
        self._update(state=state)
        self._task = asyncio.create_task(activity)
        self._task.add_done_callback(self._finished)

    def _cancel(self) -> None:
        self._player.stop()  # the button and "stop" mean silence, for music too
        self._abandon()
        self._idle()

    def _abandon(self) -> None:
        """Stop what is going on. The caller decides what comes next."""
        self._clear_error()
        self._speaker.stop()
        # In the background: a slow server must not delay the next question.
        if self.state is not State.ALERTING:
            self._spawn(self._agent.stop())
        closing = {self._spawn(self._tts.close())}
        task, self._task = self._task, None
        if task:
            task.cancel()
            closing.add(task)
        self._unwinding = closing | {old for old in self._unwinding if not old.done()}
        self._pausing = False
        self._alert_ended()

    def _idle(self) -> None:
        self._recorder = None
        self._wake.reset()
        self._update(state=State.IDLE)
        self._player.release()
        self._next()

    def _finished(self, task: asyncio.Task) -> None:
        if task is self._task:  # otherwise it was cancelled and a new one may be running
            self._task = None
            self._alert_ended()
            self._idle()
        if not task.cancelled() and (error := task.exception()):
            log.error("conversation crashed", exc_info=error)

    def _spawn(self, coroutine: Coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._spawned_done)
        return task

    def _spawned_done(self, task: asyncio.Task) -> None:
        self._background.discard(task)
        if not task.cancelled() and (error := task.exception()):
            log.error("background task %s failed", task.get_coro().__qualname__, exc_info=error)

    def _show_error(self) -> None:
        """For a while; the timer is started when there is nothing more to say about the error."""
        if self._error_timer:
            self._error_timer.cancel()
        self._error_timer = asyncio.get_running_loop().call_later(self._config.error_light_seconds, self._clear_error)
        self._update(error=True)

    def _clear_error(self) -> None:
        if self._error_timer:
            self._error_timer.cancel()
            self._error_timer = None
        self._update(error=False)

    # --- alerts and scheduled tasks: what the assistant says without being asked ---

    def _next(self) -> None:
        """Start what has been waiting for IDLE, urgent alerts first."""
        if self.state is not State.IDLE:
            return
        if self._patience:
            self._patience.cancel()
            self._patience = None
        alert = self._alert = self._take()
        if isinstance(alert, _Task):
            self._run(State.THINKING, self._guard(lambda: self._perform(alert.text)))
        elif alert:
            self._run(State.ALERTING, self._ring())

    def _take(self) -> Alert | None:
        self._queue = [alert for alert in self._queue if alert.wanted()]
        ready = [alert for alert in self._queue
                 if self._agent_answers or not isinstance(alert, _Task) or not alert.patient]
        alert = min(ready, key=lambda waiting: not waiting.urgent, default=None)
        if alert:
            self._queue.remove(alert)
        return alert

    def _lose_patience(self, task: _Task) -> None:
        task.patient = False  # the attempt will tell the user what is wrong
        self._next()

    @property
    def _urgent(self) -> bool:
        return any(alert.urgent and alert.wanted() for alert in self._queue)

    def _limit_patience(self) -> None:
        if self._urgent and self._patience is None and self.state not in (State.IDLE, State.ALERTING):
            self._patience = asyncio.get_running_loop().call_later(ALERT_PATIENCE_SECONDS, self._interrupt)

    def _interrupt(self) -> None:
        self._patience = None
        if self._urgent:
            log.info("an urgent alert interrupts the conversation")
            self._abandon()
            self._idle()

    def _alert_ended(self) -> None:
        alert, self._alert = self._alert, None
        if alert:
            try:
                alert.on_end()
            except Exception:  # must not keep the assistant from becoming idle
                log.exception("the end of an alert was not handled")

    async def _perform(self, text: str) -> None:
        """Nobody has asked this question, so `heard` and the session of the user stay as they are."""
        await self._unwound()
        self._update(question=text, answer="")
        await self._answer(text, f"pibox-task-{uuid.uuid4().hex}")

    async def _ring(self) -> None:
        """Until `_alert` has been said. Urgent ones take turns: each pause belongs to the one just said."""
        clock = asyncio.get_running_loop().time
        while True:
            alert = self._alert
            alert.end = alert.end or clock() + ALERT_SECONDS
            if clock() >= alert.end:
                break
            alert.failed = not await self._sound(alert)
            alert.said += 1
            if alert.said == alert.times:
                break
            self._wake.reset()
            self._muted_until = clock() + self._config.tail_seconds
            self._pausing = True
            await asyncio.sleep(ALERT_PAUSE_SECONDS)
            self._pausing = False
            if self._urgent:
                self._queue.append(alert)
                self._alert = self._take()
        if alert.failed:
            self._show_error()

    async def _sound(self, alert: Alert) -> bool:
        """The tone needs no network, so it comes first."""
        try:
            await self._speaker.play(TONE_ALERT, floor=ALERT_VOLUME)
            if alert.speech:
                await self._speaker.play(b"".join(alert.speech), floor=ALERT_VOLUME)
            else:
                async with contextlib.aclosing(self._alert_speech(alert)) as audio:
                    await self._speaker.play_stream(audio, SPEECH_RATE, floor=ALERT_VOLUME)
        except Exception as exc:  # whatever is broken now may work at the next repeat
            log.error("the alert was not said: %r", exc)
            return False
        return True

    async def _alert_speech(self, alert: Alert) -> AsyncIterator[bytes]:
        await self._unwound()
        splitter, chunks = SentenceSplitter(), []
        for sentence in [*splitter.feed(alert.text), *splitter.flush()]:
            async with contextlib.aclosing(self._tts.synthesize(sentence)) as source:
                while (chunk := await self._soon(anext(source, None))) is not None:
                    chunks.append(chunk)
                    yield chunk
        await self._soon(self._tts.close())
        alert.speech = chunks

    @staticmethod
    async def _soon[T](work: Awaitable[T]) -> T:
        async with asyncio.timeout(ALERT_SPEECH_SECONDS):
            return await work

    async def _unwound(self) -> None:
        """What was stopped closes the speech connection, and it would close a new one as well."""
        if self._unwinding:
            _, late = await asyncio.wait(self._unwinding, timeout=ALERT_SPEECH_SECONDS)
            if late:
                raise VoiceError("the previous speech does not close")

    # --- readiness: Hermes takes a minute or more to start, long after this service ---

    async def watch_agent(self, retry_seconds: float = 1, check_seconds: float = 10) -> None:
        """Keep agent_ready up to date. Runs until cancelled."""
        try:
            while True:
                try:
                    await self._agent.health()
                except Exception as exc:  # whatever is wrong, it is not ready
                    if self.status.agent_ready:
                        log.warning("waiting for Hermes: %s", exc)
                    self._agent_answers = False
                    self._update(agent_ready=False)
                else:
                    if not self.status.agent_ready:
                        log.info("Hermes is ready")
                    self._agent_answers = True
                    self._update(agent_ready=True)
                    self._next()  # a task may have been waiting for this
                await asyncio.sleep(check_seconds if self.status.agent_ready else retry_seconds)
        finally:
            self._update(agent_ready=True)  # nobody checks any more, so there is nothing to report

    def on_camera(self, active: bool) -> None:
        """Every photo is announced: the watchers show it, and a click sounds if the speaker is free."""
        self._update(camera=active)
        if active and not self._speaker.busy:
            self._spawn(self._speaker.play(TONE_PHOTO))

    # --- one conversation: a question, an answer and follow-ups ---

    async def _conversation(self) -> None:
        wait = self._config.no_speech_seconds
        while wait and (audio := await self._listen(wait)):
            self._update(state=State.THINKING)
            self._spawn(self._speaker.play(TONE_HEARD))
            text = await self._stt.transcribe(audio)
            if not any(char.isalnum() for char in text):
                log.info("nothing recognized")
                await self._speaker.play(TONE_NOTHING)
                return
            log.info("question: %d characters", len(text))
            self.heard = (self.heard[0] + 1, text)  # "stop" counts too: it leaves nothing to confirm
            if is_stop(text):
                log.info("asked to stop")
                self._cancel()  # the same as the button; this very task is cancelled as well
                return
            self._update(question=text, answer="")
            waiting = self._spawn(self._waiting_tones())
            try:
                await self._answer(text, self._session(), waiting.cancel)
            finally:
                waiting.cancel()
                self._last_turn = asyncio.get_running_loop().time()
            # Music and an urgent alert must not wait for a follow-up that rarely comes.
            wait = 0 if self._player.active or self._urgent else self._config.followup_seconds

    async def _guard(self, activity: Callable[[], Awaitable[None]]) -> None:
        """Say what has gone wrong, if anything."""
        try:
            await activity()
        except VoiceError as exc:
            log.error("%s: %s", type(exc).__name__, exc)
            await self._fail(exc)
        except Exception as exc:  # a bug or an unforeseen answer: the user must hear about it as well
            log.exception("conversation crashed")
            await self._fail(VoiceError(repr(exc)))

    async def _fail(self, error: VoiceError) -> None:
        self._spawn(self._agent.stop())
        self._update(state=State.SPEAKING, error=True)
        await self._say_error(error)
        self._show_error()

    async def _listen(self, no_speech_seconds: float) -> bytes | None:
        self._recorder = None
        self._update(state=State.LISTENING)
        self._recorded.clear()
        self._check_microphone()
        await self._speaker.play(TONE_LISTEN)
        # Do not record the tail of our own sound still travelling through the buffers.
        self._muted_until = asyncio.get_running_loop().time() + self._config.tail_seconds
        recorder = self._recorder = self._new_recorder(self._config, no_speech_seconds)
        self._update()  # `recording` follows the recorder
        # The recorder counts frames, so without them it would never finish.
        limit = no_speech_seconds + self._config.max_record_seconds + self._config.listen_margin_seconds
        try:
            async with asyncio.timeout(limit):
                await self._recorded.wait()
        except TimeoutError:
            raise VoiceError(f"the microphone gave no complete recording in {limit:.0f} s") from None
        finally:
            self._recorder = None
        self._check_microphone()
        return recorder.result()

    def _check_microphone(self) -> None:
        if self.status.fault:
            raise VoiceError("the microphone does not work")

    async def _answer(self, text: str, session_id: str, on_speech: Callable[[], object] = lambda: None) -> None:
        self._spawn(self._warm_up())

        def speaking() -> None:
            on_speech()
            self._update(state=State.SPEAKING)

        sentences = prefetch(self._sentences(text, session_id), 50)
        async with contextlib.aclosing(prefetch(self._speech(sentences), 100)) as audio:
            await self._speaker.play_stream(audio, SPEECH_RATE, speaking)
        await self._tts.close()

    async def _warm_up(self) -> None:
        with contextlib.suppress(VoiceError):  # synthesize() will meet and report the same error
            await self._tts.prepare()

    async def _waiting_tones(self) -> None:
        while True:
            await asyncio.sleep(self._config.waiting_tone_seconds)
            await self._speaker.play(TONE_WAIT)

    async def _sentences(self, text: str, session_id: str) -> AsyncIterator[str]:
        splitter, length = SentenceSplitter(), 0
        async with contextlib.aclosing(self._agent.ask(text, session_id)) as deltas:
            async for delta in deltas:
                for sentence in splitter.feed(delta):
                    yield sentence
                    length += len(sentence)
                    if length >= self._config.max_answer_chars:
                        log.info("answer is cut at %d characters", length)
                        self._spawn(self._agent.stop())  # do not pay for the unread rest
                        yield cut_notice(sentence)
                        return
        for sentence in splitter.flush():
            yield sentence

    async def _speech(self, sentences: AsyncIterator[str]) -> AsyncIterator[bytes]:
        async with contextlib.aclosing(sentences):
            async for sentence in sentences:
                self._update(answer=f"{self.status.answer} {sentence}".lstrip())
                async with contextlib.aclosing(self._tts.synthesize(sentence)) as chunks:
                    async for chunk in chunks:
                        yield chunk

    def _session(self) -> str:
        idle = asyncio.get_running_loop().time() - self._last_turn
        if not self._session_id or idle > self._config.session_idle_minutes * 60:
            self._session_id = f"pibox-{uuid.uuid4().hex}"
        return self._session_id

    async def _say_error(self, error: VoiceError) -> None:
        """Recorded phrases: they must work without a network."""
        path = ASSETS / f"{error.phrase}.wav"
        try:
            with wave.open(str(path)) as source:
                pcm, rate = source.readframes(source.getnframes()), source.getframerate()
        except (OSError, EOFError, wave.Error) as exc:
            log.error("no recorded phrase %s: %s", path.name, exc)
            pcm, rate = TONE_NOTHING, SPEECH_RATE
        try:
            await self._speaker.play(pcm, rate)
        except Exception as exc:  # the speaker itself may be what has failed; the watchers still show it
            log.error("cannot say the error: %r", exc)

    async def close(self) -> None:
        # First of all: nothing may start now, and an alert that was not heard to its end has not ended.
        self._closed, self._alert = True, None
        self._queue, self._later = [], []
        if self.state is not State.IDLE:
            self._cancel()
        self._clear_error()
        await self._player.close()
        if self._background:
            await asyncio.wait(self._background, timeout=2)
