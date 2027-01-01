# pi-box

[Русский](README.md) | **English**

A voice assistant on a Raspberry Pi 4 (2 GB). Say "Hey Jarvis" or press a button, ask a question and hear the answer in the same language.

> **The assistant answers in the language of the question.** The main language is Russian by default; set `AGENT_LANGUAGE=en` for English, see [Language](#language). Recorded error messages, `.env` comments and the output of the commands are in Russian only.

The thinking is done by [Hermes Agent](https://github.com/NousResearch/hermes-agent) with a cloud model from OpenAI or [OpenRouter](https://openrouter.ai): it searches the web, opens pages, remembers what matters and can work with files. The same providers recognise and synthesise speech; the voice can also come from Yandex SpeechKit or from Piper on the board itself ([compare](#voice)), and the board can recognise speech by itself too ([options](#speech-recognition)). The wake word is detected on the board.

> **The assistant's voice is computer generated**, it is not a real person.

> **Project status:** the software has been tested on a PC with fake services and in a Debian container. It has not yet been tested on a real Raspberry Pi with real keys. The [specification](docs/SPEC.en.md#10-verification) lists what has to be checked.

## What you need

- Raspberry Pi 4, a card of 16 GB or more, a 5 V 3 A power supply, internet access.
- **Raspberry Pi OS Lite (64-bit)** based on Debian 13 trixie. Enable SSH when you write the card in Raspberry Pi Imager.
- An INMP441 microphone (one or two), a MAX98357A amplifier, a 4–8 Ohm speaker, a button. Optional: two LEDs with two 220–470 Ohm resistors, a Raspberry Pi camera, a Bluetooth speaker.
- A key with a positive balance: OpenAI (<https://platform.openai.com/api-keys>) or OpenRouter (<https://openrouter.ai/keys>). Set a spending limit in your account.

## Wiring

![Wiring of the INMP441, MAX98357A, button and LEDs to a Raspberry Pi 4](docs/wiring.en.png)

**Before you start, shut down the Raspberry Pi and disconnect the power.** A breadboard is the easiest way: both the microphone and the amplifier need GPIO18 and GPIO19, and a breadboard makes it simple to split each signal into two wires. If your modules came without soldered pins, solder them: pins that are merely pushed into the holes give crackling and silence.

Place the board with the microSD card at the top and USB at the bottom. The header is then on the right, pin 1 is at the top of the left row, and pin 2 is next to it at the edge of the board.

### 1. INMP441 microphone

| Microphone pin | Raspberry Pi | Purpose |
|---|---|---|
| VDD | 3.3 V (pin 1) | power |
| GND | GND (pin 14) | ground |
| L/R | GND (pin 14) | selects the left channel |
| SCK | GPIO18 (pin 12) | clock, shared with the amplifier |
| WS | GPIO19 (pin 35) | channel select, shared with the amplifier |
| SD | GPIO20 (pin 38) | sound from the microphone |

⚠️ **The INMP441 runs on 3.3 V only.** 5 V will burn it.

Sound enters through a small hole in the microphone board. Do not cover it, and point it towards you.

### 2. MAX98357A amplifier

| Amplifier pin | Raspberry Pi | Purpose |
|---|---|---|
| VIN | 5 V (pin 2) | power |
| GND | GND (pin 6) | ground |
| BCLK | GPIO18 (pin 12) | clock, shared with the microphone |
| LRC | GPIO19 (pin 35) | channel select, shared with the microphone |
| DIN | GPIO21 (pin 40) | sound to the speaker |
| SD | GPIO16 (pin 36) | turns the amplifier on |
| GAIN | leave unconnected | default gain |

Connect the 4–8 Ohm speaker to the **+** and **–** terminals of the amplifier. Neither of them may be connected to ground.

⚠️ **SD on the microphone and SD on the amplifier are different signals.** The first goes to GPIO20, the second to GPIO16.

### 3. Button

One contact goes to GPIO17 (pin 11), the other to GND (pin 9). Any momentary button will do, no resistor is needed.

### 4. LEDs (optional)

| LED | Raspberry Pi | When it is on |
|---|---|---|
| "listening" | GPIO23 (pin 16) | recording, you can speak |
| "preparing the answer" | GPIO24 (pin 18) | the question is accepted, the answer has not started yet |
| common ground | GND (pin 20) | |

Both blink twice a second while Hermes is starting or not responding: the assistant is not ready yet. Once they go out, you can ask.

Blinking in turn means an error: while the phrase about it sounds and for 5 more seconds. A new question or the button ends it at once.

Only the "listening" one blinks: a timer, an alarm or a reminder is sounding. The button dismisses only that.

The long leg of the LED goes to the GPIO through a **220–470 Ohm resistor**, the short one goes to GND. Never connect an LED without a resistor. After installation, check them with `./pibox test-leds`.

### 5. Camera (optional)

Camera Module 1, 2, 3 and HQ will work. **With the power off**, insert the ribbon cable into the CAMERA connector between HDMI and the 3.5 mm jack with the contacts facing HDMI, and close the latch. The camera uses no GPIO pins and needs no configuration: the module is detected automatically. If the picture is upside down, set `CAMERA_ROTATION=180`.

### 6. Check before powering on

- The microphone's VDD is connected to pin 1, not to 2 or 4.
- 3.3 V and 5 V are not shorted to GND or to each other anywhere.
- The wires to GPIO18–21 are short, preferably up to 10–15 cm.
- The speaker is kept away from the microphone.

Sound works only after installation: check it with `./pibox test-audio`. The table of all used pins, a second microphone and other details: [docs/wiring.en.md](docs/wiring.en.md).

## Installation

Over SSH on the Raspberry Pi:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/devapro/pi-box.git && cd pi-box
cp .env.example .env && nano .env     # fill in OPENAI_API_KEY or set up OpenRouter
./install.sh
```

The installer downloads everything, enables I2S sound, reboots the board and starts the assistant. Hermes takes the longest to install. If SSH disconnects, just run `./install.sh` again: it continues from where it stopped.

After the reboot, check:

```bash
cd pi-box
./pibox doctor        # is everything working
./pibox test-audio    # three notes, then your voice is recorded and played back
```

`./install.sh --no-reboot` does not reboot the board. `./install.sh --test` is for developers: it skips the hardware and systemd.

## How to use it

1. Say "Hey Jarvis" or press the button. Two rising notes sound and the "listening" LED turns on.
2. Ask your question. The assistant detects the end of the phrase by the pause and gives a short beep. The second LED is on while the answer is being prepared.
3. After the answer the two notes sound again: for 6 seconds you can continue without the wake word.

Pressing the button during recording, thinking or the answer stops everything. While the assistant is thinking and speaking it does not hear you, so only the button can interrupt it. A quiet double beep every few seconds means "still thinking".

Instead of a second press you can say "Stop", "Stop talking" or "Be quiet" while the assistant is listening: after "Hey Jarvis" or right after an answer. It goes silent and turns the music off without asking the model. Only the whole phrase works this way: "Turn off the radio", "Stop the music" or "Stop the timer" are ordinary requests.

### Music and radio

Ask in ordinary words:

- "Turn on Radio Mayak", "Find a jazz station" – stations from the [Radio Browser](https://www.radio-browser.info) directory.
- "Save this station to favourites", "What is in my favourites?", "Play favourite number two", "Remove Mayak from favourites" – up to 50 stations. The list survives restarts and updates; `./pibox uninstall` deletes it.
- "Never play this station again", "Do not suggest radio with the word chanson", "What is on the blacklist?", "Take Mayak off the blacklist" – excluded stations are not found by search, are not played and disappear from favourites. The word is matched as a whole word in the name and genre.
- "Find Chopin's nocturnes and play them", "Download this album" – recordings from [archive.org](https://archive.org/details/audio): classical music, concerts, audiobooks, old records. Modern popular songs are usually not there.
- "Shuffle my music" – your own files. Copy them to `~/pibox-workspace/music` on the board, for example `scp -r Music/* pi@raspberrypi.local:pibox-workspace/music/`. Downloads go there too.
- "Find a direct link to the stream of such-and-such station on the web and play it" – if the station is not in the directory. Direct addresses of streams and audio files work.
- "Pause", "Next", "What is playing?", "Turn off the music".

Music starts when the assistant finishes speaking; recordings from archive.org take a few seconds more. To talk to the assistant, say "Hey Jarvis" or press the button: the music goes silent and resumes after the answer. **A second press while it is listening or answering turns everything off, including the music.** While music is on, you cannot continue without the wake word.

The microphone hears loud music along with you, so the wake word may work worse: lower `MUSIC_VOLUME` or use the button.

YouTube, Spotify and other subscription services are not supported.

### Volume

"Louder", "Set the volume to forty" changes everything, both voice and music. "Make the music quieter" changes only the music. The volume survives a restart; if you later edit `VOLUME` or `MUSIC_VOLUME` in `.env`, the number from `.env` applies again. The overall volume does not go below 10, otherwise you would not hear the answer.

### Bluetooth speaker or headphones

1. Put the speaker into pairing mode and say: "Find Bluetooth devices". The search takes 10 seconds, then the assistant reads out numbers and names.
2. "Connect to number two". Voice and music move to the speaker, even if music was already playing.
3. "Disconnect the speaker" returns the sound to the amplifier. "Forget device number two" removes it from the known devices. "What devices are there?" gives the list without a new search.

If the speaker is turned off or goes out of range, the sound returns to the amplifier by itself. After a reboot the assistant tries to connect to the last speaker. Only speakers and headphones can be connected, one at a time; the headphones' microphone is not used. Keyboards and remotes are refused on purpose: a keyboard could type commands on the board.

2.4 GHz Wi-Fi and Bluetooth share one antenna on the Raspberry Pi 4. If the sound breaks up, switch the board to 5 GHz Wi-Fi or a cable.

### Camera

"Look at what I am holding", "Read what is written on the box". The assistant takes a picture and answers from it. While it is taken, both LEDs are on and a click sounds if the speaker is free at that moment. The model has to understand images: `gpt-6-luna` does; for another `LLM_MODEL`, check its page.

The assistant remembers a conversation for 15 minutes, then starts a new one. It writes important things to long-term memory by itself.

### Timers, alarms and reminders

- "Set a timer for ten minutes", "Time three minutes for the tea": a countdown of up to a year.
- "Wake me up at seven", "An alarm at seven thirty on weekdays": once, on a given day or by days of the week.
- "Remind me tomorrow at nine to call mum".
- "Tell me the weather every morning at eight" is a task: at that time the assistant finds out by itself and says the answer.
- "Which timers are set?", "Cancel the second one", "Cancel all reminders".

A timer and an alarm ring for up to 5 minutes, a reminder is said twice. The button turns off what is sounding, and the music goes on. Or say "Hey Jarvis" in a pause and then "snooze for five minutes". If several ring at once, they take turns, and the button and the wake word dismiss the one that sounded last. In the middle of a conversation a timer waits for the end of the answer, but at most 20 seconds. The volume of alerts is never below 50. The words added to your text, such as "Напоминаю" (I remind you), are in Russian.

- Up to 30 entries in all, at most 5 of them tasks, with a text of up to 300 characters. They can be set only by voice, in a conversation.
- The entries are kept on the board and survive a restart. If there was no power at the right moment, what is at most an hour late sounds right after power-on. An older one-off entry is said after the next conversation, so as not to wake you at night; repeating ones and tasks are skipped until their next time.
- The board has no clock of its own and learns the time from the network. Without a network, alarms begin to work 10 minutes after power-on, by whatever time the board has. Ordinary timers work at once.
- Right after power-on a task waits up to 10 minutes for Hermes to start.
- Check the time zone: `./pibox doctor` shows it. To change it: `sudo timedatectl set-timezone Europe/Berlin`, then `./pibox restart`.

### Tuya / Smart Life smart home

The assistant controls devices from the Smart Life or Tuya Smart app: "turn off the kitchen light", "make the chandelier brighter", "set the air conditioner to twenty-two", "what is the temperature in the bedroom?".

1. In the app, give the devices clear names in the language you speak and sort them into rooms.
2. Get a key at <https://tuya.ai> with the same account as in the app. It starts with `sk-`. The Access ID and Access Secret from the developer console will not work.
3. Put it into `.env` as `TUYA_API_KEY` and run `./pibox restart`. The region is taken from the key: `sk-EU` means `https://openapi.tuyaeu.com`.
4. `./pibox doctor` checks the key and lists the devices.

- **Controlled freely:** lights, sockets, switches, climate, curtains, vacuum cleaner and TV. Sensors can be asked for their readings.
- **Heaters, kettles, gates and everything unfamiliar** are off by default. List their names separated by commas in `TUYA_ALLOW_RISKY`, and the assistant will carry out the command after you say "confirm" or the Russian "подтверждаю".
- **Locks, alarms and cameras** are always forbidden.
- If a heater is plugged into a smart socket, the assistant sees only the socket and will not ask for confirmation.
- Lamp colours and scenes are not supported yet. Control does not work without internet.
- Tuya calls this API a trial: its limits are not published and may change.

## Settings

All settings are in `.env`, each with an explanation (in Russian). Only the key is required. After editing, run `./pibox restart`.

| Setting | Default | What it does |
|---|---|---|
| `LLM_PROVIDER` | `openai` | where the model comes from: `openai` or `openrouter` |
| `LLM_MODEL` | `gpt-6-luna` | the model that thinks |
| `LLM_REASONING` | `low` | how much to think: `none`, `minimal`, `low`, `medium`, `high` |
| `STT_PROVIDER` | `openai` | who recognises speech: `openai`, `openrouter` or the local `tinyasr` and `gigaam` |
| `STT_FALLBACK` | `tinyasr` | local replacement when the cloud fails: `tinyasr`, `gigaam` or `none` |
| `STT_LANGUAGES` | empty | languages you speak, for example `ru,en`; empty means any |
| `TTS_ENGINE` | `openai` | voice: `openai`, `openrouter`, `yandex` or the local `piper` |
| `TTS_VOICE` | `marin` | OpenAI voice |
| `YANDEX_TTS_VOICE`, `YANDEX_TTS_ROLE`, `YANDEX_TTS_SPEED` | `marina`, empty, `1.0` | Yandex voice, intonation and speed |
| `AGENT_NAME` | `Джарвис` | the assistant's name in conversation |
| `AGENT_LANGUAGE` | `ru` | main language, see [Language](#language) |
| `WAKE_ENGINE` | `micro` | `micro` or `vosk` (a Russian word without training) |
| `WAKE_THRESHOLD` | from the model | wake word sensitivity |
| `FOLLOWUP_SECONDS` | `6` | how long to wait for a follow-up after the answer |
| `AGENT_SILENCE_SECONDS` | `240` | after how many seconds without signs of work a hung request to the agent is cancelled |
| `MIC_CHANNEL`, `MIC_GAIN_DB` | `left`, `18` | which microphone to listen to, and the gain |
| `VOLUME` | `70` | volume 0–100 |
| `MUSIC_VOLUME` | `60` | music volume relative to `VOLUME`, 100 is the same as the voice |
| `CAMERA_ROTATION` | `0` | `180` if the camera is mounted upside down |
| `BUTTON_GPIO` | `17` | GPIO number of the button, `-1` for no button |
| `LED_LISTEN_GPIO`, `LED_THINK_GPIO` | `23`, `24` | GPIO numbers of the LEDs, `-1` for no LED |
| `TUYA_API_KEY` | empty | Tuya smart home key, empty means off |
| `TUYA_ALLOW_RISKY` | empty | names of risky devices that may be controlled with confirmation |
| `DASHBOARD_ACCESS`, `DASHBOARD_PASSWORD` | `ssh`, empty | Hermes dashboard: only over SSH, or `network` for access from the network with a password |
| `BROWSER_ENGINE` | `lightpanda` | browser for complex pages, or `none` |
| `SEARCH_PROVIDER`, `SEARCH_API_KEY` | empty | your own search key instead of the free mode |

The rest are listed in [.env.example](.env.example). After changing `STT_PROVIDER`, `STT_FALLBACK`, `WAKE_ENGINE`, `TTS_ENGINE`, `INSTALL_PIPER` or `BROWSER_ENGINE`, run `./install.sh`: it downloads what is needed.

### Language

The assistant answers in the language of the question. You can also ask for one: "answer in English". `AGENT_LANGUAGE` is the main language, a two-letter code: `ru`, `en`, `de` and so on. The assistant uses it when the language of the question is unclear, and speech recognition gets it as a hint.

- The cloud voices of OpenAI and OpenRouter read the text in the language of the answer. Yandex and Piper voices are made for one language, see [below](#voice).
- Recorded error phrases («Нет связи с интернетом» and others), command output and `.env` comments stay in Russian.
- The wake word does not depend on this setting.

### Speech recognition

The engine in `STT_PROVIDER` turns the recorded question into text:

| `STT_PROVIDER` | What it needs | Model |
|---|---|---|
| `openai` (default) | `OPENAI_API_KEY` | `STT_MODEL`, `gpt-transcribe` by default |
| `openrouter` | `OPENROUTER_API_KEY` | the same `STT_MODEL`; `openai/` is added to a name without "/" |
| `tinyasr` | nothing: runs on the board, ~100–190 MB of memory | [TinyASR](https://github.com/dkaraush/tinyasr) by Telegram: Russian, English, Ukrainian |
| `gigaam` | nothing: runs on the board, ~350–470 MB of memory | [GigaAM-v4](https://github.com/salute-developers/GigaAM) by Sber: Russian and English, more accurate than TinyASR |

- **Fallback recognition.** If the cloud fails, the local model in `STT_FALLBACK` recognises the question. It is started for that phrase only and returns its memory at once. The assistant still thinks in the cloud, so it cannot answer with no internet at all.
- **Local as the main engine.** Set `STT_PROVIDER=tinyasr` or `gigaam`: voice recordings do not leave the board, and the model stays in memory.
- Only the selected model is downloaded: 37 MB for TinyASR, 250 MB for GigaAM. After a change run `./install.sh`, then `./pibox doctor`: it recognises a sample phrase and shows how long that took on your board.

The service detects the language from the recording. As a hint it gets the assistant's name and the main language.

The language of a very short phrase may be detected wrongly. If so, list the languages you speak in `STT_LANGUAGES`, for example `ru,en`. This is a hint: `gpt-transcribe` at OpenAI gets the whole list in a separate field. OpenRouter and older models accept only one language in such a field, so several languages are sent to them as text and help less. TinyASR picks a language from this list (if it is empty, from the main one, Russian and English) and takes the main one when in doubt. If you speak only one language, set it: that is more reliable. GigaAM tells Russian from English by itself.

### Voice

The engine in `TTS_ENGINE` speaks the answers:

| `TTS_ENGINE` | Where it runs | What it needs | Languages | Voice settings |
|---|---|---|---|---|
| `openai` (default) | OpenAI cloud | `OPENAI_API_KEY` | language of the answer | `TTS_MODEL`, `TTS_VOICE` |
| `openrouter` | OpenRouter cloud | `OPENROUTER_API_KEY` | depend on the model | `OPENROUTER_TTS_MODEL`, `OPENROUTER_TTS_VOICE` |
| `yandex` | Yandex SpeechKit | `YANDEX_API_KEY` | one, the main language of the voice: `marina` is Russian, `john` is English | `YANDEX_TTS_VOICE`, `YANDEX_TTS_ROLE`, `YANDEX_TTS_SPEED` |
| `piper` | on the board itself | nothing: no key, network or payment | one, Russian for the installed voice | `PIPER_MODEL` |

- **If you speak several languages,** choose `openai` or `openrouter`. A Yandex or Piper voice gets an answer in a language it was not made for and may read it unintelligibly.
- **Fallback voice.** With `INSTALL_PIPER=true` the installer adds Piper, which finishes the answer if the cloud voice fails. It is Russian.
- **Another Piper voice.** Download the `.onnx` and `.onnx.json` files from the [catalogue](https://huggingface.co/rhasspy/piper-voices) into `models/` and put the path to the `.onnx` file in `PIPER_MODEL`.

After changing `TTS_ENGINE`, run `./install.sh`, then listen: `./pibox say "Hello"`.

### OpenRouter

One OpenRouter key can replace the OpenAI key completely. In `.env`:

```bash
OPENROUTER_API_KEY=sk-or-...
LLM_PROVIDER=openrouter
STT_PROVIDER=openrouter
TTS_ENGINE=openrouter
```

You can also switch just one of them, for example only `LLM_PROVIDER`, and leave speech to OpenAI: then both keys are needed. Set `LLM_MODEL` to a full name from [openrouter.ai/models](https://openrouter.ai/models), for example `anthropic/claude-haiku-5.5`. The model must support tools, otherwise search and the browser will not work. The voice is set by `OPENROUTER_TTS_MODEL` and `OPENROUTER_TTS_VOICE`.

Then run `./pibox restart` and `./pibox doctor`: it checks the key and the model names.

### Yandex voice

[Yandex SpeechKit](https://aistudio.yandex.ru/docs/en/speechkit/tts/) can speak the answers. It replaces only the voice: the model and speech recognition stay with OpenAI or OpenRouter, and their key is still needed.

1. In the [Yandex Cloud console](https://console.yandex.cloud), link a billing account: synthesis is paid.
2. Create a service account with the `ai.speechkit-tts.user` role and an API key for it.
3. In `.env`:

```bash
YANDEX_API_KEY=...
TTS_ENGINE=yandex
YANDEX_TTS_VOICE=marina
```

4. Run `./pibox restart` and `./pibox doctor`: it speaks one word to check the key, the voice and the intonation. To listen: `./pibox say "Привет"`.

To go back, set `TTS_ENGINE=openai`; the rest can stay.

### Hermes dashboard

The dashboard shows Hermes conversations, settings, skills, schedule and logs. There are two ways to open it.

**From the local network and over VPN.** In `.env`:

```bash
DASHBOARD_ACCESS=network
DASHBOARD_PASSWORD=...          # your own, at least 10 characters
```

Run `./pibox restart`, wait a minute or two, open `http://BOARD-ADDRESS:9119` and sign in as `admin`. `./pibox dashboard` shows the addresses. The dashboard starts with the board and constantly uses about 250 MB of memory.

- Over VPN the dashboard opens if the board is reachable through it: the VPN (Tailscale, WireGuard) runs on the board itself, or on a router and lets you into the home network. Use the board's address in that network. Only IPv4 is supported.
- The dashboard gives full access to the agent and the keys. **Do not forward port 9119 from your router to the internet.**
- The connection is plain HTTP: on the local network the password travels unencrypted, so do not reuse a password from anywhere else. A VPN encrypts its own part of the route.

**Only over SSH**, `DASHBOARD_ACCESS=ssh`, the default. On your computer (use your own user name and board address):

```bash
ssh -t -L 9119:127.0.0.1:9119 pi@raspberrypi.local pi-box/pibox dashboard
```

Press Enter, wait for a link like `http://127.0.0.1:9119/webapp/launch#ticket=...` and open it in a browser within a minute: it works once. For a new link, run `./pibox dashboard` again in another SSH window without stopping the first command. The dashboard runs until you press Ctrl+C and uses no memory the rest of the time.

In both cases:

- Change the model, provider and keys in `.env`: `./pibox restart` writes them to Hermes over changes made in the dashboard. Other changes are kept.
- The Chat tab does not work: it needs Node.js, which pi-box does not install. To write to the assistant, use `./pibox ask "question"`.
- Do not press Update Hermes or Restart Gateway; use `./pibox update` and `./pibox restart` instead.
- Hermes 1.1.0 warns that the dashboard is deprecated and will be replaced by Webapp. It works in the pinned version.

**Your own wake word**, including the Russian "Джарвис": [docs/wake-word.en.md](docs/wake-word.en.md).

## Commands

| Command | What it does |
|---|---|
| `./pibox status` | state of the services and memory |
| `./pibox logs` | log of the voice service; `./pibox logs hermes` for the agent, `./pibox logs dashboard` for the dashboard |
| `./pibox restart` | apply `.env` and restart |
| `./pibox doctor` | check the microphone, keys, Hermes, clock, camera, Bluetooth, smart home and memory |
| `./pibox test-audio` | check the speaker and microphone |
| `./pibox test-leds` | turn on the LEDs one by one and show every kind of blinking |
| `./pibox dashboard` | open the Hermes dashboard or show its network addresses |
| `./pibox say "text"` | speak the text |
| `./pibox ask "question"` | ask without the microphone |
| `./pibox hermes ...` | a Hermes command, for example `./pibox hermes config` |
| `./pibox update` | update pi-box |
| `./pibox uninstall` | remove the services and sound settings |

## Troubleshooting

| Symptom | What to check |
|---|---|
| No sound, `doctor` does not see the microphone | `cat /proc/asound/cards` should show `googlevoicehat`. If not, reboot the board and look at the `pi-box` block in `/boot/firmware/config.txt` |
| `test-audio`: silence from the microphone | the SD wire, 3.3 V power, L/R to GND. If L/R is on 3.3 V, set `MIC_CHANNEL=right` |
| The speaker is silent, the microphone works | the amplifier's 5 V power and the wire from its SD pin to GPIO16 |
| An LED does not light up | `./pibox test-leds`; turn the LED around, check the resistor and ground |
| Crackling or clicks | shorten the I2S wires, check the common ground, lower `VOLUME` |
| Does not hear "Hey Jarvis" | use English pronunciation; lower `WAKE_THRESHOLD`, for example to `0.8`; raise `MIC_GAIN_DB` |
| Wakes up by itself | raise `WAKE_THRESHOLD` to `0.99` |
| Says «Нет связи с интернетом» (no internet connection) | `ping api.openai.com` or `ping openrouter.ai`; for the Yandex voice, `ping tts.api.cloud.yandex.net` |
| Says «Ключ не подходит» (the key is not accepted) | the key in `.env`, then `./pibox restart` |
| Says «Закончился баланс или превышен лимит» (out of balance or over the limit) | balance and limits in your OpenAI, OpenRouter or Yandex Cloud account |
| Says «Помощник сейчас не отвечает» (the assistant is not responding) | `./pibox logs hermes`. Hermes does not start immediately after power-on: both LEDs blink until it is ready |
| Hermes did not install | `.state/hermes-install.log`, then `./install.sh` again |
| Music does not start | `./pibox logs`; `ffmpeg` must be installed, `./pibox doctor` checks this. The `ask`, `say` and `doctor` commands stop the service and the music while they run, so music cannot be started with `./pibox ask` |
| An alarm rings at the wrong time or cannot be set | `./pibox doctor`: the time zone and whether the clock is synchronised |
| Camera not found | `rpicam-still --list-cameras`; with the power off, reseat the cable: contacts facing HDMI |
| The assistant does not see the picture | the model in `LLM_MODEL` must accept images |
| The speaker is not found | pairing mode; the speaker must not be connected to a phone; `rfkill list` |
| The speaker is connected but silent | `./pibox logs` and `journalctl -u bluealsa` |
| The smart home does not respond | `./pibox doctor` checks the key and shows devices and restrictions. `./pibox ask` is no use here: the tools are off while the command runs |
| Search sometimes fails | the free mode is limited. Set `SEARCH_PROVIDER` and `SEARCH_API_KEY` |

## Privacy and security

- Before activation, sound does not leave the board and is not stored. After activation, the recorded question goes to OpenAI or OpenRouter, whichever is selected. With `TTS_ENGINE=yandex` the text of the answers goes to Yandex Cloud. Voice is not written to disk, but Hermes keeps the text of conversations in `~/.hermes`.
- A picture is taken only when the agent calls the camera, and goes to OpenAI or OpenRouter with the question. Hermes keeps a copy on the board for up to 24 hours. The LEDs show every picture taken with this tool, but the agent can run commands and is technically able to take one bypassing it. If that is unacceptable, cover the camera with a shutter.
- Search queries go to search services: without a key these are Exa, Parallel, Firecrawl and Keenable.
- Searches for stations and recordings go to Radio Browser and archive.org. Download only what you have the right to.
- Smart home commands and the device list pass through the Tuya cloud, and the model also sees device names and states. A leaked `TUYA_API_KEY` gives control of the home, pictures from Tuya cameras and the coordinates of the home. The key is kept only in `.env`, which the Hermes service cannot read.
- The agent runs commands as your user, without being able to get sudo. Commands that Hermes considers dangerous are rejected automatically. This is a filter, not a sandbox: do not keep anything valuable on this board.
- A web page may contain harmful instructions for the agent. Before connecting email, Telegram or other services, read [section 9 of the specification](docs/SPEC.en.md#9-security).
- Timers, reminders and tasks are accepted only during your conversation with the assistant: a page read on a schedule cannot set them. This does not protect from instructions on a page that it reads during the conversation itself.
- Do not run `hermes update`: the version is pinned, updates go through `./pibox update`.
- The Hermes API is reachable only from the board itself and is protected by a random key.
- The model key is stored in `.env` and `~/.hermes/.env` with 600 permissions. The agent runs as the same user and is technically able to read the second file, so a spending limit in your account is a must.

## For developers

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests          # no hardware or keys needed
uvx --from shellcheck-py shellcheck install.sh pibox deploy/*.sh
```

- [docs/SPEC.en.md](docs/SPEC.en.md) – the specification and the decisions made.
- `pibox_voice/` – the voice daemon (its packages are described in section 5 of the specification), `deploy/` – Hermes configuration and systemd services, `tests/` – tests and fake services.
- A display or another output is added without changing `Assistant`: see "Showing the state" in the same section and the `Display` example in `tests/test_assistant.py`.
- A new voice tool is a method with `@tool` in `pibox_voice/tools/`, see "Tools" in section 5 of the specification.

## Licences of the included files

- `assets/*.wav` and `tests/data/question.wav` were synthesised by [Piper](https://github.com/OHF-Voice/piper1-gpl) with the [ru_RU-dmitri-medium](https://huggingface.co/rhasspy/piper-voices/tree/main/ru/ru_RU/dmitri/medium) voice (CC0 dataset).
- `tests/data/hey_jarvis.wav` was synthesised by Piper with the [en_US-ljspeech-medium](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/ljspeech/medium) voice (the LJ Speech dataset is in the public domain).

`deploy/hermes-dashboard.tar.gz` is the web interface of [Hermes Agent](https://github.com/NousResearch/hermes-agent) v1.1.0 (MIT), built by `deploy/build-dashboard.sh` without changes.

`deploy/tinyasr/` is the [TinyASR](https://github.com/dkaraush/tinyasr) library (Apache-2.0, the licence text is next to it), built by `deploy/build-tinyasr.sh` without changes.

The installer downloads the rest, and each component has its own licence: FFmpeg from Debian (GPL), Hermes Agent (MIT), Lightpanda (AGPL-3.0), Piper (GPL-3.0), pymicro-wakeword and the "Hey Jarvis" model (Apache-2.0), Vosk and its model (Apache-2.0), the models of TinyASR (Apache-2.0) and Silero VAD (MIT), sherpa-onnx (Apache-2.0), GigaAM-v4 (MIT).
