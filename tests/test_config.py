import pytest

from pibox_voice.config import ROOT, ConfigError, load, parse_env


def test_parse_env():
    assert parse_env("""
# comment
A=1
B = два слова   # note
C="quoted # kept" # note
D='x=y'
export E=5
F=
G=   # only a comment
H=sk-abc#def
broken line
""") == {"A": "1", "B": "два слова", "C": "quoted # kept", "D": "x=y", "E": "5", "F": "", "G": "", "H": "sk-abc#def"}


def test_crlf_and_bom():
    assert parse_env("\ufeffA=1\r\nB=2\r\n") == {"A": "1", "B": "2"}


def write(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_empty_values_mean_defaults(tmp_path):
    config = load(write(tmp_path, "VOLUME=\nWAKE_THRESHOLD=\nAGENT_NAME=\n"), {})
    assert (config.volume, config.wake_threshold, config.agent_name) == (70, None, "Джарвис")


def test_values_and_environment_priority(tmp_path):
    config = load(write(tmp_path, "VOLUME=30\nMIC_GAIN_DB=12,5\nMIC_CHANNEL=MIX\n"), {"VOLUME": "40"})
    assert (config.volume, config.mic_gain_db, config.mic_channel) == (40, 12.5, "mix")


@pytest.mark.parametrize("line", ["VOLUME=loud", "VOLUME=101", "MIC_CHANNEL=up", "WAKE_THRESHOLD=2", "BUTTON_GPIO=999",
                                  "AGENT_LANGUAGE=english", "AGENT_SILENCE_SECONDS=5", "STT_LANGUAGES=ru;en"])
def test_bad_values_name_the_setting(tmp_path, line):
    with pytest.raises(ConfigError, match=line.split("=")[0]):
        load(write(tmp_path, line), {})


def test_language_ignores_the_system_locale(tmp_path):
    assert load(write(tmp_path, "AGENT_LANGUAGE=EN"), {"LANGUAGE": "de_DE:de"}).agent_language == "en"


def test_expected_languages(tmp_path):
    assert load(write(tmp_path, "STT_LANGUAGES=ru, EN,ru,"), {}).stt_languages == ("ru", "en")


@pytest.mark.parametrize("settings, tinyasr, gigaam", [
    ("", ("ru", "en"), ("ru", "en")), ("AGENT_LANGUAGE=en", ("en", "ru"), ("en", "ru")),
    ("AGENT_LANGUAGE=uk", ("uk", "ru", "en"), ()), ("AGENT_LANGUAGE=de", (), ()),
    ("STT_LANGUAGES=de,en,ru", ("ru", "en"), ("ru", "en")), ("STT_LANGUAGES=de", (), ())])
def test_languages_of_local_recognition(tmp_path, settings, tinyasr, gigaam):
    config = load(write(tmp_path, settings), {})
    assert (config.local_languages("tinyasr"), config.local_languages("gigaam")) == (tinyasr, gigaam)


def test_local_recognition_needs_no_key_but_a_known_language(tmp_path):
    settings = "OPENROUTER_API_KEY=a\nLLM_PROVIDER=openrouter\nTTS_ENGINE=piper\nSTT_PROVIDER=gigaam\n"
    load(write(tmp_path, settings), {}).check()
    with pytest.raises(ConfigError, match="STT_LANGUAGES"):
        load(write(tmp_path, settings + "STT_LANGUAGES=uk"), {}).check()


def test_secrets_are_not_in_repr(tmp_path):
    assert "sk-secret" not in repr(load(write(tmp_path, "OPENAI_API_KEY=sk-secret\nTUYA_API_KEY=sk-secret"),
                                        {"HERMES_API_KEY": "sk-secret"}))


def test_example_file_is_valid_and_lists_defaults():
    config = load(ROOT / ".env.example", {})
    assert config == load(ROOT / "missing", {})


@pytest.mark.parametrize("settings, missing", [
    ("", "OPENAI_API_KEY"),
    ("OPENAI_API_KEY=a\nLLM_PROVIDER=openrouter", "OPENROUTER_API_KEY"),
    ("OPENROUTER_API_KEY=a\nLLM_PROVIDER=openrouter\nSTT_PROVIDER=openrouter", "OPENAI_API_KEY.*TTS_ENGINE"),
    ("OPENAI_API_KEY=a\nTTS_ENGINE=yandex", "YANDEX_API_KEY.*TTS_ENGINE"),
])
def test_missing_key_is_named(tmp_path, settings, missing):
    with pytest.raises(ConfigError, match=missing):
        load(write(tmp_path, settings), {}).check()


def test_one_openrouter_key_is_enough(tmp_path):
    config = load(write(tmp_path, "OPENROUTER_API_KEY=a\nLLM_PROVIDER=openrouter\nSTT_PROVIDER=openrouter\n"
                                  "TTS_ENGINE=openrouter"), {})
    config.check()
    assert config.speech_to_text() == ("https://openrouter.ai/api/v1", "a", "openai/gpt-transcribe")


@pytest.mark.parametrize("line, ok", [("LED_LISTEN_GPIO=18", False), ("LED_LISTEN_GPIO=17", False),
                                      ("LED_THINK_GPIO=23", False), ("BUTTON_GPIO=20", False),
                                      ("BUTTON_GPIO=20\nAUDIO_DEVICE=plughw:CARD=Device", True),
                                      ("LED_LISTEN_GPIO=-1\nLED_THINK_GPIO=-1\nBUTTON_GPIO=-1", True)])
def test_gpio_conflicts(tmp_path, line, ok):
    config = load(write(tmp_path, "OPENAI_API_KEY=a\n" + line), {})
    if ok:
        config.check()
    else:
        with pytest.raises(ConfigError, match="GPIO"):
            config.check()


@pytest.mark.parametrize("password, problem", [
    ("", "DASHBOARD_PASSWORD"), ("short", "10 символов"), ("with space 123", "пробелы"),
    ("back\\slash1234", "косую"), ("quote'inside12", "кавычки"), ("p$ss#`w%rd=1", None)])
def test_dashboard_on_network_needs_a_password(tmp_path, password, problem):
    config = load(write(tmp_path, f"OPENAI_API_KEY=a\nDASHBOARD_ACCESS=network\nDASHBOARD_PASSWORD={password}"), {})
    if problem:
        with pytest.raises(ConfigError, match=problem):
            config.check()
    else:
        config.check()
        assert config.dashboard_password == password


@pytest.mark.parametrize("lines, url", [
    ("TUYA_API_KEY=sk-EU12", "https://openapi.tuyaeu.com"), ("TUYA_API_KEY=sk-WE12", "https://openapi-weaz.tuyaeu.com"),
    ("TUYA_API_KEY=sk-XX12", None), ("TUYA_API_KEY=abcdef", None),
    ("TUYA_API_KEY=sk-XX12\nTUYA_BASE_URL=https://openapi.tuyaeu.com", "https://openapi.tuyaeu.com"),
    ("TUYA_API_KEY=sk-EU12\nTUYA_BASE_URL=http://openapi.tuyaeu.com", None)])
def test_tuya_key_selects_the_region(tmp_path, lines, url):
    config = load(write(tmp_path, "OPENAI_API_KEY=a\n" + lines), {})
    if url:
        config.check()
        assert config.tuya_url == url
    else:
        with pytest.raises(ConfigError, match="TUYA"):
            config.check()
