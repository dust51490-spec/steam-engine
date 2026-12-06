#!/usr/bin/env bash
# Takes the PC side of Steam Engine away again: stops and removes the service, clears the PC's
# entities and states at the MQTT broker (so they disappear in Home Assistant), and deletes the
# installed copy and the stored MQTT login. Your settings and logs stay; the script names them at
# the end. Nothing is removed while a Steam job runs or a move of a game is not finished.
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
status=0
"$python" -m steamengine remove || status=$?
if [ "$status" -eq 2 ]; then
    # A job still runs, or a move waits to be finished: all stays as it is
    exit 2
fi
[ "$status" -eq 0 ] || echo "(the installed copy is removed all the same)"
cd /
if [ "$(readlink "$HOME/.local/bin/steam-engine" 2>/dev/null)" = "$target/steam-engine" ]; then
    rm -f "$HOME/.local/bin/steam-engine"
fi
rm -rf "$target"
echo "Removed $target."
