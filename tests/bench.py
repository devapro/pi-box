"""The daemon between fake programs and servers. Fake: arecord, aplay, OpenAI and Hermes."""
import asyncio
import contextlib
import time
import wave
from pathlib import Path

import aiohttp
import numpy as np
from aiohttp import web

import fake_hermes
import fake_openai
from pibox_voice.voice import wake
from pibox_voice.speech import stt, tts
from pibox_voice.voice.assistant import Assistant, State
from pibox_voice.device.audio import Microphone, Speaker
from pibox_voice.config import Config
from pibox_voice.agent.hermes import HermesClient
from pibox_voice.device.leds import Leds
from pibox_voice.music.player import Player

HERE = Path(__file__).parent


def to_hardware(name: str) -> bytes:
    """A mono wav file as 48 kHz stereo S32 on the left channel, followed by silence."""
    with wave.open(str(HERE / "data" / name)) as source:
        rate = source.getframerate()
        mono = np.frombuffer(source.readframes(source.getnframes()), "<i2").astype(np.float64)
    mono = np.concatenate([np.zeros(rate // 2), mono])
    positions = np.arange(int(len(mono) * 48000 / rate)) * rate / 48000
    left = (np.interp(positions, np.arange(len(mono)), mono) * 65536 / 8).astype("<i4")  # +18 dB is applied later
    return np.stack([left, np.zeros_like(left)], axis=1).tobytes()


class Bench:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.openai, self.hermes = fake_openai.FakeOpenAI(), fake_hermes.FakeHermes()

    @contextlib.asynccontextmanager
    async def servers(self, **settings):
        """The fake cloud and Hermes. Gives the settings that lead to them."""
        runners, urls = [], []
        for app in (self.openai.app(), self.hermes.app()):
            runner = web.AppRunner(app, shutdown_timeout=0.1)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            runners.append(runner)
            urls.append(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}")
        yield Config(**{"openai_api_key": fake_openai.KEY, "openai_base_url": urls[0] + "/v1",
                        "openrouter_base_url": urls[0] + "/openrouter", "yandex_tts_url": urls[0] + "/yandex",
                        "hermes_url": urls[1], "hermes_key": fake_hermes.KEY, "volume": 100,
                        "piper_model": "missing.onnx", "models_dir": "missing", "followup_seconds": 0, **settings})
        for runner in runners:
            await runner.cleanup()

    @contextlib.asynccontextmanager
    async def running(self, **settings):
        async with self.servers(**settings) as config, aiohttp.ClientSession() as http:
            speaker = Speaker("fake", config.volume)
            self.player = Player(speaker, 100)
            self.box = Assistant(config, wake.create(config), stt.create(config, http),
                                 HermesClient(config, http), tts.create(config, http), speaker, self.player,
                                 Leds(-1, -1))
            microphone = asyncio.create_task(
                Microphone("fake", config.mic_channel, config.mic_gain_db).run(self.box.on_frame))
            try:
                await asyncio.sleep(0.3)
                yield self.box
                assert not microphone.done()
            finally:
                await self.box.close()
                microphone.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await microphone

    def speak(self, *names: str) -> None:
        temp = self.folder / "mic.tmp"
        temp.write_bytes(b"".join(map(to_hardware, names)))
        temp.rename(self.folder / "mic.raw")

    async def state(self, state: State, timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while self.box.state is not state:
            assert time.monotonic() < deadline, f"stuck in {self.box.state}, wanted {state}"
            await asyncio.sleep(0.002)

    def loud_seconds(self) -> list[float]:
        """For each aplay run: how many seconds were not silent."""
        result = []
        for path in sorted(self.folder.glob("played-*.raw")):
            data = path.read_bytes()
            samples = np.frombuffer(data[:len(data) // 8 * 8], "<i4")[::2]
            result.append(float((abs(samples) > 2**20).sum() / 48000))
        return result
