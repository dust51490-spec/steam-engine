"""Paths, settings, the MQTT login and the names of this PC (topics, device, entity IDs).

Settings live in ~/.config/steam-engine (XDG_CONFIG_HOME), everything the scripts write while they
run (logs, lock files, the library cache, the history) in ~/.local/state/steam-engine
(XDG_STATE_HOME). The names are the same as on Windows (Get-SteamEngineNames in mqtt_publish.ps1):
a PC without a name has the topics steam/..., a named one steam/pc/<id>/...
"""

from __future__ import annotations

import configparser
import os
import shutil
import socket
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

APP_DIR = "steam-engine"


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP_DIR


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / APP_DIR


def settings_file() -> Path:
    return config_dir() / "settings.ini"


def credentials_file() -> Path:
    return config_dir() / "mqtt_credentials"


def plugins_file() -> Path:
    return config_dir() / "plugins.ini"


def computer_name() -> str:
    """The host name, as the Windows side sends COMPUTERNAME."""
    return socket.gethostname() or "linux-pc"


# --- settings -------------------------------------------------------------------------------------


@dataclass
class Settings:
    mqtt_host: str = "homeassistant.local"
    mqtt_port: int = 1883
    pc_name: str = ""
    # The Steam folder ('' = looked for, see steam.find_steam_root) and how the client is started
    # ('' = "steam", or the Flatpak when only that is installed)
    steam_root: str = ""
    steam_command: str = ""
    # An uninstall also deletes the game's Proton folder (steamapps/compatdata/<appid>: the Wine
    # prefix of a Windows game, with saves that are not in the Steam Cloud)
    delete_proton_prefix: bool = False
    # The command of the 'lock' command ('' = loginctl lock-session)
    lock_command: str = ""
    # Where the last input comes from: auto, wayland, gnome, x11 or none (idle.py)
    idle_backend: str = "auto"
    # What switches the screen on before the Steam client is started: auto, off, or a command
    # (steam.display_wake_command)
    wake_display: str = "auto"
    # Why the file could not be used, fully or in part; '' when it is fine or missing
    problem: str = ""
    # The file is there but could not be read at all: which PC this is, is then unknown
    unreadable: bool = False


def load_settings(path: Path | None = None) -> Settings:
    """The settings with their defaults; a missing file or value takes the default."""
    s = Settings()
    path = path or settings_file()
    if not path.exists():
        return s
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
    except (OSError, configparser.Error, UnicodeDecodeError) as err:
        s.problem = f"{path.name} not readable ({err}), defaults used"
        s.unreadable = True
        return s
    problems = []
    s.mqtt_host = parser.get("mqtt", "host", fallback=s.mqtt_host).strip() or s.mqtt_host
    port = parser.get("mqtt", "port", fallback=str(s.mqtt_port)).strip()
    if port.isdigit() and 0 < int(port) < 65536:
        s.mqtt_port = int(port)
    else:
        problems.append(f"{path.name}: port '{port}' is no port number, {s.mqtt_port} used")
    s.pc_name = parser.get("pc", "name", fallback="").strip()
    s.steam_root = parser.get("steam", "root", fallback="").strip()
    s.steam_command = parser.get("steam", "command", fallback="").strip()
    s.delete_proton_prefix = parser.get("steam", "delete_proton_prefix", fallback="no").strip().lower() in ("yes", "true", "1", "on")
    s.lock_command = parser.get("agent", "lock_command", fallback="").strip()
    s.wake_display = parser.get("agent", "wake_display", fallback="auto").strip() or "auto"
    backend = parser.get("agent", "idle_backend", fallback="auto").strip().lower() or "auto"
    if backend in ("auto", "wayland", "gnome", "x11", "none"):
        s.idle_backend = backend
    else:
        problems.append(f"{path.name}: idle_backend '{backend}' is not known, auto used")
    s.problem = "; ".join(problems)
    return s


