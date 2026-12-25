# shellcheck shell=bash
# Shared by install.sh and ./pibox. Expects ROOT to be set.

STATE_DIR="$ROOT/.state"
VENV="$ROOT/.venv"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES="$HERMES_HOME/hermes-agent/.hermes/bin/hermes"
LIGHTPANDA="$STATE_DIR/bin/lightpanda"
WORKSPACE="$HOME/pibox-workspace"
UNITS=(pibox-hermes.service pibox.service)
export HERMES HERMES_HOME STATE_DIR LIGHTPANDA WORKSPACE VENV UNITS

if [ -t 1 ]; then BOLD=$'\033[1m'; RED=$'\033[31m'; RESET=$'\033[0m'; else BOLD=""; RED=""; RESET=""; fi
step() { printf '\n%s==> %s%s\n' "$BOLD" "$1" "$RESET"; }
info() { printf '  %s\n' "$1"; }
die() { printf '\n%sОшибка:%s %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }

# One value from .env, read by the same parser the daemon uses.
env_get() {
    PYTHONPATH="$ROOT" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import pathlib, sys
from pibox_voice.config import parse_env
values = parse_env(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print(values.get(sys.argv[2]) or sys.argv[3], end="")' "$ROOT/.env" "$1" "${2:-}"
}

load_settings() {
    OPENAI_API_KEY="$(env_get OPENAI_API_KEY)"
    OPENAI_BASE_URL="$(env_get OPENAI_BASE_URL https://api.openai.com/v1)"
    OPENROUTER_API_KEY="$(env_get OPENROUTER_API_KEY)"
    OPENROUTER_BASE_URL="$(env_get OPENROUTER_BASE_URL https://openrouter.ai/api/v1)"
    LLM_PROVIDER="$(env_get LLM_PROVIDER openai | tr '[:upper:]' '[:lower:]')"
    LLM_MODEL="$(env_get LLM_MODEL gpt-6-luna)"
    # OpenRouter names models vendor/model; a bare name is an OpenAI one.
    if [ "$LLM_PROVIDER" = openrouter ]; then
        case "$LLM_MODEL" in */*) ;; *) LLM_MODEL="openai/$LLM_MODEL" ;; esac
    fi
    LLM_REASONING="$(env_get LLM_REASONING low)"
    BROWSER_ENGINE="$(env_get BROWSER_ENGINE lightpanda)"
    SEARCH_PROVIDER="$(env_get SEARCH_PROVIDER)"
    SEARCH_API_KEY="$(env_get SEARCH_API_KEY)"
    export OPENAI_API_KEY OPENAI_BASE_URL OPENROUTER_API_KEY OPENROUTER_BASE_URL LLM_PROVIDER LLM_MODEL \
        LLM_REASONING BROWSER_ENGINE SEARCH_PROVIDER SEARCH_API_KEY

    case "$BROWSER_ENGINE" in
        lightpanda | none) ;;
        chromium) die "BROWSER_ENGINE=chromium не поддерживается: Hermes управляет Chromium только через произвольные Python-скрипты, а они запрещены (docs/SPEC.md, раздел 9). Укажите lightpanda или none" ;;
        *) die "BROWSER_ENGINE=$BROWSER_ENGINE: допустимо lightpanda или none" ;;
    esac
    case "$LLM_REASONING" in
        none | minimal | low | medium | high) ;;
        *) die "LLM_REASONING=$LLM_REASONING: допустимо none, minimal, low, medium, high" ;;
    esac
    case "$SEARCH_PROVIDER" in
        "") ;;
        tavily | exa | parallel | firecrawl | perplexity | keenable | brave-free)
            [ -n "$SEARCH_API_KEY" ] || die "указан SEARCH_PROVIDER=$SEARCH_PROVIDER, но SEARCH_API_KEY пуст" ;;
        *) die "SEARCH_PROVIDER=$SEARCH_PROVIDER: допустимо tavily, exa, parallel, firecrawl, perplexity, keenable, brave-free" ;;
    esac
}

configure_hermes() {
    HERMES_API_KEY="$(sed -n 's/^HERMES_API_KEY=//p' "$STATE_DIR/secrets.env")"
    export HERMES_API_KEY
    "$ROOT/deploy/configure-hermes.sh"
}

# Checks every daemon setting; the message is already in Russian.
check_settings() {
    (cd "$ROOT" && PYTHONDONTWRITEBYTECODE=1 python3 -c '
import sys
from pibox_voice.config import ConfigError, load
try:
    load().check()
except ConfigError as exc:
    sys.exit(str(exc))') || die "исправьте .env (nano .env) и запустите команду снова"
}
