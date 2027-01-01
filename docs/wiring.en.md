# Wiring

[Русский](wiring.md) | **English**

![Wiring diagram](wiring.en.png)

## All used pins

| Pin | GPIO | Goes to | Setting in `.env` |
|---|---|---|---|
| 1 | 3.3 V | microphone VDD | |
| 2 | 5 V | amplifier VIN | |
| 6 | GND | amplifier GND | |
| 9 | GND | button | |
| 11 | GPIO17 | button | `BUTTON_GPIO` |
| 12 | GPIO18 | microphone SCK and amplifier BCLK | |
| 14 | GND | microphone GND and L/R | |
| 16 | GPIO23 | "listening" LED, through a resistor | `LED_LISTEN_GPIO` |
| 18 | GPIO24 | "preparing the answer" LED, through a resistor | `LED_THINK_GPIO` |
| 20 | GND | short legs of the LEDs | |
| 35 | GPIO19 | microphone WS and amplifier LRC | |
| 36 | GPIO16 | amplifier SD (enable) | |
| 38 | GPIO20 | microphone SD (sound) | |
| 40 | GPIO21 | amplifier DIN | |

GPIO16 and GPIO18–21 are used by sound and cannot be assigned to the button or an LED. The button and LEDs can be moved to any other free GPIO: `.env` takes the GPIO number, not the pin number.

Step-by-step assembly is described in the [README](../README.en.md#wiring), the source of the picture is [wiring.en.svg](wiring.en.svg).

The same diagram as text. Pin numbers are physical, counted from the corner with the memory card: odd ones are in the row closer to the centre of the board, even ones are at the edge.

```
                 3.3 V  (1) (2)  5 V ──────────── VIN  MAX98357A
                        (3) (4)
                        (5) (6)  GND ──────────── GND  MAX98357A
                        (7) (8)
   button ────── GND    (9) (10)
   button ────── GPIO17 (11)(12) GPIO18 ───────── SCK INMP441, BCLK MAX98357A
                        (13)(14) GND ──────────── GND and L/R INMP441
                        (15)(16) GPIO23 ── 330 Ohm ── "listening" LED ──────────── GND
                        (17)(18) GPIO24 ── 330 Ohm ── "preparing the answer" LED ─ GND
                        (19)(20) GND ──────────── short legs of the LEDs
                         ...
   WS INMP441,
   LRC MAX98357A GPIO19 (35)(36) GPIO16 ───────── SD  MAX98357A
                        (37)(38) GPIO20 ───────── SD  INMP441
                        (39)(40) GPIO21 ───────── DIN MAX98357A
```

Pin 1 goes to the microphone's VDD.

## Important

- **The INMP441 runs on 3.3 V only.** The MAX98357A amplifier needs 5 V, otherwise it will be quiet.
- Two different pins are called SD. On the INMP441 it is the data output (GPIO20), on the MAX98357A it enables the amplifier (GPIO16). Do not mix them up.
- BCLK and LRCLK are shared: one wire each from GPIO18 and GPIO19 goes to the microphone and one to the amplifier. Everything shares one ground too.
- Keep I2S wires short, preferably up to 10–15 cm. Keep the speaker and its wires away from the microphone.
- The speaker connects to the two amplifier outputs; neither may be connected to ground.
- A resistor of about 100 kOhm between the microphone's SD and ground is useful: it removes noise during the other channel's time slot.
- The button is an ordinary momentary one. No resistor is needed, the pull-up inside the board is enabled.

## LEDs

- The long leg (anode) goes to the GPIO through a 220–470 Ohm resistor, the short one (cathode) goes to ground. An LED connected backwards simply does not light up.
- Never connect one without a resistor: you can damage both the LED and the board's pin. The pin is rated for 3.3 V and a few milliamps, so do not connect an LED strip or a power LED directly.
- "Listening" turns on when recording is already running, that is, right after the signal. "Preparing the answer" is on from the end of the question to the first sound of the answer. While the assistant is speaking or waiting for the wake word, both are off. If Hermes is still starting, restarting or not responding, both blink twice a second. On an error they blink in turn.
- You can check the LEDs with `./pibox test-leds`.
- Everything works without LEDs too. To free the GPIOs, set `-1`.

## Second microphone

Connect it to the same SCK, WS, SD, power and ground, but connect L/R to **3.3 V** instead of ground. It takes the right channel.

With `MIC_CHANNEL=left` the assistant listens to the first microphone, with `right` to the second, with `mix` to the average of both. It does not detect where the speaker is, so a second microphone adds little. Start with one.

## Why googlevoicehat

A driver is needed that records and plays at the same time. `googlevoicehat-soundcard` can do this, and it is already in Raspberry Pi OS. The installer adds a marked block to `/boot/firmware/config.txt`:

```
# >>> pi-box >>>
[all]
dtparam=i2s=on
dtparam=audio=off
dtoverlay=googlevoicehat-soundcard
# <<< pi-box <<<
```

Do not add `dtoverlay=max98357a`, it conflicts with recording. A copy of the previous file is kept next to it with the `.bak` extension. The board's analogue output is disabled after this.

The driver works only at 48 kHz, stereo, 32 bits; pi-box converts the sound to 16 kHz mono. To check the microphone without pi-box, run `sudo systemctl stop pibox`, then:

```bash
arecord -D hw:CARD=sndrpigooglevoi -f S32_LE -r 48000 -c 2 -d 5 test.wav
```

## Other boards

The pin table above is for the Raspberry Pi. On another board:

1. Find the I2S pins in its documentation: BCLK, LRCLK, data in and data out. The same pins of the modules go to them. If there is no I2S, USB sound will do.
2. Enable I2S with the tools of the board's system (a device tree overlay). Recording and playback must work at the same time on one card.
3. Connect SD of the amplifier to 3.3 V: on a Raspberry Pi the googlevoicehat driver controls it.
4. Find the card with `arecord -l` and `aplay -l` and put it in `.env`: `AUDIO_DEVICE=plughw:CARD=name,DEV=0`. With `plughw` ALSA converts the sound to the format of the card.
5. Find the controller and line numbers for the button and LEDs: `sudo apt-get install gpiod`, then `gpioinfo`. Set `GPIO_CHIP`, `BUTTON_GPIO`, `LED_LISTEN_GPIO`, `LED_THINK_GPIO`. All three lines must be on one controller. If there is no button or LED, set `-1`.
6. Run `./install.sh`, then `./pibox test-audio` and `./pibox test-leds`.
