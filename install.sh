#!/usr/bin/env bash
# pi-box installer. Safe to run again at any time: it repairs and updates.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/common.sh
. "$ROOT/deploy/common.sh"

# --- pinned versions ---
HERMES_VERSION="v1.1.0"
HERMES_COMMIT="064c0c9df2d1df27a813b5978bcd11fd757dcb2d"
HERMES_INSTALLER_SHA256="4ce214a9ab9b862c1c950f2fa7fc5cb7d8da4e62fae82e3f775e82ce8ed0265c"
LIGHTPANDA_VERSION="1.0.10"
LIGHTPANDA_SHA256_AARCH64="3e48324f29e8894e37794f32d6169b8f5a69bbbeda4744389f8511f0ce6c1260"
LIGHTPANDA_SHA256_X86_64="72b2d02b9deddbd168e9aef5ee57636fd016585413d26f6d5846d48944343e82"
PIPER_URL="https://huggingface.co/rhasspy/piper-voices/resolve/97f2183611472245675bc257b5849a85ad0e853e/ru/ru_RU/dmitri/medium"
PIPER_SHA256="9ed9941bac7373f2ec1be36627e0e71a349a59ca5522d4363fd50701db05193a"
PIPER_JSON_SHA256="c3741c9c1558fc38e902fd80d39155c32a7d019d7d17e3a43eac66b7bd3fbe09"
TINYASR_URL="https://huggingface.co/TelegramMessenger/TinyASR/resolve/0b8ad96c026b90e3d47e20fa2b3d7b0c87a68239/models"
TINYASR_FILES=( # name, SHA256 of the archive, SHA256 of the unpacked file
    "en-ru-uk.tzf 5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53 78ab8bfdf294829dcc804ec9403283bb9ce4e69483ea59812c49ea5934b7ee69"
    "silero_vad.onnx 4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13 f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"
    "tinylid.bin 40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876 fd4535843d26625a3267b5ca269e145007c62188da718672930bb409653e64bc"
)
GIGAAM_URL="https://huggingface.co/csukuangfj/sherpa-onnx-nemo-transducer-punct-giga-am-v4-ru-en-2026-11-28/resolve/963201ca6ea635f0c37efa8b1d1ab62f9b47cdb1"
GIGAAM_FILES=( # name, SHA256
    "encoder.int8.onnx fb46dc31e87e4984dae9a2505dceb2cb9bf7b45dc12992dd09425dc0a773ce9d"
    "decoder.onnx af4b2b18119edd8886f7f1707e425fdf6d33b04fecee10694946c097b75073d2"
    "joiner.onnx 5dd00da87105cefba92ee239a04d6e1fdb8b22c3e8240223aa435da732828aee"
    "tokens.txt 4af4f59269ff664ea6a55838b12fa0cb5e07bd5e019202b4d38b3fbc9275e923"
)
VOSK_MODEL="vosk-model-small-ru-0.22"
VOSK_SHA256="961d5ff98a17f4aa6de69864d0aa71fa5bac682301d2b5d17a3f24c5c99a46d4"

REBOOT=true
TEST=false
usage() {
    cat <<'TEXT'
Использование: ./install.sh [--no-reboot] [--test]
  --no-reboot  не перезагружать автоматически после включения I2S
  --test       для проверки в контейнере: пропустить проверку архитектуры и модели
               платы, настройку I2S, памяти и systemd, перезагрузку
TEXT
}
for argument in "$@"; do
    case "$argument" in
        --no-reboot) REBOOT=false ;;
        --test) TEST=true; REBOOT=false ;;
        -h | --help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

# Otherwise every Hermes command may start downloading default plugins (Google, mobile app).
export HERMES_DISABLE_LAZY_INSTALLS=1

NEED_REBOOT=false
APT_UPDATED=false

