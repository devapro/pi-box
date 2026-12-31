#!/usr/bin/env bash
# Writes the pi-box settings into the Hermes home. Called by deploy/common.sh.
# Uses `hermes config set`, which keeps every other setting and comment in place.
#
# Input (environment): HERMES, HERMES_HOME, STATE_DIR, WORKSPACE, LLM_MODEL,
# LLM_REASONING, BROWSER_ENGINE, LIGHTPANDA, OPENAI_API_KEY, OPENAI_BASE_URL,
# OPENROUTER_API_KEY, OPENROUTER_BASE_URL, LLM_PROVIDER, HERMES_API_KEY, SEARCH_PROVIDER, SEARCH_API_KEY.
set -euo pipefail

config="$HERMES_HOME/config.yaml"
env_file="$HERMES_HOME/.env"
stamp="$STATE_DIR/hermes-config.sha256"
defaults_stamp="$STATE_DIR/hermes-defaults-1" # bump the number to re-apply changed defaults

# --- secrets: replace only our own keys in ~/.hermes/.env ---
set_secret() {
    local name="$1" value="$2" temp
    temp="$(mktemp "$env_file.XXXXXX")"
    grep -v "^${name}=" "$env_file" > "$temp" || true
    if [ -n "$value" ]; then printf '%s=%s\n' "$name" "$value" >> "$temp"; fi
    chmod 600 "$temp"
    mv "$temp" "$env_file"
}
touch "$env_file"
chmod 600 "$env_file"
# Hermes gets only the key of the provider it thinks with.
custom_url() { if [ "$1" != "$2" ]; then printf '%s' "$1"; fi; }
if [ "$LLM_PROVIDER" = openrouter ]; then
    provider=openrouter
    set_secret OPENAI_API_KEY ""
    set_secret OPENAI_BASE_URL ""
    set_secret OPENROUTER_API_KEY "$OPENROUTER_API_KEY"
    set_secret OPENROUTER_BASE_URL "$(custom_url "$OPENROUTER_BASE_URL" https://openrouter.ai/api/v1)"
else
    provider=openai-api
    set_secret OPENAI_API_KEY "$OPENAI_API_KEY"
    set_secret OPENAI_BASE_URL "$(custom_url "$OPENAI_BASE_URL" https://api.openai.com/v1)"
    # Remove the OpenRouter key we wrote earlier, but not one the owner added by hand.
    if [ -n "$OPENROUTER_API_KEY" ] && grep -qxF "OPENROUTER_API_KEY=$OPENROUTER_API_KEY" "$env_file"; then
        set_secret OPENROUTER_API_KEY ""
        set_secret OPENROUTER_BASE_URL ""
    fi
fi
set_secret API_SERVER_ENABLED true
set_secret API_SERVER_HOST 127.0.0.1
set_secret API_SERVER_KEY "$HERMES_API_KEY"
if [ -n "$SEARCH_PROVIDER" ]; then
    case "$SEARCH_PROVIDER" in
        brave-free) set_secret BRAVE_SEARCH_API_KEY "$SEARCH_API_KEY" ;;
        *) set_secret "$(printf '%s' "$SEARCH_PROVIDER" | tr '[:lower:]' '[:upper:]')_API_KEY" "$SEARCH_API_KEY" ;;
    esac
fi

# --- settings that always follow .env, and the safety policy ---
# shellcheck disable=SC2016 # Hermes itself expands ${API_SERVER_KEY}
settings=(
    model.provider "$provider"
    model.default "$LLM_MODEL"
    agent.reasoning_effort "$LLM_REASONING"
    # Nobody can review a command by voice. "smart" would let a model approve it,
    # so ask always; pibox answers "deny" and unattended sessions are denied outright.
    approvals.mode manual
    approvals.timeout 15
    approvals.unattended_mode deny
    approvals.cron_mode deny
    # Music, volume, Bluetooth, the camera and the smart home live in the voice service (pibox_voice/tools/server.py). Hermes fills in the key itself.
    mcp_servers.pibox.url http://127.0.0.1:8650/mcp
    mcp_servers.pibox.headers '{"Authorization":"Bearer ${API_SERVER_KEY}"}'
    mcp_servers.pibox.timeout 60
    mcp_servers.pibox.enabled true
)
if [ -n "$SEARCH_PROVIDER" ]; then
    settings+=(web.search_backend "$SEARCH_PROVIDER")
fi
if [ "$BROWSER_ENGINE" = lightpanda ]; then
    # The server must not be called "browser": that is the name of the built-in
    # toolset, and enabling it would also bring browser_exec back.
    settings+=(
        mcp_servers.lightpanda.command "$LIGHTPANDA"
        mcp_servers.lightpanda.args
        '["mcp","--block-private-networks","--v8-max-heap-mb","256","--http-max-response-size","20000000","--locale","ru-RU"]'
        mcp_servers.lightpanda.env '{"LIGHTPANDA_DISABLE_TELEMETRY":"true"}'
        # Only page reading and form interaction: no file writes, no scripts.
        mcp_servers.lightpanda.tools.include
        '["goto","markdown","tree","links","findElement","click","fill","press","scroll","selectOption","setChecked","waitForSelector"]'
        mcp_servers.lightpanda.tools.resources false
        mcp_servers.lightpanda.tools.prompts false
        mcp_servers.lightpanda.timeout 60
        mcp_servers.lightpanda.idle_timeout_seconds 600
        mcp_servers.lightpanda.enabled true
    )
elif grep -q '^  lightpanda:' "$config" 2>/dev/null; then
    settings+=(mcp_servers.lightpanda.enabled false)
fi

# --- defaults: written once, later edits by the user are kept ---
defaults=(
    # Everything a voice assistant needs. No execute_code/browser_exec: they run
    # arbitrary Python and would be refused anyway. No clarify: it waits for a UI.
    platform_toolsets.api_server
    '["web","terminal","file","skills","todo","memory","session_search","cronjob"]'
    # Show browser tools to the model directly: looking them up costs an extra LLM call.
    tools.tool_search.enabled off
    terminal.cwd "$WORKSPACE"
    # No unpinned background downloads: default plugins also cost ~200 MB of RAM.
    security.allow_lazy_installs false
)

apply() {
    while [ $# -gt 0 ]; do
        "$HERMES" config set "$1" "$2" > "$STATE_DIR/hermes-config.log" 2>&1 || {
            echo "  Не удалось записать $1:" >&2
            cat "$STATE_DIR/hermes-config.log" >&2
            exit 1
        }
        shift 2
    done
}

# Each `config set` starts Python (seconds on a Pi), so skip them when nothing changed.
fingerprint() { { printf '%s\n' "${settings[@]}"; cat "$config" 2>/dev/null; } | sha256sum; }
if [ -e "$defaults_stamp" ] && [ "$(cat "$stamp" 2>/dev/null)" = "$(fingerprint)" ]; then
    exit 0
fi
echo "  Записываю настройки Hermes, это займёт пару минут"
apply "${settings[@]}"
if [ ! -e "$defaults_stamp" ]; then
    apply "${defaults[@]}"
    touch "$defaults_stamp"
fi
fingerprint > "$stamp"
