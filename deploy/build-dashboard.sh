#!/usr/bin/env bash
# For maintainers, not for the Pi: rebuilds deploy/hermes-dashboard.tar.gz from the installed Hermes.
# Run it after changing HERMES_VERSION, in a throwaway container prepared with ./install.sh --test:
# it downloads Node.js and the web dependencies into the Hermes folder and needs about 2 GB of RAM.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=deploy/common.sh
. "$ROOT/deploy/common.sh"

source_dir="$HERMES_HOME/hermes-agent"
step "Собираю веб-интерфейс Hermes $(git -C "$source_dir" describe --tags --always)"
# The installer's own stage: it also builds the terminal interface, which is not packed.
bash "$STATE_DIR/hermes-install.sh" --stage products --non-interactive --skip-browser --skip-computer-use \
    --no-gateway-service --hermes-home "$HERMES_HOME" --commit "$(git -C "$source_dir" rev-parse HEAD)"
cd "$source_dir"
# Fixed order, owner and time: the same input gives the same archive.
tar -C hermes_cli/web_dist --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -cf - . \
    | gzip -9n > "$ROOT/deploy/hermes-dashboard.tar.gz"
ls -lh "$ROOT/deploy/hermes-dashboard.tar.gz"
