# pi-box: a voice agent for Raspberry Pi and other single-board computers

[Русский](SPEC.md) | **English**

Status: v1, 2026-12-24, implemented. The project is in active development. The main board is a Raspberry Pi 4 (2 GB); requirements for others are in [section 4](#4-hardware), and differences between the implementation and the original plan are in [section 12](#12-changes-during-implementation).

## 1. Goal

A box with a microphone and a speaker. The user says the wake word, asks a question and hears the answer in the same language. The answers come from Hermes Agent with a cloud LLM.

**Acceptance criterion:** on a clean Raspberry Pi OS Lite 64-bit (Debian 13 trixie), over SSH:

```bash
git clone https://github.com/devapro/pi-box.git && cd pi-box
cp .env.example .env && nano .env     # an OpenAI or OpenRouter key is enough
./install.sh
```

After this (and an automatic reboot if I2S changed) the agent works on its own and starts at every power-on. There are no other manual steps.

### Included in v1
- Activation by voice and button, spoken answers in the language of the question, main language in `AGENT_LANGUAGE`.
- Web search and page reading, a browser for complex sites.
- A general agent: Hermes memory and skills.
- Internet radio, streams, audio files, audio downloads.
- Cloud STT/TTS from OpenAI; STT can be switched to the local TinyASR or GigaAM-v4, TTS can be switched to Yandex SpeechKit or local Piper.

### Not included in v1 (but the architecture must not get in the way)
- Email, Telegram, MCP. They are connected through Hermes; the voice daemon knows nothing about them.
- Voice barge-in and echo cancellation, a local LLM.
- Training your own wake word (you can supply a model file).

## 2. Decisions

| Topic | Decision | Why |
|---|---|---|
| Harness | Hermes Agent, pinned version (v1.1.0 as of this specification) | Memory, skills, MCP, Telegram, HTTP API |
| Voice | Our own `pibox` daemon | The Hermes wake word does not work in the background gateway |
| STT | OpenAI `gpt-transcribe` ($0.0045/min) | Recommended by OpenAI; `whisper-1` and `gpt-4o-*-transcribe` are retired by OpenAI from 2027-02-26 |
| Backup STT | TinyASR (Telegram), optionally GigaAM-v4 (Sber) through sherpa-onnx | TinyASR is small and knows both languages; GigaAM is more accurate but takes 2–3 times more memory |
| TTS | OpenAI `gpt-realtime-2.1-mini` through the Realtime API | `tts-1`, `tts-1-hd`, `gpt-4o-mini-tts` are retired by OpenAI from 2027-01-06 |
| Backup TTS | Piper `ru_RU-dmitri-medium` (CC0) | Works offline, selected in `.env` |
| Search | Hermes `web_search` / `web_extract`, keyless mode | No browser needed for search |
| Browser | Lightpanda through its own MCP server | Tens of MB of memory. Chromium is not supported, see section 9 |
| Music | Our own player in `pibox`, tools for Hermes through MCP | Only one program can open the sound card |
| Volume, Bluetooth, camera | Tools of the same `pibox` MCP server, no plugin or separate agent | `pibox` owns the speaker, a Hermes plugin runs in another process; the model sees an image from MCP directly |
| Smart home | Tuya API for device owners, tools in `pibox` | One key, no Home Assistant and no new dependencies. Home Assistant is too heavy for a 2 GB board, and local `tinytuya` still needs keys from the cloud |
| Bluetooth sound | BlueZ and BlueALSA | System services, ~2 MB. PipeWire needs a user session and may take over the I2S card |
| During the answer | The microphone is not listened to, the button stops | No echo cancellation needed |

## 3. Architecture

```
INMP441 ─► ALSA ─► pibox: wake word ─► recording+VAD ─► STT (OpenAI)
                     ▲                                  │ text
button GPIO17 ───────┤                                  ▼
                     │               Hermes gateway 127.0.0.1:8642 ─► LLM, search, browser
                     │                                  │ text stream
MAX98357A ◄─ ALSA ◄──┴── TTS sentence by sentence ◄─────┘
```

Two systemd services: `pibox-hermes` (the gateway with the API server) and `pibox` (voice). `pibox` survives a Hermes restart and loss of the network.

### pibox states

| State | Event | Transition |
|---|---|---|
| IDLE | wake word or button | LISTENING, signal |
| LISTENING | end of speech (~0.8 s of silence) | THINKING, signal |
| LISTENING | no speech for 6 s | IDLE |
| LISTENING | button | IDLE |
| THINKING | only a request to stop was recognized ("stop", "be quiet") | same as the button: IDLE, music off, Hermes is not asked |
| THINKING | the sound of the first sentence arrived | SPEAKING |
| THINKING / SPEAKING | button | request and sound cancelled, IDLE |
| SPEAKING | end of the answer | LISTENING without the wake word for `FOLLOWUP_SECONDS`, then IDLE |
| any | error | a short phrase or signal, IDLE |
| IDLE | a timer, an alarm or a reminder is due | ALERTING: a tone and a phrase, repeated |
| ALERTING | button or the last repeat | the next alert or IDLE, the music goes on |
| ALERTING, pause between repeats | wake word | the alert just said is dismissed, LISTENING |
| IDLE, Hermes is ready | a task for the agent is due | THINKING without recording and signals, SPEAKING, IDLE |

Music plays only in IDLE. Leaving it for any reason stops the music and releases the sound card; returning resumes it: a file from the same place, a live stream anew. The button during a conversation turns off the music too. If music is on, IDLE comes right after the answer, without waiting for a follow-up.

- In THINKING and SPEAKING the microphone sound is read and discarded. The buffer is cleared before LISTENING so that the assistant does not hear its own tail.
- Alerts queue, urgent ones (timer, alarm) first.
  - During a conversation an urgent one waits for the end of the answer, but at most 20 s, then interrupts it. While the assistant is thinking, a short tone sounds at once. The others wait for IDLE.
  - An urgent one repeats for up to 5 minutes, a reminder is said twice, with pauses of 5 s.
  - Several urgent ones take turns, each with its own 5 minutes. A pause belongs to the one just said, and that is what the button or the wake word dismisses. The others then go on, or, if a conversation has begun, wait for it by the same rules.
- A task waits up to 10 minutes for Hermes to be ready and is then tried anyway: if Hermes still does not answer, one error is spoken.
- The tone of an alert needs no network and comes first, the volume is at least 50. If speech synthesis gives no sound for 8 s, the phrase is skipped and the next repeat tries again. Alerts and tasks change neither the user's last phrase, which confirms risky actions, nor the user's session.
- The LEDs show the most important thing that is happening, from top to bottom:

  | What is happening | LEDs |
  |---|---|
  | the camera takes a picture | both are on |
  | recording | "listening" is on |
  | THINKING | "preparing the answer" is on |
  | ALERTING | only "listening" blinks, twice a second |
  | a lasting fault; the error phrase and 5 s after it | blink in turn, swapping every 0.25 s |
  | IDLE, Hermes is not responding (starting, restarting, failed) | blink together twice a second |
  | anything else | off |

  A new conversation or the button ends the error indication at once, but not that of a lasting fault.
- If the microphone gives no sound, LISTENING ends with an error after 41 s (6 s of waiting for speech, 30 s of recording and a 5 s margin), or at once if the fault is known.
- If Hermes sends no events for `AGENT_SILENCE_SECONDS` (keepalives do not count), the run is stopped and an error is spoken. The total time of an answer is not limited.
- The button stops the sound within 200 ms and stops the run in Hermes rather than just dropping the connection.
- If there is no answer for more than ~4 s, a short waiting signal sounds.
- Error phrases (no network, wrong key) must sound without a network too: pre-recorded files or signals.
- The Hermes session continues between turns; a new one starts after `SESSION_IDLE_MINUTES` of silence. Hermes manages long-term memory.

## 4. Hardware

| Signal | GPIO (pin) | INMP441 #1 | INMP441 #2 (opt.) | MAX98357A |
|---|---|---|---|---|
| BCLK | 18 (12) | SCK | SCK | BCLK |
| LRCLK | 19 (35) | WS | WS | LRC |
| Input | 20 (38) | SD | SD | – |
| Output | 21 (40) | – | – | DIN |
| Amplifier enable | 16 (36) | – | – | SD |
| Power | – | 3.3 V (1) | 3.3 V (1) | 5 V (2) |
| Channel | – | L/R → GND | L/R → 3.3 V | – |
| Button | 17 (11) | between GPIO17 and GND, internal pull-up | | |
| "Listening" LED | 23 (16) | GPIO → 330 Ohm → LED → GND (20) | | |
| "Preparing the answer" LED | 24 (18) | GPIO → 330 Ohm → LED → GND (20) | | |

- Power the INMP441 from 3.3 V only. Common ground. Speaker 4–8 Ohm. Short I2S wires. A ~100 kOhm resistor to ground is desirable on the microphones' SD line.
- `config.txt`: `dtparam=i2s=on`, `dtparam=audio=off`, `dtoverlay=googlevoicehat-soundcard`. **Do not add** the `max98357a` overlay: according to a forum, they did not work together.
- The driver provides only 48 kHz, stereo, S32_LE in both directions. Resampling to 16 kHz mono is required. Look up the card by name, not by number.
- Two microphones in v1: one channel or the average is used (`MIC_CHANNEL=left|right|mix`).
- Other boards: aarch64, Debian 13 or newer, systemd, GPIO, at least 2 GB of memory (1 GB is probably enough without Vosk, GigaAM and the permanent dashboard). The owner enables I2S or uses USB sound and sets `AUDIO_DEVICE`, `GPIO_CHIP` and the GPIO numbers. The camera is supported only on a Raspberry Pi.

## 5. Components

### Code

The `pibox_voice/` package consists of:

- `device` – sound, button, LEDs, camera, Bluetooth;
- `speech` – recognition and synthesis;
- `agent` – the Hermes client;
- `music` – player, catalogs, stations, volume;
- `home.py` – the smart home;
- `reminders.py` – when timers and reminders are due;
- `status.py` – the state of the assistant for the outputs;
- `voice` – the conversation;
- `tools` – the tools for Hermes.

`app.py` puts the parts together, the commands are in `cli.py` and `doctor.py`. `tests/test_architecture.py` checks what may import what; `voice` and `tools` do not know about each other. `config.py` needs only the standard library: the system Python reads it before the dependencies are installed.

### Showing the state

`Assistant` reports every change of `Status` (`status.py`) to all the `watchers` it was given. The LEDs are the first one: `Indicator` in `device/leds.py`.

To add a display, write an object in `device` that is called with a `Status`, and add it to `watchers` in `app.py`. If it has to be closed, add it to `Service` and to the list of things to close in `serve()` too.

The call comes in the event loop and must return at once, so slow drawing belongs in a task of its own. It must not call `Assistant` back. A failure of a watcher is logged and does not disturb the conversation. `question` and `answer` hold the words of the user and of the assistant, they are never logged.

### Wake word

The engine is `pymicro-wakeword` (an aarch64 build exists, glibc ≥ 2.35). By default it uses the built-in "hey jarvis" model, so that everything works right away. `WAKE_MODEL=/path/model.json` plugs in your own model, for example the Russian "Джарвис" from [microwakeword-trainer](https://github.com/interkelstar/microwakeword-trainer) (8–14 h of training on a CPU, on a PC).

With `WAKE_ENGINE=vosk` any Russian word works without training, at the cost of ~200 MB of RAM and a noticeable load. The full dictionary is used: with a one-word grammar Vosk falsely triggered on 4 of 7 ordinary phrases, with the full one on none.

### End of speech

`pymicro-vad` detects the end of speech, without torch.

### STT

Interface `transcribe(pcm) -> str`. `STT_PROVIDER` selects the cloud or a local engine. If the cloud fails, `STT_FALLBACK` (`tinyasr` by default) recognises the question; if it fails too, the error of the cloud is spoken.

A local engine runs in a child process (`speech/local_stt.py`), so its crash does not take the daemon down. The main one keeps the model in memory, the fallback exits after the phrase. TinyASR has to be told the language: `tinylid` picks it from the expected ones, and below a probability of 0.8 the main one is taken. `./pibox doctor` shows the speed on the board.

The cloud service detects the language from the recording; the hint contains the agent's name and the main language. Expected languages can be listed in `STT_LANGUAGES`: `gpt-transcribe` gets the list in `languages[]`, others get one language in `language`, or several only in the hint text. Recordings that are too short and empty results are not sent to Hermes.

### Hermes

The API listens only on 127.0.0.1, the installer generates the key. Requests go through the Runs API: it has an event stream and a server-side stop (`POST /v1/runs/{id}/stop`). Provider `openai-api`, tools: web, terminal, files, skills, tasks, memory, schedule. Update only through `./pibox update`: the `hermes update` command would break the pinned version.

The instruction for voice is to answer briefly, in the language of the question, or in `AGENT_LANGUAGE` if it is unclear, without markdown, links or tables, and to write numbers so that they are easy to read aloud.

### TTS

Interface `synthesize(text) -> PCM stream`. The text is split into sentences and cleaned of markdown and URLs.

The OpenAI voice works through the Realtime API with one connection for the duration of the answer. A Realtime model is conversational, so verbatim reading rests on the instruction: read the text verbatim, in its own language, and add nothing. On an OpenAI error, switch to Piper if it is installed.

Yandex and Piper voices are made for one language, and the voice is not selected by language automatically.

### OpenRouter

- Model: the `openrouter` provider in Hermes.
- Recognition: the same `/audio/transcriptions` as OpenAI.
- Voice: `/audio/speech` in PCM format, one request per sentence; `google/gemini-3.8-flash-lite-tts` by default. The OpenRouter documentation does not state the PCM rate for every model; if the response does not name it, 24 kHz is assumed.

### Yandex SpeechKit

Voice only, `TTS_ENGINE=yandex`. Each sentence is sent as `POST /tts/v3/utteranceSynthesis`, and the response is lines of JSON with base64 PCM. REST API v3 is used rather than v1, because most voices exist only there. The key belongs to a service account, so `folderId` is not needed.

48 kHz is requested and halved. `unsafeMode` lifts the limit of 250 characters and 24 seconds; long text is billed as several requests. "+" is replaced with a word: in SpeechKit markup it marks stress.

### Music

`music/player.py`: `ffmpeg` decodes in a separate process, and the sound goes through the same `Speaker` as speech. `music/media.py` searches Radio Browser and archive.org, works with the `~/pibox-workspace/music` folder and downloads files: up to 500 MB per file, at least 1 GB stays free on the card, the result is checked with `ffprobe`. Everything that plays comes from `Library.tracks`, which refuses a blacklisted station.

`tools/server.py` is an MCP server on 127.0.0.1:8650 with the Hermes API key and the tools `radio_search`, `favorites`, `radio_blacklist`, `music_search`, `library`, `play`, `control`, `status`, `download`, `volume`, `bluetooth`, `look`. The server is stateless, so restarting `pibox` does not break the connection with Hermes.

A live stream reconnects after a drop and a file from the network goes on from the same position, up to 6 attempts in a row with a growing delay. Then the queue is paused, not lost. The same happens when the sound output fails. A broken local file and one missing on the network (HTTP 400–404) are skipped.

Ready-made Hermes plugins did not fit (v1.1.0 catalogue): `spotify` requires Premium and controls other devices, `tidal` and `pandora` require an account and open the sound card themselves, and there is no plugin for ordinary internet radio played on the board. YouTube through `yt-dlp` was not added: it needs constant updates and a JavaScript engine, and downloading breaks the terms of service.

### Tools

To add a tool, an async method with `@tool(description, required, **parameters)` in a group is enough: `tools/music.py`, `tools/device.py`, `tools/timers.py` or `tools/home.py`. The method gives the name, and two tools with one name keep the service from starting. A new group needs a file with a subclass of `ToolGroup` (`tools/base.py`) and one line in the `groups` list in `app.py`.

What the model has to know besides the schemas goes into the `prompt` of the group; it becomes a part of the instructions only if the tool server has started. `ToolError` is a refusal that the model can explain, any other exception is logged as a bug.

### Volume

`music/volume.py` holds the overall volume (`all`, not below 10) and the music volume relative to it, both applied on the fly. `memory.py` keeps them, the last speaker and the favourite and excluded stations (`music/stations.py`) in `/var/lib/pibox/memory.json`. A saved value applies until the number in `.env` changes.

### Bluetooth

`device/bluetooth.py` talks to BlueZ over D-Bus. A number refers to the last list read out; `pibox` remembers the addresses. Pairing is without a PIN or with `0000`, requests from other devices are rejected; only devices with an audio profile are connected.

`Speaker` can change the output in the middle of a stream. If `aplay` on Bluetooth ends with an error, the amplifier plays the rest, and that speaker is not chosen automatically until it reconnects. Speakers that come and go by themselves are noticed through the BlueALSA channel list every 3 seconds.

Volume is controlled only on our side, the BlueALSA volume is left alone. A headset microphone is not used: its quality is telephone grade, and the wake word would need a permanent voice channel.

### Camera

`device/camera.py` runs `rpicam-still` for every picture and takes the JPEG from stdout, so `pibox` writes nothing to the card. Pictures are 1024 pixels wide, 1536 for small text. A model without image support gets only the path to the file.

A separate agent for the camera is not needed: it would add at least two calls to the model, and with the way Hermes is run now its answer would arrive after the end of the conversation.

### Timers and reminders

`reminders.py` keeps up to 30 entries (at most 5 of them tasks for the agent) in `memory.json` and reports when one is due. `Assistant.announce()` says it, `Assistant.perform()` carries out a task. The tools `timer_set` and `timers` are in `tools/timers.py`, the phrases in `app.py`. The agent keeps `cronjob` for silent background jobs: whatever has to be said goes through `timer_set`.

Countdowns run on the monotonic clock, so setting the time does not move them. The board has no battery-backed clock: entries by the time of day wait for `/run/systemd/timesync/synchronized`, and without a network the clock is trusted 10 minutes after power-on. Until then a new entry by the time of day is refused, a countdown is accepted.

Repeating entries are stored as time and weekdays and computed in the system time zone; a time skipped by DST moves forward. After power-on, what is up to an hour late sounds at once. Later than that, a one-off entry waits for the end of the next conversation, repeating ones and tasks are skipped.

### Smart home

`home.py` is a client of the [Tuya API](https://github.com/tuya/tuya-openclaw-skills). The tools `home_devices`, `home_state` and `home_control` exist only when `TUYA_API_KEY` is filled in. An action is translated into property codes using the device model with its limits and scale. Commands are sent 0.5 s apart, and the state is read again after each: a reply from Tuya only means "accepted". The device list is kept for a minute. The API is a trial, so all exchange with Tuya is in one file.

### Browser

`BROWSER_ENGINE=lightpanda|none`. Hermes starts `lightpanda mcp` and sees only page reading and form handling. Private addresses are blocked (`--block-private-networks`), telemetry is off, and the process ends after 10 minutes of inactivity. There are no screenshots.

## 6. Memory

| Process | Estimate |
|---|---|
| OS | ~200 MB |
| Hermes | ~510 MB, peak 545 MB |
| pibox | ~50 MB; ~210 MB with Vosk; Piper adds ~190 MB while speaking |
| Local STT | TinyASR ~100 MB, GigaAM ~350 MB; up to 190 and 470 MB on a 30 s recording. The fallback only while recognising |
| Lightpanda | ~25 MB on a simple page |
| ffmpeg | ~55 MB while music plays |

Everything except the OS was measured on x86_64 in a container. Enable zram. Set `MemoryHigh`/`MemoryMax` for the services so that the browser does not take the voice down: `pibox` is protected from the OOM killer more strongly than Hermes. The Pi firmware disables memory accounting, so the installer adds `cgroup_enable=memory` to `cmdline.txt`.

## 7. Settings (`.env`)

A key is required for every cloud in use: `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `YANDEX_API_KEY` (voice only). The cloud is chosen separately for the model, recognition and voice: `LLM_PROVIDER`, `STT_PROVIDER`, `TTS_ENGINE`. Everything else has working defaults and a comment in Russian:

- language and recognition: `AGENT_LANGUAGE`, `STT_LANGUAGES`, `STT_FALLBACK`;
- the LLM, STT and TTS models and the voice;
- activation and conversation: the wake word engine and sensitivity, `FOLLOWUP_SECONDS`, `SESSION_IDLE_MINUTES`, `AGENT_SILENCE_SECONDS`, the answer size limit;
- sound and hardware: `MIC_CHANNEL`, microphone gain, volume, `MUSIC_VOLUME`, `CAMERA_ROTATION`, `GPIO_CHIP`, `BUTTON_GPIO`, `LED_LISTEN_GPIO`, `LED_THINK_GPIO`;
- smart home: `TUYA_API_KEY`, `TUYA_BASE_URL`, `TUYA_ALLOW_RISKY`;
- dashboard and internet: `DASHBOARD_ACCESS` and `DASHBOARD_PASSWORD`, `BROWSER_ENGINE`, an optional search key.

The default LLM is `gpt-6-luna` ($0.10 / $0.50 per 1M tokens): inexpensive and present in the Hermes model list for an OpenAI key.

## 8. Installation and operation

`install.sh`:
1. Checks the architecture (aarch64), OS version, disk space, and that `.env` exists and is filled in. Errors are clear and in Russian.
2. Is idempotent: a repeated run repairs and updates without erasing Hermes memory or the user's edits.
3. Makes a backup before editing `config.txt` and keeps its lines in a marked block.
4. Runs non-interactively except for the sudo password. A dropped SSH connection does not break the result: a repeated run continues.
5. Installs pinned versions and verifies checksums of downloaded binaries where they are published.
6. If I2S changed, warns and reboots after 10 s (`--no-reboot` turns this off).
7. Installs Hermes in stages, without the `products` stage: building the terminal and web interfaces takes more than a gigabyte of memory and is not needed here.
8. `--test` skips the board check, I2S, systemd and the reboot: for a container.

By default (`DASHBOARD_ACCESS=ssh`) the Hermes dashboard is started by `./pibox dashboard`. It runs until the command is stopped, and only on 127.0.0.1. With `DASHBOARD_ACCESS=network` the dashboard runs as the `pibox-dashboard` service on 0.0.0.0:9119, that is, in all of the board's networks including VPN, with a `DASHBOARD_PASSWORD` login. The service waits for `pibox-hermes` to be ready and restarts together with it: without a running gateway the dashboard would start a second one.

The dashboard's web interface is built in advance (`deploy/build-dashboard.sh`, the archive is in the repository); nothing is built on the board.

The `./pibox` maintenance command: `status`, `logs`, `restart`, `doctor` (sound, microphone, key, Hermes, clock and time zone, camera, Bluetooth, smart home, memory), `test-audio`, `test-leds`, `dashboard`, `say "text"`, `ask "question"` (without the microphone), `hermes ...`, `update`, `uninstall`.

## 9. Security

- The agent runs commands as an ordinary user without passwordless sudo. The service runs with `NoNewPrivileges`, system directories are read-only.
- Dangerous commands are forbidden. `approvals.unattended_mode: deny` has no effect on the Runs API: such runs wait for approval. So `approvals.mode: manual` is set, and `pibox` answers `deny` to every request. The `smart` mode does not fit: the model would make the decision.
- Hermes judges whether a command is dangerous by patterns; this is not a sandbox.
- Chromium is not supported: Hermes controls it only through `browser_exec`, that is, it runs arbitrary Python from the model on the board. Allowing it would mean lifting the previous ban.
- The Hermes dashboard gives full access to the agent and keys, so by default it listens only on 127.0.0.1, opens through an SSH tunnel with a one-time link and does not run as a service. The owner opens it to the network (`DASHBOARD_ACCESS=network`), and only with a password of at least 10 characters: without it neither pi-box nor the dashboard will start. Hermes limits the number of login attempts. There is no encryption, and the port must not be forwarded to the internet.
- The player opens local files only from the music folder and writes downloads there too. A remote playlist cannot make it open a local file.
- A Bluetooth keyboard cannot be connected through the tool: it could type commands. An agent with a terminal is technically able to bypass this and the camera restrictions, see "this is not a sandbox".
- Every picture taken with the `look` tool is noticeable: both LEDs and a click. A copy stays in the Hermes cache for up to 24 hours.
- Code, not the model, decides what can be controlled in the smart home: locks, alarms and cameras are forbidden; risky and unfamiliar categories work only from `TUYA_ALLOW_RISKY` and after the word "подтверждаю" or "confirm" in the user's next phrase. The agent cannot confirm for the user.
- `timer_set` works only while the agent is answering the user's question (`Assistant.conversing`). In IDLE and from a task it is refused, so that a page read on a schedule cannot create an entry. MCP does not say which run has called a tool, so a background job of Hermes that coincides with a conversation cannot be told from it. Nor can instructions on a page read in the conversation itself.
- `.env` has 600 permissions and is not in git. Keys are not written to the log.
- Voice recordings are not saved to disk. Sound goes to the cloud (OpenAI or OpenRouter) only after activation, and with a local `STT_PROVIDER` it does not go there at all. The README tells the user that the voice is synthesised.
- Web page content is untrusted. Review the permissions before connecting email and Telegram: such access combined with reading the web creates a risk of leaks through planted instructions.

## 10. Verification

**Without hardware:**

- unit tests of the state machine, sentence splitting, resampling and `.env` parsing;
- an end-to-end test with fake STT, TTS, Hermes and sound, including the button in every state;
- a shell linter;
- installation in a Debian trixie container, including a repeated run;
- starting a real Hermes gateway.

**On the board, targets:**

| Measurement | Target |
|---|---|
| End of speech → first sound, simple question | ≤ 3 s |
| Reaction to the button | ≤ 200 ms |
| Free memory when idle | ≥ 700 MB |
| Activation from 2 m | ≥ 9 of 10 |
| False activations | ≤ 1 a day |
| Local STT: 20 phrases of your own, `tinyasr` and `gigaam` | a 4 s phrase in 2 s at most |
| Verbatim TTS | 20 phrases with nothing made up |
| Activation over music with `MUSIC_VOLUME=60` | ≥ 7 of 10 from 1 m |
| Bluetooth: pairing, start of the first word, stopping with the button | the word is not cut off, ≤ 500 ms |
| Bluetooth: 10 minutes of music on 2.4 and 5 GHz Wi-Fi | no interruptions |
| Bluetooth: turn the speaker off during music; reboot the board | sound on the amplifier; the speaker is back |
| Smart home: 10 commands to ordinary devices, 3 with confirmation | carried out correctly, ≤ 8 s |
| Timer: the button in a pause and during the phrase; "snooze for five minutes" from 2 m | ≤ 200 ms; ≥ 9 of 10 |
| Alarm after power-on with and without a network | on time; without a network after 10 minutes |
| Camera: question → answer; reading text from 30 cm | ≤ 8 s; the text is correct |

## 11. Next

1. Tuning the thresholds.
2. A Russian wake word.
3. Telegram, then email and MCP through Hermes, with a review of permissions.
4. Echo cancellation and voice barge-in.

## 12. Changes during implementation

| Was | Became | Why |
|---|---|---|
| `BROWSER_ENGINE=chromium` | removed | `browser_exec` runs arbitrary Python and requires approval |
| Browser inside Hermes | Lightpanda through MCP | the same restriction applies to any built-in browser |
| `approvals.unattended_mode: deny` | `manual` and an automatic refusal from `pibox` | the first setting has no effect on the Runs API |
| Vosk with a limited dictionary | full dictionary | false activations |
| `hermes` service | `pibox-hermes` | during migration Hermes deletes a foreign `hermes.service` |
| Full Hermes installation | without the `products` stage | memory during the build |
| – | `security.allow_lazy_installs: false` | otherwise Hermes downloads Google and mobile app plugins in the background by itself. For Telegram and other add-ons the setting may have to be turned on |
