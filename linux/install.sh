#!/usr/bin/env bash
# Installs the PC side of Steam Engine on Linux: copies the agent to ~/.local/share/steam-engine,
# makes sure the MQTT client library (paho-mqtt) is there, and runs the setup, which asks for the
# MQTT broker and its login and creates the systemd user service. Run it again to update; options go
# to the setup, e.g.  ./install.sh --mqtt-login   or   ./install.sh --mqtt-host 192.168.1.10
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="${XDG_DATA_HOME:-$HOME/.local/share}/steam-engine"

if [ "$(id -u)" -eq 0 ]; then
    echo "Run this as the user who plays on this PC, not as root: the agent belongs to that user's desktop." >&2
    exit 1
fi

# The system's Python where there is one: a service must not depend on a version manager's shim
python=""
for candidate in /usr/bin/python3 "$(command -v python3 || true)"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ] && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        python="$candidate"
        break
    fi
done
if [ -z "$python" ]; then
    echo "Python 3.10 or newer is needed (python3 not found)." >&2
    exit 1
fi

mkdir -p "$target"
rm -rf "$target/steamengine"
cp -r "$here/steamengine" "$target/steamengine"
find "$target/steamengine" -name '__pycache__' -type d -prune -exec rm -rf {} +
echo "Steam Engine copied to $target"

# paho-mqtt: the distribution's package when it is installed (python-paho-mqtt on Arch,
# python3-paho-mqtt on Debian, Ubuntu and Fedora), else a private copy next to the agent
if ! "$python" -c 'import paho.mqtt.client' 2>/dev/null; then
    if [ ! -x "$target/venv/bin/python" ]; then
        echo "paho-mqtt is not installed: creating $target/venv for it."
        "$python" -m venv "$target/venv"
    fi
    "$target/venv/bin/python" -m pip install --quiet --disable-pip-version-check 'paho-mqtt>=1.6'
    python="$target/venv/bin/python"
fi

# "steam-engine <command>" (status, setup, remove, ...) with the right Python, also from ~/.local/bin
cat > "$target/steam-engine" <<WRAPPER
#!/bin/sh
# From the folder of the agent: Python looks for modules in the folder it is started in first
cd "$target"
PYTHONPATH="$target\${PYTHONPATH:+:\$PYTHONPATH}" exec "$python" -m steamengine "\$@"
WRAPPER
chmod +x "$target/steam-engine"
if [ -d "$HOME/.local/bin" ]; then
    ln -sf "$target/steam-engine" "$HOME/.local/bin/steam-engine"
fi

cd "$target"
exec "$python" -m steamengine setup "$@"
