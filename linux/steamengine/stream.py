"""A streaming host on this PC (Sunshine): how many clients are connected to it.

The same as the Windows agent does (the functions *-SteamStream* in windows/common/mqtt_publish.ps1, see
"Streaming host" in PROTOCOL.md): the agent follows the host's log and reports only a number and
the kind of host (stream_clients and stream_host in steam/agent/state). No line of the log, no
address, no client name and no path ever leaves this module. Besides, the host's own ID goes out
(uniqueid of its state file, stream_host_id): the host hands it to anyone on the network without
sign-in, and a start action on a TV needs it. Nothing else of the state file is read.

The host starts a new log at each of its starts (sunshine.log becomes sunshine.log.1, ...), so the
log holds only lines of the host running now. Its log level must be info or lower (the default),
else the lines that count are not written and no client counts as connected.

What differs from Windows is where the host is looked for: a systemd user service or a running
process instead of a Windows service, and the host's folder in ~/.config (or the Flatpak's). And
only Sunshine is looked for: Apollo, the other host the Windows agent knows, has no Linux version.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from . import steam
from .util import MB, read_new_lines, read_text

SEARCH_SEC = 600
POLL_SEC = 2
TAIL_BYTES = 2 * MB

KINDS = ("sunshine",)
# The Flatpak keeps its files in its own home
FLATPAK_IDS = ("dev.lizardbyte.app.Sunshine",)

_CONNECTED = re.compile(r"^\[[^\]]+\]: \w+: CLIENT CONNECTED\s*$")
_DISCONNECTED = re.compile(r"^\[[^\]]+\]: \w+: CLIENT DISCONNECTED\s*$")
_SESSIONS = re.compile(r"^\[[^\]]+\]: \w+: .*\[active sessions: (\d{1,6})\]\s*$")
_UNIQUE_ID = re.compile(r'"uniqueid"\s*:\s*"([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})"')
_UNIT = re.compile(r"^(?:app-[\w.]*\.)?(sunshine)[\w.@-]*\.service$", re.IGNORECASE)


def count_clients(clients: int, lines: Iterable[str]) -> int:
    """The clients connected after lines (of the host's log, oldest first), starting from clients:

        [<time>]: Info: CLIENT CONNECTED                                         +1
        [<time>]: Info: CLIENT DISCONNECTED                                      -1, never below 0
        [<time>]: Info: New streaming session started [active sessions: <n>]     at most <n> - 1

    A session line counts the new session, and its client connects only after it; so before it at
    most <n> - 1 clients can be connected. That takes back a client whose session ended without a
    DISCONNECTED line (the host stopped during a session); it never raises the count."""
    n = max(0, clients)
    for line in lines:
        # A quick filter first: the log of a stream has thousands of other lines
        if "CONNECTED" not in line and "[active sessions: " not in line:
            continue
        if _CONNECTED.match(line):
            n += 1
        elif _DISCONNECTED.match(line):
            n = max(0, n - 1)
        else:
            m = _SESSIONS.match(line)
            if m:
                n = min(n, max(0, int(m.group(1)) - 1))
    return n


def conf_path(conf: str | None, key: str, config_dir: str, default: str) -> str:
    """A path of sunshine.conf (its text or None): the value of key, relative to config_dir as the
    host takes it, else default in config_dir. A commented key does not count."""
    path = os.path.join(config_dir, default)
    if conf:
        m = re.search(r"^[ \t]*" + re.escape(key) + r"[ \t]*=[ \t]*(.*?)[ \t]*\r?$", conf, re.MULTILINE)
        if m:
            value = m.group(1).strip().strip('"')
            if value:
                path = os.path.normpath(os.path.join(config_dir, os.path.expanduser(value)))
    return path


def read_host_id(path: str) -> str:
    """The host's ID from its state file (root.uniqueid, a UUID as the host wrote it: Moonlight
    compares it with the host's serverinfo exactly), '' when the file is missing, cannot be read
    or holds none. Only that one value is taken from the file (it also lists the paired clients); a
    pattern instead of a JSON parser, so nothing else of it is ever turned into objects."""
    text = read_text(path) if path else None
    m = _UNIQUE_ID.search(text) if text else None
    return m.group(1) if m else ""


@dataclass(frozen=True)
class Host:
    """A host found by find_host: kind (stream_host: 'sunshine'), its log and state file, the name of
    its process and source ('service' or 'process')."""

    kind: str
    log_path: str
    state_path: str
    process: str
    source: str

    @property
    def key(self) -> str:
        return f"{self.kind}|{self.log_path}|{self.process}"


def config_dirs(kind: str, home: str | None = None, env: Mapping[str, str] | None = None) -> list[str]:
    """Where a host of this kind may keep sunshine.conf and its log, the likeliest first."""
    env = os.environ if env is None else env
    home = home or os.path.expanduser("~")
    base = env.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    out = [os.path.join(base, kind)]
    out += [os.path.join(home, ".var", "app", app, "config", "sunshine") for app in FLATPAK_IDS]
    return out


def _newest_log(folder: str) -> float:
    try:
        return os.path.getmtime(os.path.join(folder, "sunshine.log"))
    except OSError:
        return -1.0


def make_host(kind: str, source: str, process: str = "", argv: tuple[str, ...] = (), home: str | None = None, env: Mapping[str, str] | None = None) -> Host:
    """The host's files. Its folder: that of the configuration file it was started with (its first
    argument), else of the folders it may use the one whose log was written last, else the first."""
    conf_file = next((a for a in argv[1:] if a.endswith(".conf") and os.path.isfile(a)), "")
    if conf_file:
        folder = os.path.dirname(os.path.abspath(conf_file))
    else:
        dirs = config_dirs(kind, home, env)
        written = [(when, d) for when, d in ((_newest_log(d), d) for d in dirs) if when >= 0]
        folder = max(written, key=lambda w: w[0])[1] if written else next((d for d in dirs if os.path.isdir(d)), dirs[0])
        conf_file = os.path.join(folder, "sunshine.conf")
    conf = read_text(conf_file)
    return Host(
        kind,
        conf_path(conf, "log_path", folder, "sunshine.log"),
        conf_path(conf, "file_state", folder, "sunshine_state.json"),
        process or kind,
        source,
    )


def service_kinds(run: Callable[..., "subprocess.CompletedProcess[str]"] = subprocess.run) -> list[str]:
    """The kinds of host with a systemd user service on this PC (also one that is not started).
    Raises when the services cannot be listed."""
    result = run(
        ["systemctl", "--user", "list-unit-files", "--type=service", "--no-legend", "--no-pager", "--plain"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        raise OSError(f"systemctl ended with {result.returncode}")
    found = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[1] == "masked":
            continue
        m = _UNIT.match(fields[0])
        if m:
            found.add(m.group(1).lower())
    return [k for k in KINDS if k in found]


def host_processes(proc: str = "/proc") -> list[steam.Proc]:
    return [p for p in steam.processes(proc) if p.name in KINDS]


def find_host(
    process_only: bool = False,
    proc: str = "/proc",
    home: str | None = None,
    env: Mapping[str, str] | None = None,
    services: Callable[[], list[str]] = service_kinds,
) -> Host | None:
    """Looks for a streaming host without any setting: a systemd user service of Sunshine, else
    a running sunshine (started by hand, by the desktop's autostart or by another
    service manager). process_only skips the services (a call of systemctl). None when there is
    none. Raises when the services cannot be listed."""
    running = host_processes(proc)
    if not process_only:
        kinds = services()
        for kind in kinds:
            p = next((p for p in running if p.name == kind), None)
            return make_host(kind, "service", kind, p.argv if p else (), home, env)
    for p in running:
        return make_host(p.name, "process", p.name, p.argv, home, env)
    return None


def _head(path: str, count: int = 512) -> str | None:
    """The first line of a file (at most count bytes): '' while it has no complete first line, None
    when the file cannot be read. Tells one log from the next one under the same name."""
    try:
        with open(path, "rb") as f:
            data = f.read(count)
    except OSError:
        return None
    end = data.find(b"\n")
    return "" if end < 0 else data[:end].decode("utf-8", errors="replace").rstrip("\r")


def _line_start(path: str, offset: int) -> int:
    """Where the first whole line at or after offset starts (a line break right before offset makes
    it offset itself): 0 for 0, -1 when the file cannot be read or has no line break in the 64 KB
    from there."""
    if offset <= 0:
        return 0
    try:
        with open(path, "rb") as f:
            f.seek(offset - 1)
            data = f.read(65536)
    except OSError:
        return -1
    end = data.find(b"\n")
    return -1 if end < 0 else offset + end


class Watch:
    """What the agent keeps of a host to follow its log."""

    def __init__(self, host: Host, proc: str = "/proc") -> None:
        self.host = host
        self.host_id = read_host_id(host.state_path)
        self.clients = 0
        self._proc = proc
        self._length = -1
        self._head: str | None = None
        self._offset = 0

    def update(self, check_process: bool = False, tail_bytes: int = TAIL_BYTES) -> bool:
        """Reads the lines added to the log since the last call, only when its length changed (one
        stat of the file otherwise, cheap enough for every 2 s). A new log (its first line differs,
        or it is shorter than what was read: the host started again) is counted anew from its start,
        at most its last tail_bytes; so is the first read. No log: 0. check_process: 0 while the
        host's process does not run. True when the number of clients changed."""
        before = self.clients
        path = self.host.log_path
        try:
            length = os.path.getsize(path)
        except OSError:
            length = -1
        if length < 0:
            self._length, self._head, self._offset, self.clients = -1, None, 0, 0
        elif length != self._length:
            head = _head(path)
            # Not readable just now: try again next time
            if head is not None:
                offset = self._offset
                if self._head is None or head != self._head or length < self._offset:
                    self.clients = 0
                    self._head = None
                    offset = _line_start(path, max(0, length - tail_bytes))
                if offset >= 0:
                    lines, offset = read_new_lines(path, offset)
                    self._head = head
                    self._offset = offset
                    self._length = length
                    self.clients = count_clients(self.clients, lines)
        if check_process and self.clients > 0 and not any(p.name == self.host.process for p in steam.processes(self._proc)):
            self.clients = 0
        return self.clients != before