# fetch URL SHA256 TARGET: download once, verify, publish atomically.
fetch() {
    local url="$1" sum="$2" target="$3"
    if [ -f "$target" ] && echo "$sum  $target" | sha256sum --check --status; then return 0; fi
    mkdir -p "$(dirname "$target")"
    info "Скачиваю $(basename "$target")"
    curl -fL --retry 5 --retry-delay 3 --retry-all-errors --connect-timeout 20 -sS -o "$target.part" "$url" \
        || die "не удалось скачать $url"
    # A bad download stays as .part and is overwritten by the next attempt.
    echo "$sum  $target.part" | sha256sum --check --status || die "контрольная сумма не совпала: $url"
    mv "$target.part" "$target"
}

apt_install() {
    local missing=() package
    for package in "$@"; do
        [[ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null)" == *"install ok installed"* ]] || missing+=("$package")
    done
    [ ${#missing[@]} -gt 0 ] || return 0
    info "Ставлю пакеты: ${missing[*]}"
    if [ "$APT_UPDATED" = false ]; then
        sudo apt-get -o DPkg::Lock::Timeout=300 update -qq || die "apt-get update не выполнен. Проверьте интернет"
        APT_UPDATED=true
    fi
    sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
        apt-get -o DPkg::Lock::Timeout=300 install -y -qq --no-install-recommends "${missing[@]}" > /dev/null \
        || die "не удалось установить пакеты: ${missing[*]}"
}

is_raspberry_pi() { grep -q "Raspberry Pi" /proc/device-tree/model 2>/dev/null; }

check_system() {
    step "Проверяю систему"
    [ "$(id -u)" -ne 0 ] || die "запускайте от обычного пользователя, без sudo: ./install.sh"
    command -v sudo > /dev/null || die "нужна программа sudo"
    case "$ROOT$HOME" in *[[:space:]\|]*) die "путь к папке не должен содержать пробелов: $ROOT" ;; esac
    if [ "$TEST" = false ]; then
        [ "$(uname -m)" = aarch64 ] || die "нужна 64-битная система (aarch64), а здесь $(uname -m). На Raspberry Pi поставьте Raspberry Pi OS Lite 64-bit"
        is_raspberry_pi || info "Это не Raspberry Pi: I2S и GPIO настройте сами (docs/wiring.md, «Другие платы»)"
        [ -d /run/systemd/system ] || die "нужна система с systemd"
    fi
    local version free_mb needed_mb=6000
    # shellcheck source=/dev/null
    version="$(. /etc/os-release && echo "${VERSION_ID:-0}")"
    [ "${version%%.*}" -ge 13 ] 2>/dev/null || die "нужна Raspberry Pi OS или другая система на Debian 13 (trixie) или новее, а здесь версия $version"
    [ ! -x "$HERMES" ] || needed_mb=1500
    free_mb="$(df -Pm "$HOME" | awk 'NR == 2 { print $4 }')"
    [ "$free_mb" -ge "$needed_mb" ] || die "мало места: свободно $free_mb МБ, нужно $needed_mb МБ"
    [ -f "$ROOT/.env" ] || die "нет файла .env. Выполните: cp .env.example .env && nano .env"
    chmod 600 "$ROOT/.env"
    mkdir -p "$STATE_DIR/bin" "$ROOT/models" "$WORKSPACE/music"
    chmod 700 "$STATE_DIR"
    sudo -v || die "нужны права sudo"
}

install_packages() {
    step "Системные пакеты"
    # libatomic1 is needed by the Node.js that Hermes downloads.
    apt_install ca-certificates curl git python3 python3-venv alsa-utils libatomic1 xz-utils ffmpeg
}

pip_install() {
    # Wheels only: the Pi must not compile anything heavy.
    "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --no-input --retries 10 \
        --only-binary=:all: --require-hashes "$@" || die "не удалось установить пакеты Python"
}

# The local engine in use: STT_PROVIDER itself, or STT_FALLBACK next to a cloud one. The other is not downloaded.
install_local_stt() {
    local engine name sum unpacked target
    engine="$(env_get STT_PROVIDER)"
    case "$engine" in openai | openrouter) engine="$(env_get STT_FALLBACK)" ;; esac
    case "$engine" in
        tinyasr)
            info "Локальное распознавание речи TinyASR"
            for name in "${TINYASR_FILES[@]}"; do
                read -r name sum unpacked <<< "$name"
                target="$ROOT/models/tinyasr/$name"
                if [ -f "$target" ] && echo "$unpacked  $target" | sha256sum --check --status; then continue; fi
                fetch "$TINYASR_URL/$name.gz" "$sum" "$STATE_DIR/$name.gz"
                mkdir -p "$ROOT/models/tinyasr"
                gunzip -c "$STATE_DIR/$name.gz" > "$target.part"
                mv "$target.part" "$target"
                rm -f "${STATE_DIR:?}/$name.gz"
            done
            ;;
        gigaam)
            info "Локальное распознавание речи GigaAM-v4"
            pip_install -r "$ROOT/requirements-gigaam.txt"
            for name in "${GIGAAM_FILES[@]}"; do
                read -r name sum <<< "$name"
                fetch "$GIGAAM_URL/$name" "$sum" "$ROOT/models/gigaam/$name"
            done
            ;;
        none) ;;
        *) die "install.sh не умеет устанавливать распознавание $engine" ;;
    esac
}

