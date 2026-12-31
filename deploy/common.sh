# shellcheck shell=bash
# Shared by install.sh and ./pibox. Expects ROOT to be set.

STATE_DIR="$ROOT/.state"
VENV="$ROOT/.venv"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
HERMES="$HERMES_HOME/hermes-agent/.hermes/bin/hermes"
LIGHTPANDA="$STATE_DIR/bin/lightpanda"
WORKSPACE="$HOME/pibox-workspace"
UNITS=(pibox-hermes.service pibox.service)
DASHBOARD_UNIT=pibox-dashboard.service # runs only with DASHBOARD_ACCESS=network
DASHBOARD_PORT=9119
export HERMES HERMES_HOME STATE_DIR LIGHTPANDA WORKSPACE VENV UNITS DASHBOARD_UNIT DASHBOARD_PORT

if [ -t 1 ]; then BOLD=$'\033[1m'; RED=$'\033[31m'; RESET=$'\033[0m'; else BOLD=""; RED=""; RESET=""; fi
step() { printf '\n%s==> %s%s\n' "$BOLD" "$1" "$RESET"; }
info() { printf '  %s\n' "$1"; }
die() { printf '\n%sОшибка:%s %s\n' "$RED" "$RESET" "$1" >&2; exit 1; }

# env_get NAME [DEFAULT]: one value from .env as the daemon sees it: choices in lower case, defaults from config.py.
# DEFAULT is only for settings that config.py does not have.
env_get() {
    PYTHONPATH="$ROOT" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import pathlib, sys
from pibox_voice.config import parse_env, shell_value
values = parse_env(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print(shell_value(values, *sys.argv[2:]), end="")' "$ROOT/.env" "$@"
}

# The same for a choice that config.py does not have, so that True or LightPanda work as well.
env_choice() { env_get "$@" | tr '[:upper:]' '[:lower:]'; }

load_settings() {
    OPENAI_API_KEY="$(env_get OPENAI_API_KEY)"
    OPENAI_BASE_URL="$(env_get OPENAI_BASE_URL)"
    OPENROUTER_API_KEY="$(env_get OPENROUTER_API_KEY)"
    OPENROUTER_BASE_URL="$(env_get OPENROUTER_BASE_URL)"
    LLM_PROVIDER="$(env_get LLM_PROVIDER)"
    LLM_MODEL="$(env_get LLM_MODEL)"
    # OpenRouter names models vendor/model; a bare name is an OpenAI one.
    if [ "$LLM_PROVIDER" = openrouter ]; then
        case "$LLM_MODEL" in */*) ;; *) LLM_MODEL="openai/$LLM_MODEL" ;; esac
    fi
    LLM_REASONING="$(env_choice LLM_REASONING low)"
    BROWSER_ENGINE="$(env_choice BROWSER_ENGINE lightpanda)"
    SEARCH_PROVIDER="$(env_choice SEARCH_PROVIDER)"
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

dashboard_on_network() { [ "$(env_get DASHBOARD_ACCESS)" = network ]; }

# The web interface is prebuilt (deploy/build-dashboard.sh): building it takes over 1 GB of RAM.
# Unpacks it once and prints the folder.
dashboard_files() {
    local archive="$ROOT/deploy/hermes-dashboard.tar.gz" target
    target="$STATE_DIR/dashboard-$(sha256sum "$archive" | cut -c1-12)"
    if [ ! -f "$target/index.html" ]; then
        rm -rf "${STATE_DIR:?}"/dashboard-*
        mkdir -p "$target.part"
        tar -xzf "$archive" -C "$target.part"
        mv "$target.part" "$target"
    fi
    printf '%s' "$target"
}

# The sign-in goes only to the dashboard service, not into the Hermes settings.
# config.py allows no quotes or backslashes in the password, so systemd reads it literally.
configure_dashboard() {
    local file="$STATE_DIR/dashboard.env" files secret
    if ! dashboard_on_network; then
        rm -f "${file:?}"
        return 0
    fi
    files="$(dashboard_files)"
    # Signs the browser sessions: stable, so that a restart does not sign everyone out.
    secret="$({ printf 'dashboard:'; cat "$STATE_DIR/secrets.env"; } | sha256sum | cut -c1-64)"
    (umask 077; cat > "$file.part" <<ENV
HERMES_WEB_DIST='$files'
HERMES_DASHBOARD_BASIC_AUTH_USERNAME='admin'
HERMES_DASHBOARD_BASIC_AUTH_PASSWORD='$(env_get DASHBOARD_PASSWORD)'
HERMES_DASHBOARD_BASIC_AUTH_SECRET='$secret'
ENV
    )
    mv "$file.part" "$file"
}

# apply_dashboard_service [no-start]: make the service match DASHBOARD_ACCESS.
apply_dashboard_service() {
    if dashboard_on_network; then
        sudo systemctl enable --quiet "$DASHBOARD_UNIT"
        [ "${1:-}" = no-start ] || sudo systemctl --no-block restart "$DASHBOARD_UNIT" # it waits for Hermes
    elif systemctl is-enabled --quiet "$DASHBOARD_UNIT" 2>/dev/null; then
        sudo systemctl disable --quiet --now "$DASHBOARD_UNIT"
    fi
}

dashboard_addresses() {
    local address
    for address in $(hostname -I 2>/dev/null); do
        case "$address" in *:*) ;; *) info "  http://$address:$DASHBOARD_PORT" ;; esac
    done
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
