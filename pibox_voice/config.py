"""Settings from the repository's .env file (process environment wins)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOUND_GPIO = (16, 18, 19, 20, 21)  # amplifier switch and I2S, claimed by the kernel driver

LOCAL_STT = {"tinyasr": ("ru", "en", "uk"), "gigaam": ("ru", "en")}  # engines on the board and their languages

TUYA_HOSTS = {  # by the first letters of the key
    "AY": "https://openapi.tuyacn.com", "AZ": "https://openapi.tuyaus.com", "EU": "https://openapi.tuyaeu.com",
    "IN": "https://openapi.tuyain.com", "UE": "https://openapi-ueaz.tuyaus.com",
    "WE": "https://openapi-weaz.tuyaeu.com", "SG": "https://openapi-sg.iotbing.com"}


class ConfigError(Exception):
    """A setting is missing or invalid. The message is shown to the user as is."""


def parse_env(text: str) -> dict[str, str]:
    """Parse KEY=VALUE lines. Quotes are optional; ' #' starts a comment in unquoted values."""
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip().removeprefix("\ufeff")
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if value[:1] in ("'", '"'):
            end = value.find(value[0], 1)
            value = value[1:end] if end > 0 else value[1:]
        elif value.startswith("#"):
            value = ""
        else:
            value = value.split(" #", 1)[0].rstrip()
        result[key] = value
    return result


def choice(*allowed: str):
    def check(value: str) -> str:
        if value.lower() not in allowed:
            raise ValueError("допустимо: " + ", ".join(allowed))
        return value.lower()
    check.allowed = allowed  # the tests create every engine named here
    return check


def number(kind, low, high):
    def check(value: str):
        try:
            parsed = kind(value.replace(",", "."))
        except ValueError:
            raise ValueError("нужно число") from None
        if not low <= parsed <= high:
            raise ValueError(f"допустимо от {low} до {high}")
        return parsed
    return check


def language(value: str) -> str:
    if not re.fullmatch(r"[a-z]{2}", value.lower()):
        raise ValueError("нужен код языка из двух букв, например ru, en, de")
    return value.lower()


def languages(value: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(language(code.strip()) for code in value.split(",") if code.strip()))


def openrouter_model(name: str) -> str:
    """OpenRouter names models vendor/model; a bare name is an OpenAI one."""
    return name if "/" in name else f"openai/{name}"


def setting(env: str, default, check=str, secret: bool = False):
    return field(default=default, repr=not secret, metadata={"env": env, "check": check})


@dataclass(frozen=True)
class Config:
    openai_api_key: str = setting("OPENAI_API_KEY", "", secret=True)
    openai_base_url: str = setting("OPENAI_BASE_URL", "https://api.openai.com/v1")
    openrouter_api_key: str = setting("OPENROUTER_API_KEY", "", secret=True)
    openrouter_base_url: str = setting("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    yandex_api_key: str = setting("YANDEX_API_KEY", "", secret=True)
    yandex_tts_url: str = setting("YANDEX_TTS_URL", "https://tts.api.cloud.yandex.net")
    llm_provider: str = setting("LLM_PROVIDER", "openai", choice("openai", "openrouter"))
    llm_model: str = setting("LLM_MODEL", "gpt-6-luna")
    stt_provider: str = setting("STT_PROVIDER", "openai", choice("openai", "openrouter", *LOCAL_STT))
    stt_fallback: str = setting("STT_FALLBACK", "tinyasr", choice(*LOCAL_STT, "none"))
    stt_model: str = setting("STT_MODEL", "gpt-transcribe")
    stt_languages: tuple[str, ...] = setting("STT_LANGUAGES", (), languages)
    tts_engine: str = setting("TTS_ENGINE", "openai", choice("openai", "openrouter", "yandex", "piper"))
    tts_model: str = setting("TTS_MODEL", "gpt-realtime-2.1-mini")
    tts_voice: str = setting("TTS_VOICE", "marin")
    openrouter_tts_model: str = setting("OPENROUTER_TTS_MODEL", "google/gemini-3.8-flash-lite-tts")
    openrouter_tts_voice: str = setting("OPENROUTER_TTS_VOICE", "Kore")
    yandex_tts_voice: str = setting("YANDEX_TTS_VOICE", "marina")
    yandex_tts_role: str = setting("YANDEX_TTS_ROLE", "")
    yandex_tts_speed: float = setting("YANDEX_TTS_SPEED", 1.0, number(float, 0.1, 3))
    piper_model: str = setting("PIPER_MODEL", "models/ru_RU-dmitri-medium.onnx")
    agent_name: str = setting("AGENT_NAME", "Джарвис")
    # Not just LANGUAGE: that is a standard variable of the system locale, and the environment wins over .env.
    agent_language: str = setting("AGENT_LANGUAGE", "ru", language)
    wake_engine: str = setting("WAKE_ENGINE", "micro", choice("micro", "vosk"))
    wake_model: str = setting("WAKE_MODEL", "")
    wake_word: str = setting("WAKE_WORD", "джарвис", str.lower)
    wake_threshold: float | None = setting("WAKE_THRESHOLD", None, number(float, 0.05, 0.999))
    followup_seconds: float = setting("FOLLOWUP_SECONDS", 6.0, number(float, 0, 60))
    session_idle_minutes: float = setting("SESSION_IDLE_MINUTES", 15.0, number(float, 0, 1440))
    max_answer_chars: int = setting("MAX_ANSWER_CHARS", 1500, number(int, 100, 20000))
    agent_silence_seconds: float = setting("AGENT_SILENCE_SECONDS", 240.0, number(float, 30, 3600))
    mic_channel: str = setting("MIC_CHANNEL", "left", choice("left", "right", "mix"))
    mic_gain_db: float = setting("MIC_GAIN_DB", 18.0, number(float, -20, 60))
    volume: int = setting("VOLUME", 70, number(int, 0, 100))
    music_volume: int = setting("MUSIC_VOLUME", 60, number(int, 0, 100))
    button_gpio: int = setting("BUTTON_GPIO", 17, number(int, -1, 511))
    led_listen_gpio: int = setting("LED_LISTEN_GPIO", 23, number(int, -1, 511))
    led_think_gpio: int = setting("LED_THINK_GPIO", 24, number(int, -1, 511))
    gpio_chip: str = setting("GPIO_CHIP", "/dev/gpiochip0")  # the 40-pin header on Raspberry Pi 4
    camera_rotation: int = setting("CAMERA_ROTATION", 0, lambda value: int(choice("0", "180")(value)))
    audio_device: str = setting("AUDIO_DEVICE", "")
    tuya_api_key: str = setting("TUYA_API_KEY", "", secret=True)
    tuya_base_url: str = setting("TUYA_BASE_URL", "")
    tuya_allow_risky: str = setting("TUYA_ALLOW_RISKY", "")
    dashboard_access: str = setting("DASHBOARD_ACCESS", "ssh", choice("ssh", "network"))
    dashboard_password: str = setting("DASHBOARD_PASSWORD", "", secret=True)
    hermes_url: str = setting("HERMES_URL", "http://127.0.0.1:8642")
    hermes_key: str = setting("HERMES_API_KEY", "", secret=True)

    # Not user-facing: fixed timings of the state machine.
    no_speech_seconds: float = 6.0
    end_silence_seconds: float = 0.8
    max_record_seconds: float = 30.0
    listen_margin_seconds: float = 5.0  # on top of the two limits above, when the microphone gives no sound at all
    error_light_seconds: float = 5.0  # the LEDs show an error this long after its phrase
    waiting_tone_seconds: float = 4.0
    tail_seconds: float = 0.15
    # Also written in deploy/configure-hermes.sh, deploy/pibox.service and install.sh; tests/test_install.py compares.
    tools_port: int = 8650
    memory_file: str = "/var/lib/pibox/memory.json"
    music_dir: str = "~/pibox-workspace/music"
    models_dir: str = "models"

    def check(self) -> None:
        """Raise ConfigError for settings that are valid alone but not together."""
        choices = {"LLM_PROVIDER": self.llm_provider, "STT_PROVIDER": self.stt_provider, "TTS_ENGINE": self.tts_engine}
        for name, key, provider in (("OPENAI_API_KEY", self.openai_api_key, "openai"),
                                    ("OPENROUTER_API_KEY", self.openrouter_api_key, "openrouter"),
                                    ("YANDEX_API_KEY", self.yandex_api_key, "yandex")):
            needed_by = [f"{setting}={value}" for setting, value in choices.items() if value == provider]
            if needed_by and not key:
                raise ConfigError(f"В .env не заполнен {name}, он нужен для {', '.join(needed_by)}")
            if any(char.isspace() for char in key):
                raise ConfigError(f"В {name} есть пробелы. Проверьте .env")
        if self.stt_provider in LOCAL_STT and not self.local_languages(self.stt_provider):
            raise ConfigError(f"STT_PROVIDER={self.stt_provider} понимает только языки "
                              f"{', '.join(LOCAL_STT[self.stt_provider])}. Проверьте STT_LANGUAGES и AGENT_LANGUAGE")
        if self.tuya_api_key:
            if not self.tuya_api_key.startswith("sk-") or any(char.isspace() for char in self.tuya_api_key):
                raise ConfigError("TUYA_API_KEY должен начинаться с sk- и быть без пробелов. Access ID и Access Secret "
                                  "из кабинета разработчика Tuya не подходят")
            if not self.tuya_url.startswith("https://"):
                raise ConfigError("По ключу TUYA_API_KEY не удалось определить регион. Укажите в TUYA_BASE_URL адрес, "
                                  "например https://openapi.tuyaeu.com")
        if self.dashboard_access == "network":
            password = self.dashboard_password
            if len(password) < 10:
                raise ConfigError("Для DASHBOARD_ACCESS=network нужен DASHBOARD_PASSWORD не короче 10 символов: "
                                  "панель даёт полный доступ к агенту")
            # deploy/common.sh passes it through a systemd environment file.
            if any(char.isspace() or char in "'\"\\" for char in password):
                raise ConfigError("В DASHBOARD_PASSWORD нельзя использовать пробелы, кавычки и обратную косую черту")
        # Another sound card means another board or USB sound: these numbers are then ordinary lines.
        voicehat = not self.audio_device or "googlevoi" in self.audio_device.lower()
        taken = dict.fromkeys(SOUND_GPIO if voicehat else (), "звуком")
        for name, gpio in (("BUTTON_GPIO", self.button_gpio), ("LED_LISTEN_GPIO", self.led_listen_gpio),
                           ("LED_THINK_GPIO", self.led_think_gpio)):
            if gpio >= 0 and gpio in taken:
                raise ConfigError(f"{name}={gpio}: этот GPIO уже занят ({taken[gpio]}). Выберите другой в .env")
            taken[gpio] = name

    def speech_to_text(self) -> tuple[str, str, str]:
        """Base URL, key and model for transcription."""
        if self.stt_provider == "openrouter":
            return self.openrouter_base_url, self.openrouter_api_key, openrouter_model(self.stt_model)
        return self.openai_base_url, self.openai_api_key, self.stt_model

    def local_languages(self, engine: str) -> tuple[str, ...]:
        """Languages to expect from the user, the main one first. Empty: this local engine is of no use to them."""
        known = LOCAL_STT[engine]
        if not self.stt_languages:
            return tuple(dict.fromkeys((self.agent_language, "ru", "en"))) if self.agent_language in known else ()
        return tuple(sorted((code for code in self.stt_languages if code in known),
                            key=lambda code: code != self.agent_language))

    def local_stt_folder(self, engine: str) -> Path:
        return self.path(self.models_dir) / engine

    @property
    def tuya_url(self) -> str:
        return self.tuya_base_url or TUYA_HOSTS.get(self.tuya_api_key[3:5].upper(), "")

    def path(self, value: str) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else ROOT / path

    @property
    def piper_installed(self) -> bool:
        return self.path(self.piper_model).is_file()


def shell_value(values: dict[str, str], env: str, default: str = "") -> str:
    """A text setting for the shell scripts, with the same default and letter case as in Config.

    `default` is for settings that only the scripts know. A bad value is returned as it is: check() reports it.
    """
    value = (values.get(env) or "").strip()
    for item in fields(Config):
        if item.metadata.get("env") == env:
            try:
                return str(item.metadata["check"](value) if value else item.default)
            except ValueError:
                break
    return value or default


def load(env_file: Path | None = None, environ: dict[str, str] | None = None) -> Config:
    env_file = env_file or ROOT / ".env"
    values: dict[str, str] = {}
    # .state/secrets.env is written by install.sh (the generated Hermes API key).
    for path in (ROOT / ".state" / "secrets.env", env_file):
        if path.is_file():
            values |= parse_env(path.read_text(encoding="utf-8"))
    values |= os.environ if environ is None else environ
    kwargs = {}
    for item in fields(Config):
        env = item.metadata.get("env")
        value = (values.get(env) or "").strip() if env else ""
        if not value:
            continue
        try:
            kwargs[item.name] = item.metadata["check"](value)
        except ValueError as exc:
            raise ConfigError(f"Неверное значение {env}={value!r} в .env: {exc}") from None
    return Config(**kwargs)