install_voice() {
    step "Голосовой сервис"
    if ! "$VENV/bin/python" -m pip --version > /dev/null 2>&1; then
        python3 -m venv --clear "$VENV"
    fi
    pip_install -r "$ROOT/requirements.txt"
    if [ "$(env_choice INSTALL_PIPER true)" = true ] || [ "$(env_get TTS_ENGINE)" = piper ]; then
        info "Локальный голос Piper"
        pip_install -r "$ROOT/requirements-piper.txt"
        fetch "$PIPER_URL/ru_RU-dmitri-medium.onnx" "$PIPER_SHA256" "$ROOT/models/ru_RU-dmitri-medium.onnx"
        fetch "$PIPER_URL/ru_RU-dmitri-medium.onnx.json" "$PIPER_JSON_SHA256" "$ROOT/models/ru_RU-dmitri-medium.onnx.json"
    fi
    install_local_stt
    if [ "$(env_get WAKE_ENGINE)" = vosk ]; then
        info "Слово активации через Vosk"
        # srt, a dependency of vosk, is pure Python and is published without a wheel.
        pip_install --no-binary=srt -r "$ROOT/requirements-vosk.txt"
        if [ ! -d "$ROOT/models/$VOSK_MODEL" ]; then
            local zip="$STATE_DIR/$VOSK_MODEL.zip" unpack
            fetch "https://alphacephei.com/vosk/models/$VOSK_MODEL.zip" "$VOSK_SHA256" "$zip"
            unpack="$(mktemp -d "$ROOT/models/.unpack.XXXXXX")"
            python3 -m zipfile -e "$zip" "$unpack"
            mv "$unpack/$VOSK_MODEL" "$ROOT/models/$VOSK_MODEL"
            rmdir "$unpack"
            rm -f "${zip:?}"
        fi
    fi
}

install_hermes() {
    step "Hermes Agent $HERMES_VERSION"
    local stamp="$STATE_DIR/hermes-commit" installer="$STATE_DIR/hermes-install.sh" stage
    if [ "$(cat "$stamp" 2>/dev/null)" = "$HERMES_COMMIT" ] && "$HERMES" --version > /dev/null 2>&1; then
        info "Уже установлен"
        return 0
    fi
    info "Это самый долгий шаг. Подробности: tail -f .state/hermes-install.log"
    fetch "https://raw.githubusercontent.com/NousResearch/hermes-agent/$HERMES_COMMIT/scripts/install.sh" \
        "$HERMES_INSTALLER_SHA256" "$installer"
    # The stages are run one by one to leave out "products": it builds the terminal
    # and web interfaces with Node, needs over 1 GB of RAM and is not used here.
    for stage in prerequisites repository venv python-deps config complete; do
        info "Этап: $stage"
        bash "$installer" --stage "$stage" --non-interactive --skip-browser --skip-computer-use \
            --no-gateway-service --hermes-home "$HERMES_HOME" --commit "$HERMES_COMMIT" \
            >> "$STATE_DIR/hermes-install.log" 2>&1 < /dev/null \
            || { tail -n 25 "$STATE_DIR/hermes-install.log" >&2
                 die "Hermes не установился (этап $stage). Полный журнал: .state/hermes-install.log. Запустите ./install.sh ещё раз"; }
    done
    "$HERMES" --version > /dev/null || die "Hermes установлен, но не запускается"
    echo "$HERMES_COMMIT" > "$stamp"
}

