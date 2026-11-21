#!/usr/bin/env bash
# Takes the PC side of Steam Engine away again: stops and removes the service, clears the PC's
# entities and states at the MQTT broker (so they disappear in Home Assistant), and deletes the
# installed copy. Your settings and logs stay; the script names them at the end.
set -euo pipefail

target="${XDG_DATA_HOME:-$HOME/.local/share}/steam-engine"
if [ ! -d "$target/steamengine" ]; then
    echo "Steam Engine is not installed in $target." >&2
    exit 1
fi
python=/usr/bin/python3
[ -x "$target/venv/bin/python" ] && python="$target/venv/bin/python"
[ -x "$python" ] || python="$(command -v python3)"

cd "$target"
"$python" -m steamengine remove || echo "(the installed copy is removed all the same)"
cd /
if [ "$(readlink "$HOME/.local/bin/steam-engine" 2>/dev/null)" = "$target/steam-engine" ]; then
    rm -f "$HOME/.local/bin/steam-engine"
fi
rm -rf "$target"
echo "Removed $target."
