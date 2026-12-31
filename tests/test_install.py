"""The shell side: deploy/common.sh reads .env like the daemon, and what is written twice agrees with config.py."""
import re
import subprocess
from dataclasses import fields

import pytest

from pibox_voice.config import LOCAL_STT, ROOT, Config, parse_env
from pibox_voice.speech.local_stt import FILES

INSTALL = (ROOT / "install.sh").read_text()
CONFIGURE_HERMES = (ROOT / "deploy" / "configure-hermes.sh").read_text()
# Addresses for tests and proxies, and a key that install.sh generates.
UNDOCUMENTED = {"OPENAI_BASE_URL", "OPENROUTER_BASE_URL", "YANDEX_TTS_URL", "HERMES_URL", "HERMES_API_KEY"}


@pytest.fixture
def shell(tmp_path):
    """Run a script after common.sh, in a copy of the repository that has only the settings."""
    (tmp_path / "pibox_voice").symlink_to(ROOT / "pibox_voice")

    def run(settings: str, script: str) -> str:
        (tmp_path / ".env").write_text(settings, encoding="utf-8")
        command = f'set -euo pipefail\nROOT="{tmp_path}"\n. "{ROOT}/deploy/common.sh"\n{script}'
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=30,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LC_ALL": "C.UTF-8"})
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout
    return run


def test_shell_takes_defaults_from_config(shell):
    assert shell("LLM_MODEL=\n", """load_settings
        echo "$LLM_PROVIDER $LLM_MODEL $OPENAI_BASE_URL $OPENROUTER_BASE_URL $LLM_REASONING $BROWSER_ENGINE"
        """).split() == [Config.llm_provider, Config.llm_model, Config.openai_base_url, Config.openrouter_base_url,
                         "low", "lightpanda"]


def test_shell_ignores_the_letter_case_of_choices_only(shell):
    settings = ("LLM_PROVIDER=OpenRouter\nLLM_MODEL=Vendor/Model\nLLM_REASONING=High\nBROWSER_ENGINE=None\n"
                "SEARCH_PROVIDER=Tavily\nSEARCH_API_KEY=KeY\nDASHBOARD_ACCESS=Network\n")
    assert shell(settings, """load_settings; dashboard_on_network
        echo "$LLM_PROVIDER $LLM_MODEL $LLM_REASONING $BROWSER_ENGINE $SEARCH_PROVIDER $SEARCH_API_KEY"
        """).split() == ["openrouter", "Vendor/Model", "high", "none", "tavily", "KeY"]


def test_a_bad_choice_is_left_to_check_settings(shell):
    assert shell("DASHBOARD_ACCESS=Up\n", "env_get DASHBOARD_ACCESS; dashboard_on_network || echo ' off'") == "Up off\n"


def install_voice(shell, settings: str) -> str:
    """What install_voice() of install.sh would install. Nothing is downloaded."""
    functions = "\n".join(re.search(rf"^{name}\(\) {{\n.*?^}}\n", INSTALL, re.M | re.S)[0]
                          for name in ("install_local_stt", "install_voice"))
    return shell(settings, f"""{functions}
        pip_install() {{ echo "pip ${{!#}}"; }}
        fetch() {{ echo "fetch $3"; }}
        TINYASR_FILES=(); GIGAAM_FILES=("encoder sum"); PIPER_URL=; PIPER_SHA256=; PIPER_JSON_SHA256=; GIGAAM_URL=
        VOSK_MODEL=vosk; mkdir -p "$ROOT/models/vosk" "$VENV/bin"; ln -sf /bin/true "$VENV/bin/python"
        install_voice""")


@pytest.mark.parametrize("settings, expected", [
    ("", {"piper", "TinyASR"}),
    ("INSTALL_PIPER=True\nSTT_FALLBACK=None", {"piper"}),
    ("INSTALL_PIPER=False\nTTS_ENGINE=Piper\nSTT_FALLBACK=GigaAM", {"piper", "GigaAM"}),
    ("INSTALL_PIPER=FALSE\nWAKE_ENGINE=Vosk\nSTT_PROVIDER=GigaAM", {"vosk", "GigaAM"}),
    ("INSTALL_PIPER=false\nSTT_PROVIDER=OpenRouter\nSTT_FALLBACK=none", set())])
def test_engines_are_installed_in_any_letter_case(shell, settings, expected):
    output = install_voice(shell, settings)
    found = {name for name in ("piper", "vosk") if f"requirements-{name}.txt" in output}
    assert found | {name for name in ("TinyASR", "GigaAM") if name in output} == expected


@pytest.mark.parametrize("engine", LOCAL_STT)
def test_every_local_recognition_can_be_installed(shell, engine):
    install_voice(shell, f"STT_PROVIDER={engine}")
    names = re.search(rf"^{engine.upper()}_FILES=\(.*?\n(.*?)^\)", INSTALL, re.M | re.S)[1]
    assert set(re.findall(r'^\s*"(\S+) ', names, re.M)) == set(FILES[engine])


def test_values_written_twice_agree():
    assert f"mcp_servers.pibox.url http://127.0.0.1:{Config.tools_port}/mcp\n" in CONFIGURE_HERMES
    for url in (Config.openai_base_url, Config.openrouter_base_url):
        assert f'_BASE_URL" {url})"' in CONFIGURE_HERMES
    assert f'"$ROOT/{Config.piper_model}"' in INSTALL and f'"$ROOT/{Config.models_dir}/gigaam/' in INSTALL
    vosk = re.search(r'^VOSK_MODEL="(.+)"', INSTALL, re.M)[1]
    assert f'"{Config.models_dir}/{vosk}"' in (ROOT / "pibox_voice" / "voice" / "wake.py").read_text()
    unit = (ROOT / "deploy" / "pibox.service").read_text()
    state = re.search(r"^StateDirectory=(.+)", unit, re.M)[1]
    assert Config.memory_file.startswith(f"/var/lib/{state}/")
    assert Config.music_dir == "~/pibox-workspace/music" and "ReadWritePaths=@WORKSPACE@/music\n" in unit


def test_every_setting_is_in_the_example_file():
    documented = parse_env((ROOT / ".env.example").read_text(encoding="utf-8")).keys()
    settings = {item.metadata["env"] for item in fields(Config) if "env" in item.metadata}
    assert settings - documented == UNDOCUMENTED
