"""The state machine: IDLE -> LISTENING -> THINKING -> SPEAKING -> LISTENING ... -> IDLE."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
import wave
from collections.abc import AsyncIterator, Coroutine
from enum import Enum
from typing import Protocol

from ..config import ROOT, Config
from ..device.leds import ERROR, LISTEN, NOT_READY, OFF, THINK, Leds, Pattern, blink
from ..errors import VoiceError
from ..music.player import Player
from ..pcm import SPEECH_RATE, tone
from ..speech.stt import Transcriber
from ..speech.tts import Synthesizer
from .recorder import Recorder
from .text import SentenceSplitter, cut_notice
from .wake import WakeWord

log = logging.getLogger(__name__)

ASSETS = ROOT / "assets"
TONE_LISTEN = tone((660, 0.07), (990, 0.09))
TONE_HEARD = tone((880, 0.06))
TONE_WAIT = tone((520, 0.05), (0, 0.07), (520, 0.05), level=0.15)
TONE_PHOTO = tone((1800, 0.03), (0, 0.04), (1300, 0.05))
TONE_NOTHING = tone((440, 0.08), (330, 0.10), level=0.2)


class State(Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"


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
                 speaker, player: Player, leds: Leds, recorder=Recorder) -> None:
        self._config = config
        self._wake, self._stt, self._agent, self._tts = wake, stt, agent, tts
        self._speaker, self._player, self._leds, self._new_recorder = speaker, player, leds, recorder
        self.state = State.IDLE
        self._task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._recorder: Recorder | None = None
        self._recorded = asyncio.Event()
        self._muted_until = 0.0
        self._session_id = ""
        self._last_turn = float("-inf")
        # What the LEDs depend on besides the state, see _pattern().
        self._shown: Pattern = OFF
        self._blinking: asyncio.Task | None = None
        self._shooting = self._fault = self._error = self._agent_down = False
        self._error_timer: asyncio.TimerHandle | None = None
        self.heard = (0, "")  # number and text of the last question: a risky action needs the user's own words

    # --- inputs: both run in the event loop and never block ---

    def on_frame(self, frame: bytes) -> None:
        """20 ms from the microphone. Dropped while thinking and speaking."""
        if self.state is State.IDLE:
            if self._wake.feed(frame):
                log.info("wake word")
                self._start()
        elif self._recorder and asyncio.get_running_loop().time() >= self._muted_until:
            if self._recorder.feed(frame):
                self._recorded.set()

    def on_button(self) -> None:
        log.info("button in state %s", self.state.value)
        if self.state is State.IDLE:
            self._start()
        else:
            self._cancel()

    def on_fault(self, active: bool) -> None:
        """A lasting fault of the microphone has begun or is over."""
        self._fault = active
        if active:
            self._recorded.set()  # _listen() must not wait for a recording that will never end
        self._refresh_leds()

    # --- state changes ---

    def _set_state(self, state: State) -> None:
        if state is not self.state:
            log.info("%s -> %s", self.state.value, state.value)
            self.state = state
        self._refresh_leds()

    def _start(self) -> None:
        self._player.hold()  # the sound card is needed, and the microphone must not hear the music
        self._set_state(State.LISTENING)
        self._clear_error()
        self._task = asyncio.create_task(self._conversation())
        self._task.add_done_callback(self._finished)

    def _cancel(self) -> None:
        self._clear_error()
        self._player.stop()  # the button means silence, for music too
        self._speaker.stop()
        task, self._task = self._task, None
        if task:
            task.cancel()
        # In the background: a slow server must not delay the next question.
        self._spawn(self._agent.stop())
        self._spawn(self._tts.close())
        self._idle()

    def _idle(self) -> None:
        self._recorder = None
        self._wake.reset()
        self._set_state(State.IDLE)
        self._player.release()

    def _finished(self, task: asyncio.Task) -> None:
        if task is self._task:  # otherwise it was cancelled and a new one may be running
            self._task = None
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

    # --- LEDs ---

    def _pattern(self) -> Pattern:
        """What the LEDs show now. The order of the checks is the priority."""
        if self._shooting:  # people nearby must notice every photo
            return ((LISTEN, THINK),)
        if self._recorder:  # not all of LISTENING: during the tone nothing is recorded yet
            return ((LISTEN,),)
        if self.state is State.THINKING:
            return ((THINK,),)
        if self._fault or self._error:
            return ERROR
        if self._agent_down and self.state is State.IDLE:
            return NOT_READY
        return OFF

    def _refresh_leds(self) -> None:
        """Called after every change that _pattern() depends on."""
        pattern = self._pattern()
        if pattern == self._shown:
            return
        self._shown = pattern
        if self._blinking:
            self._blinking.cancel()
            self._blinking = None
        if len(pattern) == 1:
            self._leds.show(*pattern[0])
        else:
            self._blinking = self._spawn(blink(self._leds, pattern))

    def _clear_error(self) -> None:
        if self._error_timer:
            self._error_timer.cancel()
            self._error_timer = None
        self._error = False
        self._refresh_leds()

    # --- readiness: Hermes takes a minute or more to start, long after this service ---

    async def watch_agent(self, retry_seconds: float = 1, check_seconds: float = 10) -> None:
        """Blink both LEDs whenever Hermes does not respond. Runs until cancelled."""
        try:
            while True:
                try:
                    await self._agent.health()
                except Exception as exc:  # whatever is wrong, it is not ready
                    if not self._agent_down:
                        log.warning("waiting for Hermes: %s", exc)
                    self._agent_down = True
                else:
                    if self._agent_down:
                        log.info("Hermes is ready")
                    self._agent_down = False
                self._refresh_leds()
                await asyncio.sleep(retry_seconds if self._agent_down else check_seconds)
        finally:
            self._agent_down = False
            self._refresh_leds()

    def on_camera(self, active: bool) -> None:
        """Every photo is announced: both LEDs are lit meanwhile, and a click sounds if the speaker is free."""
        self._shooting = active
        self._refresh_leds()
        if active and not self._speaker.busy:
            self._spawn(self._speaker.play(TONE_PHOTO))

    # --- one conversation: a question, an answer and follow-ups ---

    async def _conversation(self) -> None:
        wait = self._config.no_speech_seconds
        try:
            while wait and (audio := await self._listen(wait)):
                self._set_state(State.THINKING)
                self._spawn(self._speaker.play(TONE_HEARD))
                text = await self._stt.transcribe(audio)
                if not any(char.isalnum() for char in text):
                    log.info("nothing recognized")
                    await self._speaker.play(TONE_NOTHING)
                    return
                log.info("question: %d characters", len(text))
                self.heard = (self.heard[0] + 1, text)
                await self._answer(text)
                # Music must not wait for a follow-up that rarely comes.
                wait = 0 if self._player.active else self._config.followup_seconds
        except VoiceError as exc:
            log.error("%s: %s", type(exc).__name__, exc)
            await self._fail(exc)
        except Exception as exc:  # a bug or an unforeseen answer: the user must hear about it as well
            log.exception("conversation crashed")
            await self._fail(VoiceError(repr(exc)))

    async def _fail(self, error: VoiceError) -> None:
        self._spawn(self._agent.stop())
        self._error = True
        self._set_state(State.SPEAKING)
        await self._say_error(error)
        self._error_timer = asyncio.get_running_loop().call_later(self._config.error_light_seconds, self._clear_error)

    async def _listen(self, no_speech_seconds: float) -> bytes | None:
        self._recorder = None
        self._set_state(State.LISTENING)
        self._recorded.clear()
        self._check_microphone()
        await self._speaker.play(TONE_LISTEN)
        # Do not record the tail of our own sound still travelling through the buffers.
        self._muted_until = asyncio.get_running_loop().time() + self._config.tail_seconds
        recorder = self._recorder = self._new_recorder(self._config, no_speech_seconds)
        self._refresh_leds()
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
        if self._fault:
            raise VoiceError("the microphone does not work")

    async def _answer(self, text: str) -> None:
        self._spawn(self._warm_up())
        waiting = self._spawn(self._waiting_tones())

        def speaking() -> None:
            waiting.cancel()
            self._set_state(State.SPEAKING)

        try:
            sentences = prefetch(self._sentences(text), 50)
            async with contextlib.aclosing(prefetch(self._speech(sentences), 100)) as audio:
                await self._speaker.play_stream(audio, SPEECH_RATE, speaking)
        finally:
            waiting.cancel()
            self._last_turn = asyncio.get_running_loop().time()
        await self._tts.close()

    async def _warm_up(self) -> None:
        with contextlib.suppress(VoiceError):  # synthesize() will meet and report the same error
            await self._tts.prepare()

    async def _waiting_tones(self) -> None:
        while True:
            await asyncio.sleep(self._config.waiting_tone_seconds)
            await self._speaker.play(TONE_WAIT)

    async def _sentences(self, text: str) -> AsyncIterator[str]:
        splitter, length = SentenceSplitter(), 0
        async with contextlib.aclosing(self._agent.ask(text, self._session())) as deltas:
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
        except Exception as exc:  # the speaker itself may be what has failed; the LEDs still show it
            log.error("cannot say the error: %r", exc)

    async def close(self) -> None:
        if self.state is not State.IDLE:
            self._cancel()
        self._clear_error()
        if self._blinking:
            self._blinking.cancel()
        await self._player.close()
        if self._background:
            await asyncio.wait(self._background, timeout=2)