install_browser() {
    [ "$BROWSER_ENGINE" = lightpanda ] || return 0
    step "Браузер Lightpanda $LIGHTPANDA_VERSION"
    local arch sum
    arch="$(uname -m)"
    case "$arch" in
        aarch64) sum="$LIGHTPANDA_SHA256_AARCH64" ;;
        x86_64) sum="$LIGHTPANDA_SHA256_X86_64" ;;
        *) die "нет сборки Lightpanda для $arch" ;;
    esac
    fetch "https://github.com/lightpanda-io/browser/releases/download/$LIGHTPANDA_VERSION/lightpanda-$arch-linux" \
        "$sum" "$LIGHTPANDA"
    chmod 755 "$LIGHTPANDA"
    LIGHTPANDA_DISABLE_TELEMETRY=true "$LIGHTPANDA" version > /dev/null 2>&1 || die "Lightpanda не запускается"
}

configure() {
    step "Настройки"
    if ! grep -qE '^HERMES_API_KEY=[0-9a-f]{64}$' "$STATE_DIR/secrets.env" 2>/dev/null; then
        (umask 077; printf 'HERMES_API_KEY=%s\n' "$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" > "$STATE_DIR/secrets.env")
    fi
    configure_hermes
    configure_dashboard
    info "Записаны"
}

# replace_file SOURCE TARGET: keep a dated backup, then replace.
replace_file() {
    sudo cp "$2" "$2.pibox-$(date +%Y%m%d-%H%M%S).bak"
    sudo cp "$1" "$2"
}

configure_zram() {
    if ! grep -q zram /proc/swaps; then
        apt_install systemd-zram-generator
        printf '[zram0]\nzram-size = ram / 2\ncompression-algorithm = zstd\n' \
            | sudo tee /etc/systemd/zram-generator.conf > /dev/null
        sudo systemctl daemon-reload
        sudo systemctl start systemd-zram-setup@zram0.service || info "zram включится после перезагрузки"
    fi
}

# Boards other than Raspberry Pi: sound comes from the owner's own overlay or a USB card.
configure_other_board() {
    step "GPIO и память"
    [ -n "$(env_get AUDIO_DEVICE)" ] || info "ВНИМАНИЕ: укажите в .env звуковое устройство AUDIO_DEVICE, список: arecord -l"
    # Raspberry Pi OS has this group and rule, plain Debian does not.
    sudo groupadd --force --system gpio
    echo 'SUBSYSTEM=="gpio", KERNEL=="gpiochip*", GROUP="gpio", MODE="0660"' \
        | sudo tee /etc/udev/rules.d/60-pibox-gpio.rules > /dev/null
    sudo udevadm control --reload
    sudo udevadm trigger --subsystem-match=gpio
    configure_zram
}

configure_board() {
    step "Звук I2S и память"
    local boot=/boot/firmware temp
    [ -f "$boot/config.txt" ] || die "не найден $boot/config.txt"
    temp="$(mktemp)"

    "$ROOT/deploy/i2s-block.sh" add < "$boot/config.txt" > "$temp"
    if ! cmp -s "$temp" "$boot/config.txt"; then
        replace_file "$temp" "$boot/config.txt"
        NEED_REBOOT=true
        info "Включён I2S (копия config.txt сохранена рядом)"
    fi
    if grep -qE '^[[:space:]]*dtoverlay=max98357a' "$boot/config.txt"; then
        info "ВНИМАНИЕ: в config.txt есть dtoverlay=max98357a, он мешает микрофону. Удалите эту строку"
    fi
    [ -e /proc/asound/sndrpigooglevoi ] || NEED_REBOOT=true

    # Raspberry Pi firmware turns the memory controller off; without it MemoryMax does nothing.
    if ! grep -qw memory /sys/fs/cgroup/cgroup.controllers && ! grep -qw cgroup_enable=memory "$boot/cmdline.txt"; then
        sed '1 s/[[:space:]]*$/ cgroup_enable=memory/' "$boot/cmdline.txt" > "$temp"
        replace_file "$temp" "$boot/cmdline.txt"
        NEED_REBOOT=true
        info "Включён учёт памяти для сервисов"
    fi
    rm -f "${temp:?}"
    configure_zram
}