def save_settings(values: dict[str, dict[str, str]], path: Path | None = None) -> None:
    """Writes the given sections and keys into the settings file and keeps the rest of it."""
    path = path or settings_file()
    parser = configparser.ConfigParser(interpolation=None)
    if path.exists():
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
    for section, keys in values.items():
        if not parser.has_section(section):
            parser.add_section(section)
        for key, value in keys.items():
            parser.set(section, key, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# Local settings of Steam Engine on this PC (see linux/settings.example.ini)\n")
        parser.write(f)
    os.replace(tmp, path)


# --- MQTT login -----------------------------------------------------------------------------------
# mqtt_credentials: "username=<user>" and the password, readable by this user only (mode 0600).
# The password is encrypted where the system can do that for a user without asking anything:
# "password_encrypted=<text>" from systemd-creds (systemd 256 or newer), with a key of this PC (and
# its TPM chip where there is one) for this user. Like DPAPI on Windows that keeps it from other
# accounts and from copies of the file (a backup, another PC), not from programs running as this
# user. Elsewhere it is "password=<password>" in plain text.

CREDENTIAL_NAME = "steam-engine-mqtt"


def _systemd_creds(action: str, text: str) -> str | None:
    """Encrypts or decrypts a text for this user with systemd-creds; None when that does not work
    here (no systemd-creds, an older systemd, a file from another PC or user)."""
    if not shutil.which("systemd-creds"):
        return None
    try:
        done = subprocess.run(
            ["systemd-creds", action, "--user", f"--name={CREDENTIAL_NAME}", "-", "-"],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def encrypt_secret(text: str) -> str | None:
    """The text encrypted for this user as one line, None when this system cannot (see above).
    Tried back before it is used: what cannot be read again must not replace a working login."""
    blob = _systemd_creds("encrypt", text)
    if not blob:
        return None
    blob = "".join(blob.split())
    return blob if decrypt_secret(blob) == text else None


def decrypt_secret(blob: str) -> str | None:
    return _systemd_creds("decrypt", blob)


@dataclass
class Credentials:
    username: str = ""
    password: str = ""
    # Why the login cannot be used, without any secret
    problem: str = ""
    # The password lies encrypted in the file
    encrypted: bool = False

    @property
    def usable(self) -> bool:
        return bool(self.username.strip() and self.password.strip())


def load_credentials(path: Path | None = None) -> Credentials:
    """The MQTT login from mqtt_credentials (see above). Never log what this returns."""
    path = path or credentials_file()
    hint = "enter it again with: steam-engine setup --mqtt-login (or ./install.sh --mqtt-login)"
    c = Credentials()
    try:
        mode = path.stat().st_mode
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        c.problem = f"file missing, {hint}"
        return c
    except (OSError, UnicodeDecodeError):
        c.problem = f"file not readable, {hint}"
        return c
    blob = ""
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key.strip() == "username":
            c.username = value.strip()
        elif key.strip() == "password":
            # Not stripped on the right beyond the line end: a password may end in a blank
            c.password = value
        elif key.strip() == "password_encrypted":
            blob = value.strip()
    if blob:
        c.encrypted = True
        c.password = decrypt_secret(blob) or ""
        if not c.password:
            c.problem = f"the password cannot be decrypted (the file is from another PC or user, or this PC's key changed), {hint}"
            return c
    if not c.usable:
        c.problem = f"no user name or password in the file, {hint}"
    elif mode & (stat.S_IRWXG | stat.S_IRWXO):
        # Used all the same (the agent must keep running), but said in the log
        c.problem = "other users of this PC can read the file (run: chmod 600 on it)"
    return c


def save_credentials(username: str, password: str, path: Path | None = None, encrypt: bool = True) -> bool:
    """Writes the login; True when the password went in encrypted, False for plain text (this
    system cannot encrypt for a user)."""
    path = path or credentials_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = encrypt_secret(password) if encrypt else None
    secret = f"password_encrypted={blob}" if blob else f"password={password}"
    tmp = path.with_name(path.name + ".tmp")
    # Created with 0600 from the start: the password is never readable by others, not for a moment
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"username={username}\n{secret}\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return bool(blob)


# --- names of this PC -----------------------------------------------------------------------------


def pc_id_of(name: str) -> str:
    """The ID of a PC name: lower case, umlauts as two letters, only a-z and 0-9, at most 16
    characters ('' for no name). Raises ValueError when a name gives no usable ID."""
    if not name or not name.strip():
        return ""
    text = name.strip().lower()
    for char, two in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        text = text.replace(char, two)
    text = "".join(ch for ch in text if ch in "abcdefghijklmnopqrstuvwxyz0123456789")[:16]
    if not text:
        raise ValueError(f"The PC name '{name}' has no letters or digits to make an ID from.")
    return text


@dataclass
class Names:
    """All names of a PC: its topics, its device and the prefix of its unique and entity IDs."""

    pc_name: str = ""
    pc_id: str = field(init=False)
    device_id: str = field(init=False)
    device_name: str = field(init=False)
    entity_prefix: str = field(init=False)
    base: str = field(init=False)

    def __post_init__(self) -> None:
        self.pc_id = pc_id_of(self.pc_name)
        self.pc_name = self.pc_name.strip() if self.pc_id else ""
        self.base = f"steam/pc/{self.pc_id}" if self.pc_id else "steam"
        self.device_id = f"steam_pc_{self.pc_id}" if self.pc_id else "steam_pc"
        self.device_name = self.pc_name if self.pc_id else "Steam PC"
        self.entity_prefix = f"steam_pc_{self.pc_id}_" if self.pc_id else "steam_pc_"

    def topic(self, rest: str) -> str:
        return f"{self.base}/{rest}"

    @property
    def agent_state(self) -> str:
        return self.topic("agent/state")

    @property
    def agent_status(self) -> str:
        return self.topic("agent/status")

    @property
    def agent_command(self) -> str:
        return self.topic("agent/command")

    @property
    def agent_telemetry(self) -> str:
        return self.topic("agent/telemetry")

    @property
    def agent_info(self) -> str:
        return self.topic("agent/info")

    @property
    def job(self) -> str:
        return self.topic("job")

    @property
    def library(self) -> str:
        return self.topic("library")

    @property
    def depots(self) -> str:
        return self.topic("depots")

    @property
    def history(self) -> str:
        return self.topic("history")

    @property
    def uninstall(self) -> str:
        return self.topic("uninstall")

    @property
    def move(self) -> str:
        return self.topic("move")

    @property
    def agent_config(self) -> str:
        return self.topic("agent/config")

    @property
    def launch_pending(self) -> str:
        return self.topic("launch_pending")

    def unique_id(self, key: str) -> str:
        return self.entity_prefix + key

    def retained_topics(self) -> list[str]:
        """The retained state topics (cleared by the uninstall of the PC side). agent_config and
        launch_pending are written by Home Assistant, the rest by the PC."""
        return [
            self.agent_state,
            self.agent_status,
            self.agent_info,
            self.agent_config,
            self.job,
            self.library,
            self.depots,
            self.history,
            self.move,
            self.launch_pending,
        ]

    def agent_info_payload(self) -> dict[str, str]:
        return {"computer": computer_name(), "pc_id": self.pc_id, "pc_name": self.pc_name}


def names_of(settings: Settings) -> Names:
    """The names of this PC. Raises ValueError when they cannot be known (the settings file is there
    but unreadable, or the name gives no ID): running as the unnamed PC could then take over the
    jobs of another computer."""
    if settings.unreadable:
        raise ValueError(f"settings.ini not readable, so it is unknown which PC this is ({settings.problem})")
    return Names(settings.pc_name)
