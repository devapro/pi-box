#!/usr/bin/env bash
# Filter for config.txt: `i2s-block.sh add|remove < old > new`. Idempotent.
set -euo pipefail

begin="# >>> pi-box >>>"
end="# <<< pi-box <<<"

# Everything except our block; $(...) also drops trailing blank lines.
rest="$(sed "/^${begin}\$/,/^${end}\$/d")"
printf '%s\n' "$rest"
[ "$1" = add ] || exit 0

printf '\n%s\n[all]\ndtparam=i2s=on\ndtparam=audio=off\n' "$begin"
# The overlay must not be loaded twice if the owner already enabled it.
if ! grep -qE '^[[:space:]]*dtoverlay=googlevoicehat-soundcard' <<< "$rest"; then
    echo "dtoverlay=googlevoicehat-soundcard"
fi
echo "$end"