configure_devices() {
    step "Bluetooth и камера"
    apt_install bluez bluez-alsa-utils rfkill
    # Only playing to speakers. Without this the board would also offer itself as a speaker.
    # keep-alive: an answer consists of several sounds, and the speaker must not fall asleep between them.
    sudo mkdir -p /etc/systemd/system/bluealsa.service.d
    printf '[Service]\nExecStart=\nExecStart=/usr/bin/bluealsa -S --keep-alive=5 -p a2dp-source\n' \
        | sudo tee /etc/systemd/system/bluealsa.service.d/pibox.conf > /dev/null
    sudo systemctl daemon-reload
    sudo systemctl disable --quiet --now bluealsa-aplay.service || true
    sudo rfkill unblock bluetooth || info "Bluetooth не включился, проверка: rfkill list"
    sudo systemctl enable --quiet bluetooth.service bluealsa.service || true
    sudo systemctl restart bluealsa.service || info "Звук по Bluetooth не запустился: journalctl -u bluealsa"
    if is_raspberry_pi; then
        command -v rpicam-still > /dev/null || apt_install rpicam-apps-lite
    fi
}

install_services() {
    step "Сервисы"
    local unit
    for unit in "${UNITS[@]}" "$DASHBOARD_UNIT"; do
        sed -e "s|@USER@|$(id -un)|g" -e "s|@HOME@|$HOME|g" -e "s|@ROOT@|$ROOT|g" -e "s|@HERMES@|$HERMES|g" \
            -e "s|@HERMES_HOME@|$HERMES_HOME|g" -e "s|@WORKSPACE@|$WORKSPACE|g" \
            "$ROOT/deploy/$unit" > "$STATE_DIR/$unit"
        [ "$TEST" = true ] || sudo install -m 644 "$STATE_DIR/$unit" "/etc/systemd/system/$unit"
    done
    if [ "$TEST" = true ]; then
        info "Режим --test: файлы сервисов подготовлены в .state, но не установлены"
        return 0
    fi
    sudo usermod -aG audio,gpio,video "$(id -un)"
    sudo systemctl daemon-reload
    sudo systemctl enable --quiet "${UNITS[@]}"
    if [ "$NEED_REBOOT" = false ]; then
        sudo systemctl restart "${UNITS[@]}"
        apply_dashboard_service
    else
        apply_dashboard_service no-start
    fi
}

finish() {
    if [ "$NEED_REBOOT" = true ]; then
        step "Почти готово: нужна перезагрузка, чтобы заработал звук"
        info "После неё помощник запустится сам. Проверка: ./pibox doctor"
        if [ "$REBOOT" = true ]; then
            info "Перезагрузка через 10 секунд, Ctrl+C отменяет. SSH отключится – это нормально"
            sleep 10
            sudo systemctl reboot
        else
            info "Выполните: sudo reboot"
        fi
        return 0
    fi
    step "Готово"
    info "Скажите «Hey Jarvis» или нажмите кнопку. Проверка: ./pibox doctor"
    if dashboard_on_network; then info "Панель Hermes: ./pibox dashboard покажет адреса"; fi
}

check_system
install_packages
check_settings
load_settings
install_voice
install_hermes
install_browser
configure
if [ "$TEST" = false ]; then
    if is_raspberry_pi; then configure_board; else configure_other_board; fi
    configure_devices
fi
install_services
finish
