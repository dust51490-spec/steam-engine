"""The Steam agent: reports the state of the Steam client and the PC to Home Assistant over MQTT and
takes commands from it (see PROTOCOL.md): install:[<job>:]<appids>, uninstall:<appid>,
move:<appid>@<letter>, launch:<appid>, library, shutdown, restart, lock, close_games, ping and
run:<plugin>[:<arg>]. Runs in the background as a systemd user service and also starts the library
report regularly. Only a deliberate stop ends it: errors while collecting data are logged, a lost
MQTT connection is connected again.

The Linux counterpart of windows/agent/steam-agent.ps1; the messages are the same.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from typing import Any

from . import context, discovery, idle, move, mqtt, plugins, steam, stream, telemetry, vdf
from .config import plugins_file
from .drives import GB, NEW_LIBRARY_MIN_FREE, hardware_of, space_of
from .install import SPACE_RESERVE
from .util import FileLock, Log, read_text, utc_iso

INTERVAL_SEC = 20
# Library report: a minute after the agent's start, then every 30 minutes; one still running after
# 5 minutes hangs and is stopped (checked every round)
REPORT_FIRST_SEC = 60
REPORT_EVERY_SEC = 1800
REPORT_MAX_SEC = 300
# The broker disconnects after 1.5 x this much silence
KEEPALIVE_SEC = 60
# Send the state regularly even without a change (HA: unavailable after 900 s)
REFRESH_SEC = 300
# A game counts as downloading while its manifest shows that Steam works on it right now, or while
# Steam wrote to downloading/<appid> within this time. For a game whose update is only paused or
# queued (StateFlags), a longer time: the check and commit after a download write little there.
DOWNLOAD_ACTIVE_SEC = 180
QUEUED_ACTIVE_SEC = 900
# The kind of disk behind the drives is looked up at most this often
HARDWARE_EVERY_SEC = 300
# close_games: the games are asked to end (SIGTERM, which a game takes like a click on its close
# button: SDL and most engines turn it into their "quit" event); those still running after this
# are stopped by force (SIGKILL).
# Not done: asking the game's window to close through the desktop. Tried on KDE Plasma with the
# screen off (how a PC is when Home Assistant closes its games): the game did not answer, KWin put
# up its "not responding" dialog and left it on the screen, and the signal had to close the game
# after all.
CLOSE_GAMES_WAIT_SEC = 10
# Never touched by close_games, whatever they are a child of
NEVER_CLOSE = frozenset({"steam", "steamwebhelper", "steam.sh", "steamerrorreporter", "gameoverlayui", "reaper"})
# The PC goes down this long after the command, like "shutdown /t 10" on Windows
POWER_DELAY_SEC = 10
# A source of the last input that was not there at the start (the agent started before the desktop)
# is looked for again this often
IDLE_RETRY_SEC = 60
# Exit code for "the settings are not usable": systemd does not start the agent again for it
EXIT_CONFIG = 78

_RUN = re.compile(r"run:([a-z0-9_]+)(?::([a-z0-9_.,=;-]+))?")
# No nested quantifiers: it stays linear for any text from MQTT
_INSTALL = re.compile(r"install:(?:([a-z0-9]{1,16}):)?([0-9]+(?:@[a-z])?(?:,[0-9]+(?:@[a-z])?)*),?")
_UNINSTALL = re.compile(r"uninstall:(\d+)")
_MOVE = re.compile(r"move:(\d{1,10})@([a-z])")
_LAUNCH = re.compile(r"launch:(\d+)")


def short(text: str) -> str:
    return text[:40]


def manifests_gone(known: dict[str, list[str]] | None, now: dict[str, list[str]], listed: list[str] | None) -> tuple[list[str], dict[str, list[str]]]:
    """Manifests that disappeared since the last round, compared per library: (gone app IDs, the
    lists to remember). A library that cannot be read right now (USB disk unplugged) keeps its last
    list and allows no conclusion. A library no longer listed at all (libraryfolders.vdf) is gone:
    its known IDs count as gone and it is forgotten."""
    by_lib = dict(now)
    if known is None:
        return [], by_lib
    for lib, ids in known.items():
        if lib in by_lib or (listed is not None and lib not in listed):
            continue
        by_lib[lib] = ids
    gone = [i for lib, ids in known.items() for i in ids if i not in by_lib.get(lib, [])]
    return gone, by_lib


class Agent:
    def __init__(self, ctx: context.Context, log: Log) -> None:
        self.ctx = ctx
        self.log = log
        self.names = ctx.names
        self._stop = threading.Event()
        self._commands: "queue.Queue[str]" = queue.Queue()
        self._resend = threading.Event()
        self._plugins = plugins.Plugins()
        self._busy = plugins.BusyState()
        self._network = telemetry.NetworkRate()
        self._stream = stream.Streaming(log)
        self._idle: idle.IdleSource = idle.IdleSource()
        self._last_input: float | None = None
        self._idle_retry_at = 0.0
        self._own_call_input: float | None = None
        # Manifest data per file, read again only when the file changed (Steam rewrites a manifest
        # on every change of its state)
        self._manifest_cache: dict[str, tuple[tuple[int, int], str, int]] = {}
        self._last_libs: list[steam.Library] = []
        self._hardware: dict[str, tuple[str | None, str | None]] = {}
        self._hardware_at = 0.0
        self._report: subprocess.Popen[bytes] | None = None
        self._report_started = 0.0
        self._next_report = time.monotonic() + REPORT_FIRST_SEC
        self._close_games: tuple[list[tuple[int, str, str]], float] | None = None
        # When set, the wait for commands ends early at this time, so the next round sends the
        # state at once
        self._state_due: float | None = None
        self._conn: mqtt.Connection | None = None

    # --- MQTT -------------------------------------------------------------------------------------

    def _on_connected(self) -> None:
        conn = self._conn
        if conn is None:
            return
        conn.send(self.names.agent_status, "online", retain=True)
        conn.send(self.names.agent_info, json.dumps(self.names.agent_info_payload()), retain=True)
        self._send_discovery(conn)
        self.log(f"MQTT connected to {conn.host}:{conn.port}.")
        # Home Assistant gets the state again after every connect
        self._resend.set()

    def _on_message(self, text: str, retained: bool) -> None:
        if retained:
            self.log("Retained command ignored (only fresh commands count).")
            return
        self._commands.put(text.strip().lower())

    def _send_discovery(self, conn: mqtt.Connection) -> None:
        """Announces the entities, and clears those of plugins no longer in plugins.ini (an empty
        retained config removes the entity in HA). Nothing is cleared while the file is unreadable."""
        for topic, config in discovery.entities(self.names):
            conn.send(topic, json.dumps(config), retain=True)
        sent = []
        for topic, config in discovery.plugin_entities(self.names, list(self._plugins.commands), list(self._plugins.busy)):
            conn.send(topic, json.dumps(config), retain=True)
            sent.append(topic)
        # The entity "Streaming" only while a streaming host is known; cleared once a search found
        # none, not while no search has worked yet
        self._stream.discovery_due = False
        stream_topic = discovery.stream_topic(self.names)
        if self._stream.watch:
            topic, config = discovery.stream_entity(self.names)
            conn.send(topic, json.dumps(config), retain=True)
            sent.append(topic)
        announced_file = self.ctx.file("announced_plugins.txt")
        announced = [line for line in (read_text(announced_file) or "").splitlines() if line.startswith("homeassistant/")]
        keep: list[str] = []
        for topic in announced:
            if topic in sent or topic in keep:
                continue
            if topic == stream_topic:
                if not self._stream.searched:
                    keep.append(topic)
                    continue
                conn.send(topic, "", retain=True)
                self.log(f"Streaming entity removed from Home Assistant (no streaming host found): {topic}")
            elif not self._plugins.readable or topic in self._plugins.declared:
                keep.append(topic)
            else:
                conn.send(topic, "", retain=True)
                self.log(f"Plugin entity removed from Home Assistant: {topic}")
        now = sent + keep
        if sorted(now) != sorted(set(announced)):
            try:
                announced_file.write_text("".join(t + "\n" for t in now), encoding="utf-8")
            except OSError as err:
                self.log(f"Warning: {announced_file} not written: {err}")

    # --- state ------------------------------------------------------------------------------------

    def _manifest(self, path: str) -> tuple[str, int] | None:
        """(app ID, StateFlags) of a manifest, None when it cannot be read."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self._manifest_cache.get(path)
        if hit and hit[0] == stamp:
            return hit[1], hit[2]
        text = read_text(path)
        if not text:
            return None
        flags = vdf.number_of(text, "StateFlags")
        app_id = vdf.value_of(text, "appid") or ""
        if not app_id.isdigit():
            app_id = os.path.basename(path)[len("appmanifest_") : -len(".acf")]
        # A manifest Steam is just writing can be cut off: only a complete one is kept
        if flags is not None:
            self._manifest_cache[path] = (stamp, app_id, flags)
        return app_id, flags or 0

    def _scan(self) -> dict[str, Any]:
        """The drives with their free space, the games Steam works on, and the manifests per
        library that could be read (for noticing uninstalls). A library that is not there (USB disk
        unplugged) is left out."""
        ctx = self.ctx
        ctx.drives.refresh()
        self.log.problem("drives", f"no drive gets an ID: {ctx.drives.unreadable}" if ctx.drives.unreadable else "", "The list of drive IDs can be read again.")
        try:
            libs = steam.read_libraries(ctx.steam_root, ctx.drives)
            self._last_libs = libs
            self.log.problem("libraries", "", "libraryfolders.vdf readable again.")
        except OSError as err:
            # Steam is writing it: the last list is used
            self.log.problem("libraries", f"{err} - using the last known libraries.")
            libs = self._last_libs
        default = steam.default_library(ctx.steam_root, libs)
        self.log.problem(
            "default_library",
            f"{default.problem} - the main Steam folder counts as default library." if default.problem else "",
            "Steam default library readable again.",
        )
        now = time.time()
        downloading: list[str] = []
        ids_by_lib: dict[str, list[str]] = {}
        seen: set[str] = set()
        space: dict[str, tuple[int, int]] = {}
        for lib in libs:
            if not lib.ready:
                continue
            try:
                if lib.letter and lib.letter not in space:
                    measured = space_of(lib.path)
                    if measured:
                        # Free space in whole GB, so a download does not report every round
                        space[lib.letter] = (measured[0] // GB, round(measured[1] / GB))
                ids: list[str] = []
                queued: set[str] = set()
                for name in sorted(os.listdir(lib.steamapps)):
                    if not (name.startswith("appmanifest_") and name.endswith(".acf")):
                        continue
                    path = os.path.join(lib.steamapps, name)
                    seen.add(path)
                    info = self._manifest(path)
                    if not info:
                        continue
                    app_id, flags = info
                    ids.append(app_id)
                    if flags & steam.ACTIVE:
                        if app_id not in downloading:
                            downloading.append(app_id)
                    elif flags & steam.QUEUED:
                        queued.add(app_id)
                ids_by_lib[lib.path] = sorted(set(ids))
                # Is Steam writing to downloading/<appid> right now? (the manifest progress is not
                # reliable; a manifest written for a first install shows only 'queued' until the
                # download ends)
                dl = os.path.join(lib.steamapps, "downloading")
                for name in os.listdir(dl) if os.path.isdir(dl) else []:
                    if not name.isdigit() or name in downloading or not os.path.isdir(os.path.join(dl, name)):
                        continue
                    window = QUEUED_ACTIVE_SEC if name in queued else DOWNLOAD_ACTIVE_SEC
                    if self._written_lately(os.path.join(dl, name), now, window):
                        downloading.append(name)
            except OSError:
                # The drive went away while it was read: no list for this library this round
                ids_by_lib.pop(lib.path, None)
        for path in [p for p in self._manifest_cache if p not in seen]:
            del self._manifest_cache[path]
        # The kind of disk (bus, SSD/HDD): looked up now and then, and when a drive comes or goes
        letters = sorted(space)
        if time.monotonic() - self._hardware_at >= HARDWARE_EVERY_SEC or not set(letters) <= set(self._hardware):
            self._hardware = {}
            for lib in libs:
                if lib.ready and lib.letter and lib.letter not in self._hardware:
                    try:
                        self._hardware[lib.letter] = hardware_of(lib.mount.source) if lib.mount else (None, None)
                    except OSError:
                        self._hardware[lib.letter] = (None, None)
            self._hardware_at = time.monotonic()
        default_path = default.library.path if default.library else ""
        drives: list[dict[str, Any]] = []
        for letter in letters:
            target = steam.drive_library(libs, letter, default_path)
            if target is None:
                continue
            bus, media = self._hardware.get(letter, (None, None))
            drives.append(
                {
                    "drive": letter,
                    "free_gb": space[letter][0],
                    "total_gb": space[letter][1],
                    "library": target.path,
                    "default": bool(default_path and target.path == default_path),
                    "bus": bus,
                    "media": media,
                    # Not on Windows: where the drive behind this letter is mounted
                    "mount": target.mount.mountpoint if target.mount else None,
                }
            )
        # The default first, the rest in its order
        drives.sort(key=lambda d: not d["default"])
        # Then the drives without a library, by letter: a first install or a move there adds one
        taken = {k for k in (ctx.drives.key_of_letter(lib.letter) for lib in libs if lib.letter) if k}
        empty: list[dict[str, Any]] = []
        for key, mount in ctx.drives.new_library_mounts(taken).items():
            measured = space_of(mount.mountpoint)
            if not measured or measured[0] < NEW_LIBRARY_MIN_FREE:
                continue
            letter = ctx.drives.letter_of_key(key)
            if not letter:
                continue
            if letter not in self._hardware:
                try:
                    self._hardware[letter] = hardware_of(mount.source)
                except OSError:
                    self._hardware[letter] = (None, None)
            bus, media = self._hardware[letter]
            empty.append({"drive": letter, "free_gb": measured[0] // GB, "total_gb": round(measured[1] / GB), "library": None, "default": False, "bus": bus, "media": media, "mount": mount.mountpoint})
        drives += sorted(empty, key=lambda d: d["drive"])
        return {
            "drives": drives,
            "downloading": downloading,
            "ids_by_lib": ids_by_lib,
            # Every library in libraryfolders.vdf (also one whose drive is not there); None when unknown
            "listed": [lib.path for lib in libs] if libs else None,
        }

    @staticmethod
    def _written_lately(folder: str, now: float, window: float) -> bool:
        for root, _dirs, files in os.walk(folder):
            for name in files:
                try:
                    if now - os.path.getmtime(os.path.join(root, name)) < window:
                        return True
                except OSError:
                    continue
        return False

    def _moving(self) -> bool:
        return context.read_marker(self.ctx.file("move.lock")).running

    def _state(self, scan: dict[str, Any]) -> dict[str, Any]:
        """The message for steam/agent/state."""
        game = steam.running_app_id()
        drives = scan["drives"]
        return {
            "steam_running": "ON" if self.ctx.client.running() else "OFF",
            "steam_downloading": "ON" if scan["downloading"] else "OFF",
            "downloading_appids": scan["downloading"],
            # A move job runs (it names itself in move.lock)
            "steam_moving": "ON" if self._moving() else "OFF",
            "game_running": "ON" if game else "OFF",
            "game_appid": game,
            # Most free space of all drives with a library
            "free_gb": max((d["free_gb"] for d in drives if d["library"]), default=None),
            "drives": drives,
            # The rule of the space check of the jobs, for the estimates in HA
            "space_reserve": SPACE_RESERVE,
            "busy": self._busy.collect(self._plugins),
            # Only with a streaming host: stream_clients, stream_host, stream_host_id
            **self._stream.state(),
        }

    def _telemetry(self) -> dict[str, Any]:
        if self._idle.name == "none" and self.ctx.settings.idle_backend != "none" and time.monotonic() >= self._idle_retry_at:
            # Not there at the start (the agent may start before the desktop): looked for again,
            # without a line in the log for every try
            self._idle_retry_at = time.monotonic() + IDLE_RETRY_SEC
            found = idle.make_source(self.ctx.settings.idle_backend, lambda _text: None)
            if found.name != "none":
                self._idle = found
                self.log(f"Last input: from {found.name} now.")
        last = self._idle.last_input()
        # Smooth out rounding noise: less than 3 s apart = the same input, otherwise a new state in HA
        if last is not None and self._last_input is not None and abs(last - self._last_input) < 3:
            last = self._last_input
        elif last is not None and self._last_input is not None and last > self._last_input and self.ctx.client.calls_file is not None:
            # Steam's own doing after a job's client start or steam:// call, not a person
            # (steam.own_call_times): keep reporting the input before it. A later real input is
            # newer and is reported again.
            if steam.caused_by_own_call(last, steam.own_call_times(self.ctx.client.calls_file)):
                if self._own_call_input is None or abs(last - self._own_call_input) >= 3:
                    self.log(f"Input at {utc_iso(last)} came with an own Steam call, not reported.")
                self._own_call_input = last
                last = self._last_input
        self._last_input = last
        rate = self._network.measure()
        self.log.problem("network", f"network rate not measured: {self._network.problem}" if self._network.problem else "", "Network rate measured again.")
        return {
            "last_input": utc_iso(last) if last is not None else None,
            "network_bytes_s": rate,
            "network_adapter": self._network.adapter,
        }

    # --- library report ---------------------------------------------------------------------------

    def _stop_hung_report(self) -> None:
        if self._report and self._report.poll() is None and time.monotonic() - self._report_started >= REPORT_MAX_SEC:
            self.log(f"Library report still running after {REPORT_MAX_SEC} s, stopped.")
            try:
                self._report.kill()
                self._report.wait(5)
            except (OSError, subprocess.SubprocessError):
                pass

    def _start_report(self) -> str:
        """Starts the report unless it runs already: 'started', 'running' or 'failed'."""
        self._stop_hung_report()
        if self._report and self._report.poll() is None:
            return "running"
        self._report_started = time.monotonic()
        self._next_report = self._report_started + REPORT_EVERY_SEC
        try:
            self._report = context.start_job("report")
            return "started"
        except OSError as err:
            self._report = None
            self.log(f"Warning: library report not started: {err}")
            return "failed"

    # --- closing the running games ----------------------------------------------------------------
    # A game process is any process below the launcher ("reaper") Steam started an app with: the
    # game, and for a Windows game the Wine and container processes around it. The Steam client
    # and its helpers are never touched. The games are first asked to end (SIGTERM), the ones still
    # running after CLOSE_GAMES_WAIT_SEC are stopped by force. Nothing here waits: the wait for
    # commands takes a step about once a second, so the agent keeps taking commands.

    @staticmethod
    def _identity(pid: int) -> str:
        """What tells a process from a later one with the same PID: its start time."""
        stat = read_text(f"/proc/{pid}/stat") or ""
        fields = stat.rpartition(")")[2].split()
        return fields[19] if len(fields) > 19 else ""

    def _game_processes(self) -> list[tuple[int, str, str]]:
        found: list[tuple[int, str, str]] = []
        by_pid = {p.pid: p for p in steam.processes()}
        for _app, reaper in steam.running_apps().items():
            for pid in steam.children_of(reaper):
                p = by_pid.get(pid)
                name = p.name if p else ""
                if name in NEVER_CLOSE or any(pid == f[0] for f in found):
                    continue
                identity = self._identity(pid)
                if identity:
                    found.append((pid, name or "?", identity))
        return found

    def _start_close_games(self) -> None:
        if self._close_games:
            self.log("Command close_games: the games are being closed already.")
            return
        games = self._game_processes()
        if not games:
            self.log("Command close_games: no game running.")
            return
        self.log("Command close_games: asking to close: " + ", ".join(f"{name} (PID {pid})" for pid, name, _ in games) + ".")
        for pid, _name, _ in games:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        self._close_games = (games, time.monotonic() + CLOSE_GAMES_WAIT_SEC)

    def _step_close_games(self) -> None:
        if not self._close_games:
            return
        games, deadline = self._close_games
        left = [g for g in games if self._identity(g[0]) == g[2]]
        if left and time.monotonic() < deadline:
            return
        self._close_games = None
        if not left:
            self.log("close_games: all games closed.")
        for pid, name, identity in left:
            try:
                os.kill(pid, signal.SIGKILL)
                self.log(f"close_games: {name} (PID {pid}) did not close within {CLOSE_GAMES_WAIT_SEC} s, stopped by force.")
            except OSError as err:
                if self._identity(pid) == identity:
                    self.log(f"Warning: close_games: {name} (PID {pid}) not stopped, skipped: {err}")
        # Steam notices shortly after the game ended: send the state then, not a round later
        self._state_due = time.monotonic() + 3

    # --- commands ---------------------------------------------------------------------------------

    def _run_detached(self, argv: list[str], what: str) -> None:
        try:
            steam.launch_detached(argv)
        except OSError as err:
            self.log(f"Warning: {what} failed: {err}")

    def _power(self, action: str, note: str) -> None:
        """Shuts the PC down or restarts it after a short while, with a note on the screen."""
        if shutil.which("notify-send"):
            self._run_detached(["notify-send", "--urgency=critical", "--expire-time=10000", "Steam Engine", note], "the note on the screen")

        def go() -> None:
            try:
                done = subprocess.run(["systemctl", action], capture_output=True, text=True, timeout=60, check=False)
                if done.returncode != 0:
                    self.log(f"Warning: systemctl {action} failed: {(done.stderr or done.stdout).strip()}")
            except (OSError, subprocess.SubprocessError) as err:
                self.log(f"Warning: systemctl {action} failed: {err}")

        timer = threading.Timer(POWER_DELAY_SEC, go)
        timer.daemon = True
        timer.start()

    def _lock(self) -> None:
        if self.ctx.settings.lock_command:
            self._run_detached(shlex.split(self.ctx.settings.lock_command), "the lock command")
            return
        # The graphical session of this user (the agent itself runs outside any session)
        session = ""
        try:
            done = subprocess.run(["loginctl", "show-user", str(os.getuid()), "--property=Display", "--value"], capture_output=True, text=True, timeout=10, check=False)
            session = done.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        argv = ["loginctl", "lock-session"] + ([session] if session else [])
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
            if done.returncode != 0:
                self.log(f"Warning: lock failed: {(done.stderr or done.stdout).strip()} (set lock_command in settings.ini)")
        except (OSError, subprocess.SubprocessError) as err:
            self.log(f"Warning: lock failed: {err}")

    def _handle(self, command: str) -> None:
        m = _RUN.fullmatch(command)
        if m:
            # Only commands from the plugin file (allow list), never any path from MQTT. The
            # optional argument (simple characters only) goes to the program as its last argument.
            name, argument = m.group(1), m.group(2)
            key = next((k for k in self._plugins.commands if k.lower() == name), None)
            if key is None:
                self.log(f"Command run:{name} is not in the plugin file, ignored.")
                return
            argv = self._plugins.commands[key] + ([argument] if argument else [])
            self.log(f"Command run:{name} -> {shlex.join(argv)}")
            self._run_detached(argv, f"run:{name}")
            return
        m = _INSTALL.fullmatch(command)
        if m:
            # The install job runs one job at a time by itself (job lock) and ignores games its
            # running job has. The job ID (optional) goes back to HA in every state of the job.
            job, ids = m.group(1), m.group(2)
            # (the targets are the drives' IDs; the job's own log names each drive)
            games = ",".join(part.split("@")[0] for part in ids.split(","))
            self.log(f"Command install: install job started for {games}{f' (job {job})' if job else ''}.")
            context.start_job("install", "--app-ids", ids, *(["--job-id", job] if job else []))
            return
        m = _UNINSTALL.fullmatch(command)
        if m:
            self.log(f"Command uninstall: uninstall job started for appid={m.group(1)}.")
            context.start_job("uninstall", "--app-id", m.group(1))
            return
        m = _MOVE.fullmatch(command)
        if m:
            self.log(f"Command move: appid={m.group(1)} to {self.ctx.drives.name_of_letter(m.group(2))}.")
            context.start_job("move", "--app-id", m.group(1), "--drive", m.group(2))
            return
        m = _LAUNCH.fullmatch(command)
        if m:
            # Steam starts the game, and itself first if it does not run; HA sends this only while
            # no game runs
            self.log(f"Command launch: steam://rungameid/{m.group(1)}.")
            # Not an "own call": somebody asked for the game, and its start may count as input
            self.ctx.client.open_url(f"steam://rungameid/{m.group(1)}", own=False)
            return
        if command == "library":
            result = self._start_report()
            if result == "started":
                self.log("Command library: report started.")
            elif result == "running":
                self.log("Command library: report is running already.")
        elif command == "shutdown":
            # The shutdown lock (Steam downloading, plugin busy) is checked by HA before it sends this
            self.log("Command shutdown: systemctl poweroff.")
            self._power("poweroff", "Shutting down the PC")
        elif command == "restart":
            self.log("Command restart: systemctl reboot.")
            self._power("reboot", "Restarting the PC")
        elif command == "lock":
            self.log("Command lock.")
            self._lock()
        elif command == "close_games":
            self._start_close_games()
        elif command == "ping":
            # Only to test the command path, does nothing
            self.log("Command ping received.")
        else:
            self.log(f"Unknown command ignored: '{short(command)}'")

    def _wait_commands(self, seconds: float) -> None:
        """Replaces a sleep in the main loop: waits for commands and takes them."""
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < deadline:
            if self._close_games:
                try:
                    self._step_close_games()
                except Exception as err:  # noqa: BLE001
                    self._close_games = None
                    self.log(f"Warning: close_games: {err}")
            # The streaming host's log every 2 s: a connect shows in Home Assistant within seconds
            try:
                if self._stream.poll() and not self._state_due:
                    self._state_due = time.monotonic()
                self.log.problem("stream", "", "Streaming log read again.")
            except Exception as err:  # noqa: BLE001
                self.log.problem("stream", f"streaming log not read ({type(err).__name__}).")
            if self._state_due and time.monotonic() >= self._state_due:
                # A command changed the state: end the wait, the next round collects and sends it
                self._state_due = None
                break
            # Only once the connection is there to send on: without it the wait would end at once,
            # round after round, until the broker is back
            if self._resend.is_set() and self._conn is not None and self._conn.connected.is_set():
                break
            try:
                command = self._commands.get(timeout=1)
            except queue.Empty:
                continue
            # A command that fails (e.g. no program for steam://) is no MQTT problem
            try:
                self._handle(command)
            except Exception as err:  # noqa: BLE001
                self.log(f"Command '{short(command)}' failed: {err}")

    # --- main loop --------------------------------------------------------------------------------

    def stop(self, *_args: Any) -> None:
        self._stop.set()

    def run(self) -> int:
        ctx = self.ctx
        if not ctx.creds.usable:
            self.log(f"Stopped: MQTT login not usable: {ctx.creds.problem}.")
            return EXIT_CONFIG
        if ctx.creds.problem:
            self.log(f"Warning: MQTT login: {ctx.creds.problem}.")
        if ctx.settings.problem:
            self.log(f"Warning: {ctx.settings.problem}.")
        self.log(f"Steam folder: {ctx.steam_root}; client: {shlex.join(ctx.client.command)}; screen on before a client start: {shlex.join(ctx.client.wake_command) if ctx.client.wake_command else 'no command for this desktop'}.")
        # A move cut off after its switch (PC off): finished or taken back now
        if move.journals(ctx.state) and not self._moving():
            self.log("A journal of an interrupted move is there, starting its recovery.")
            context.start_job("move", "--recover")
        self._plugins = plugins.load(plugins_file(), self.names, self.log)
        self.log(f"Plugins: commands [{', '.join(self._plugins.commands)}], busy [{', '.join(self._plugins.busy)}]")
        self._idle = idle.make_source(ctx.settings.idle_backend, self.log)
        self._idle_retry_at = time.monotonic() + IDLE_RETRY_SEC
        self._conn = mqtt.Connection(
            ctx.settings.mqtt_host,
            ctx.settings.mqtt_port,
            ctx.creds,
            ctx.client_id("agent"),
            will_topic=self.names.agent_status,
            command_topic=self.names.agent_command,
            on_connected=self._on_connected,
            on_message=self._on_message,
            on_problem=lambda key, text: self.log.problem("mqtt_" + key, text, "MQTT: fine again." if key != "connect" else ""),
            keepalive=KEEPALIVE_SEC,
        )
        self._conn.start()
        # The first round with a connection where the broker is there: a few seconds at most
        self._conn.connected.wait(5)
        last_json = ""
        last_sent = 0.0
        known_by_lib: dict[str, list[str]] | None = None
        try:
            while not self._stop.is_set():
                try:
                    # 1. Collect the data; errors here are logged and never drop the connection
                    state_json = None
                    try:
                        self._stream.search()
                        self._stream.refresh()
                        self.log.problem("stream_host", "", "Streaming host searched again.")
                    except Exception as err:  # noqa: BLE001
                        self.log.problem("stream_host", f"streaming host not searched: {type(err).__name__}")
                    try:
                        scan = self._scan()
                        # Uninstall (manifest gone): send the library at once, otherwise only with
                        # the next regular report. HA asks for the library itself after a download.
                        gone, by_lib = manifests_gone(known_by_lib, scan["ids_by_lib"], scan["listed"])
                        if gone:
                            result = self._start_report()
                            if result == "running":
                                by_lib = known_by_lib or by_lib  # still running, try again next round
                            elif result == "started":
                                self.log(f"Manifest removed (appid {', '.join(gone)}), library report started.")
                        known_by_lib = by_lib
                        state_json = json.dumps(self._state(scan))
                        self.log.problem("state", "", "State collected again.")
                    except Exception as err:  # noqa: BLE001
                        self.log.problem("state", f"state not collected: {err}")
                    # Regular report (sizes, last played, updates Steam made by itself)
                    try:
                        self._stop_hung_report()
                        if time.monotonic() >= self._next_report:
                            self._start_report()
                    except Exception as err:  # noqa: BLE001
                        self.log.problem("report", f"library report: {err}")
                    telemetry_json = None
                    try:
                        telemetry_json = json.dumps(self._telemetry())
                    except Exception as err:  # noqa: BLE001
                        self.log.problem("telemetry", f"telemetry not collected: {err}")

                    # 2. Send, and wait for commands
                    conn = self._conn
                    if conn.connected.is_set():
                        self.log.problem("mqtt_offline", "")
                        if self._resend.is_set():
                            self._resend.clear()
                            last_json = ""
                        if self._stream.discovery_due:
                            self._send_discovery(conn)
                        if state_json and (state_json != last_json or time.monotonic() - last_sent >= REFRESH_SEC):
                            if conn.send(self.names.agent_state, state_json, retain=True):
                                if state_json != last_json:
                                    self.log(f"State: {state_json}")
                                last_json = state_json
                                last_sent = time.monotonic()
                        # Telemetry every round (not retained, not logged); HA also takes it as the
                        # PC's sign of life
                        if telemetry_json:
                            conn.send(self.names.agent_telemetry, telemetry_json)
                    else:
                        self.log.problem("mqtt_offline", f"no MQTT connection to {conn.host}:{conn.port}, trying again by itself.")
                    self._wait_commands(INTERVAL_SEC)
                except Exception as err:  # noqa: BLE001 - nothing but a deliberate stop may end the agent
                    self.log(f"Warning: unexpected error: {err}")
                    self._stop.wait(INTERVAL_SEC)
        finally:
            self._idle.close()
            # Stopped cleanly: report offline ourselves
            self._conn.stop(self.names.agent_status, "offline")
        return 0


def main() -> int:
    log = Log(context.state_dir() / "agent.log")
    # One instance per user
    single = FileLock(context.state_dir() / "agent.lock")
    if not single.acquire(0):
        return 0
    log(f"Start (PID {os.getpid()}).")
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        log(f"Stopped: {err}")
        return EXIT_CONFIG
    agent = Agent(ctx, log)
    signal.signal(signal.SIGTERM, agent.stop)
    signal.signal(signal.SIGINT, agent.stop)
    try:
        code = agent.run()
    finally:
        single.release()
    log("Stopped.")
    return code