class Streaming:
    """The agent's side: looks for the host from time to time and follows its log.

    The services are looked for at the start and then every SEARCH_SEC, a running host without a
    service every round while none is known. A host found as a running process stays known until
    the agent restarts, also after it ended. changed tells the agent to send the state at once,
    discovery_due to announce or clear the entity "Streaming"."""

    def __init__(self, log: Callable[[str], None], find: Callable[..., Host | None] = find_host, proc: str = "/proc") -> None:
        self._log = log
        self._find = find
        self._proc = proc
        self.watch: Watch | None = None
        # True once a search has worked: before that the entity is neither announced nor cleared
        self.searched = False
        self.discovery_due = False
        self._next_search = 0.0
        self._next_poll = 0.0

    def search(self) -> bool:
        """One round of the search. True when the state has to be sent at once (the host's ID
        changed). Raises what the search raises, after noting when to try again."""
        now = time.monotonic()
        full = now >= self._next_search
        if not full and self.watch:
            return False
        if full:
            self._next_search = now + SEARCH_SEC
        found = self._find(process_only=not full)
        if not full and not found:
            return False
        if not self.searched:
            self.searched = True
            self.discovery_due = True
        old = self.watch
        if not found and old and old.host.source == "process":
            return False
        if old and found and old.host.key == found.key:
            if full:
                host_id = read_host_id(found.state_path)
                if host_id != old.host_id:
                    old.host_id = host_id
                    return True
            return False
        if not old and not found:
            return False
        if found:
            self.watch = Watch(found, self._proc)
            self.watch.update(check_process=True)
            self._log(f"Streaming host found: {found.kind} ({found.source}), {self.watch.clients} client(s) connected.")
        else:
            self.watch = None
            self._log(f"Streaming host {old.host.kind if old else ''} no longer found.")
        self.discovery_due = True
        return True

    def poll(self) -> bool:
        """Between the agent's rounds: the log's length every POLL_SEC. True when the number of
        clients changed."""
        if not self.watch or time.monotonic() < self._next_poll:
            return False
        self._next_poll = time.monotonic() + POLL_SEC
        return self.watch.update()

    def refresh(self) -> None:
        """Once a round: the log, and whether the host's process still runs."""
        if self.watch:
            self.watch.update(check_process=True)

    def state(self) -> dict[str, object]:
        """The fields of steam/agent/state: none without a host."""
        if not self.watch:
            return {}
        out: dict[str, object] = {"stream_clients": self.watch.clients, "stream_host": self.watch.host.kind}
        if self.watch.host_id:
            out["stream_host_id"] = self.watch.host_id
        return out
