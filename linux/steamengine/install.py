"""Installs or updates Steam games with the Steam client. Started by the agent for the command
install:[<job>:]<appid>[@<drive>],<appid>[@<drive>],... (see PROTOCOL.md) and reports its progress
on steam/job, every state with the job ID Home Assistant gave the job. The letter is the target
drive of a first install (drives.py); without it Steam's default library.

A first install writes a minimal appmanifest and restarts the client, an update is started with
steam://validate/<appid>. Install folder, name and size come from api.steamcmd.net (a public web
API, not SteamCMD); an update of an installed game also works without it.

One Steam job at a time: the job lock is shared with the uninstall job. install.lock names the
running job; left behind, it tells the report that the job was interrupted. A copy started for
games another job has or just had leaves them (HA sends a command again when it does not see the job
start). Every job ends with done or done_with_errors on steam/job, also after an unexpected error.

The Linux counterpart of windows/jobs/install.ps1. A first install to a drive without a Steam library
makes a new one there (newlib.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime
from typing import Any, Callable

from . import context, drives, mqtt, newlib, steam, vdf
from .util import GB, MB, Log, file_size, read_new_lines, read_tail, read_text, utc_iso, write_atomic

RETAINED_STATES = ("done", "done_with_errors")
# No sign of the game in the Steam log within this time = Steam will not install it (not owned,
# unknown, Steam offline). No progress at all for the idle time = give up.
CLIENT_START_TIMEOUT = 300
CLIENT_IDLE_TIMEOUT = 3600
# An error Steam does not get past within this time ends the job (Steam retries by itself every ~30 s)
CLIENT_RETRY_TIMEOUT = 600
# A round of the wait for Steam (10 s) that took longer than this: the PC slept (standby,
# hibernation), and that time counts for none of the limits above
SLEEP_GAP_SEC = 120
# Less than this written (or read while checking) since the last progress is no progress: idle
# Steam writes a few KB now and then
CLIENT_PROGRESS_BYTES = 32 * MB
# Waiting for the job lock: an uninstall holds it for a few minutes. A running install job is
# waited for without this limit. Looked at again every JOB_LOCK_STEP_SEC seconds.
JOB_LOCK_WAIT_SEC = 600
JOB_LOCK_STEP_SEC = 5
# The library report at the end of a job; one that runs longer hangs and is stopped
REPORT_MAX_SEC = 300
ROUND_SEC = 10
# Reserve for the space check: 10 % of the game size, at least 5 GB (the same as
# windows/common/mqtt_publish.ps1)
RESERVE_SHARE = 0.10
RESERVE_MIN = 5 * GB
# StateFlags of a manifest written for a first install: Steam starts the download right away
NEW_MANIFEST_FLAGS = steam.UPDATE_REQUIRED | steam.UPDATE_STARTED

_CLIENT_VERSION = re.compile(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] Client version:")
_LOGGED_ON = re.compile(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] \[Logged On")
_UPDATE_STARTED = re.compile(r"update started : download (\d+)/(\d+),.* stage (\d+)/(\d+)")
_UPDATE_CHANGED = re.compile(r"App update changed : (.+)$")
_UPDATE_CANCELED = re.compile(r"update canceled : (.+)$")
_SCHEDULER_FINISHED = re.compile(r"scheduler finished : removed from schedule \(result ([^,)]+)")
_STAYING = re.compile(r"staying in schedule \(result ([^,)]+)")
_PREALLOCATED = re.compile(r"preallocated \d+ files \((\d+) MB\)")
# The rule as the agent sends it (space_reserve of steam/agent/state): Home Assistant and the card
# count their estimates with it
SPACE_RESERVE = {"share": RESERVE_SHARE, "min_gb": RESERVE_MIN // GB}


def space_reserve(size_bytes: int) -> int:
    return max(RESERVE_MIN, int(size_bytes * RESERVE_SHARE))


def parse_app_ids(text: str) -> tuple[list[str], dict[str, str]]:
    """The games of the command text '<appid>[@<drive>],...': the app IDs (in order, each once)
    and the targets (app ID -> drive as 'E:', only games with a target). Parts that do not fit are
    left out; a game named twice keeps its first part. A mount point may hold a comma: what follows it
    and is no game belongs to the path."""
    ids: list[str] = []
    targets: dict[str, str] = {}
    game = r"\s*[0-9]+(?:@(?:[A-Za-z]|/.*))?\s*"
    parts: list[str] = []
    for piece in text.split(","):
        # A piece that is no game, right after a target given as a path, is the rest of that path
        if parts and piece.strip() and not re.fullmatch(game, piece) and re.fullmatch(r"\s*[0-9]+@/.*", parts[-1]):
            parts[-1] += "," + piece
        else:
            parts.append(piece)
    for part in parts:
        m = re.fullmatch(r"([0-9]+)(?:@([A-Za-z]|/.*))?", part.strip())
        if not m or m.group(1) in ids:
            continue
        ids.append(m.group(1))
        if m.group(2):
            # A letter is the drive's ID (Home Assistant sends it); a hand start may name the place
            # the drive is mounted at, which InstallJob looks up
            targets[m.group(1)] = m.group(2) if m.group(2).startswith("/") else m.group(2).upper() + ":"
    return ids, targets


def client_phase(flags: str) -> str | None:
    """'Running Update,Downloading,Staging,' etc. from content_log as a phase of the job."""
    if "Committing" in flags:
        return "commit"
    if "Verifying" in flags:
        return "verify"
    if "Downloading" in flags or "Staging" in flags:
        return "download"
    if "Preallocating" in flags or "Reconfiguring" in flags:
        return "prepare"
    return None


def held_for_game(result: str, cancel: str) -> bool:
    """Whether Steam holds the game's update for a game that was started ('scheduler finished' with
    result Suspended): the reason 'Disabled (Suspended)' (no downloads while a game runs, Steam's
    default; also when the client exits), or none. Not 'Priority (Suspended)' or 'Shader Priority
    (Suspended)': another download goes first, and Steam goes on with this one after it."""
    return result == "Suspended" and cancel in ("", "Disabled (Suspended)")


def staged_bytes(folder: str) -> int:
    """What lies in a game's download folder (steamapps/downloading/<appid>) right now, in bytes:
    the sizes of its files, which grow as Steam fetches and unpacks them. (Not the blocks they
    take on the disk: a file system that puts off writing, like Btrfs, shows those late.) 0 when
    the folder is not there."""
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def depot_platform(app: dict[str, Any]) -> str:
    """The depots Steam on Linux takes for a game: its Linux ones when it has any, else the
    Windows ones (run with Proton)."""
    common = app.get("common")
    oslist = str(common.get("oslist") or "") if isinstance(common, dict) else ""
    return "linux" if "linux" in [o.strip().lower() for o in oslist.split(",")] else "windows"


def depot_size(app: dict[str, Any] | None, installed: list[str], with_dlc: bool) -> int | None:
    """Size of the installation: the sum of manifests.public.size. Installed depots (from the
    manifest) always count, so language and DLC fit on updates. Otherwise only the depots of this
    platform without another language, DLC depots only with with_dlc (anonymously the DLC ownership
    is not visible). None = unknown."""
    depots = app.get("depots") if isinstance(app, dict) else None
    if not isinstance(depots, dict):
        return None
    platform = depot_platform(app)  # type: ignore[arg-type]
    total = 0
    found = False
    for depot_id, depot in depots.items():
        if not str(depot_id).isdigit() or not isinstance(depot, dict):
            continue
        if depot_id not in installed:
            if "dlcappid" in depot and not with_dlc:
                continue
            config = depot.get("config")
            if isinstance(config, dict):
                oslist = str(config.get("oslist") or "")
                if oslist and platform not in [o.strip().lower() for o in oslist.split(",")]:
                    continue
                if config.get("language") and config.get("language") != "english":
                    continue
                if str(config.get("lowviolence")) == "1":
                    continue
        manifests = depot.get("manifests")
        public = manifests.get("public") if isinstance(manifests, dict) else None
        size = str(public.get("size")) if isinstance(public, dict) else ""
        if size.isdigit():
            total += int(size)
            found = True
    return total if found else None


def fetch_app_info(app_id: str, log: Callable[[str], None], sleep: Callable[[float], None] = time.sleep) -> dict[str, Any] | None:
    """Install folder, name and depots from api.steamcmd.net (the same source as the update check
    of the integration): {installdir, name, app}, None when it cannot be had. Steam does not fill in
    installdir by itself for a hand-made manifest."""
    for attempt in (1, 2):
        try:
            request = urllib.request.Request(f"https://api.steamcmd.net/v1/info/{app_id}", headers={"User-Agent": "steam-engine"})
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - a fixed https address
                app = json.loads(response.read().decode("utf-8"))["data"][str(app_id)]
            config = app.get("config") if isinstance(app, dict) else None
            if isinstance(config, dict) and config.get("installdir"):
                common = app.get("common")
                name = common.get("name") if isinstance(common, dict) else None
                return {"installdir": str(config["installdir"]), "name": str(name) if name else None, "app": app}
        except (OSError, ValueError, KeyError, TypeError) as err:
            log(f"Warning: api.steamcmd.net for appid={app_id} failed (try {attempt}): {err}")
        if attempt < 2:
            sleep(5)
    return None


class InstallJob:
    def __init__(self, ctx: context.Context, log: Log, app_ids: list[str], targets: dict[str, str], job_id: str = "") -> None:
        self.ctx = ctx
        self.log = log
        self.app_ids = list(app_ids)
        # Targets by the drive's ID; one given as a mount point that no drive is mounted at stays as
        # it is and fails as drive_unavailable
        self.targets = {i: ctx.drives.letter_of_target(t) or t for i, t in targets.items()}
        self.job_id = job_id
        self.sleep: Callable[[float], None] = time.sleep
        self.app_info: Callable[[str], dict[str, Any] | None] = lambda app_id: fetch_app_info(app_id, self.log, self.sleep)
        # Results per app ID for the final message (the HA push names the games)
        self.ok: list[str] = []
        self.failed: list[str] = []
        self.skipped: list[str] = []  # the Steam client was handling the game already
        self.no_space: list[dict[str, Any]] = []  # {appid, needed_gb, free_gb, drive}
        self.game_running: list[str] = []  # not started because a game was running
        self.new: list[str] = []  # installed for the first time (for the push text)
        self.handled: set[str] = set()
        self.position = 0
        self.game_is_new = False
        self.ended = False
        self.end_pending = False
        # Set while this job has shut the client down and not started it again
        self.steam_stopped = False
        # Time of the last client start by this job (to wait for its log-on before steam://validate)
        self.steam_started: float | None = None
        # The library for first installs, found once per job before it stops the Steam client
        self.new_game_library: str | None = None
        # Set by install_game for a first install to a drive without a library: the library to add
        self.new_library_path = ""
        self.new_game_library_problem = ""
        # The length of Steam's content log right before update_by_manifest started the client
        self.restart_log_offset = 0
        self.pending_cleanup = ctx.file("pending_manifest_cleanup.txt")
        # The games of the last job that ended, written before it frees the job lock: a copy of
        # this job that waited sees by its time which games were handled meanwhile
        self.last_job = ctx.file("install_last.txt")
        self.started_at = time.time()

    # --- job state on steam/job -------------------------------------------------------------------

    def state_json(self, state: str, attrs: dict[str, Any] | None) -> str:
        body: dict[str, Any] = {"state": state}
        # Home Assistant knows by it which job a state is of (also an end read again later)
        if self.job_id:
            body["job"] = self.job_id
        body.update(attrs or {})
        return json.dumps(body)

    def send_state(self, state: str, attrs: dict[str, Any] | None = None) -> bool:
        """True when the broker took the state. Final states are retained."""
        if not self.ctx.creds.usable:
            return False
        try:
            self.ctx.publish("job", self.ctx.names.job, self.state_json(state, attrs), retain=state in RETAINED_STATES)
            return True
        except mqtt.MqttError as err:
            self.log(f"Warning: MQTT state update failed: {err}")
            return False

    def send_end(self, state: str, result: dict[str, Any]) -> None:
        """The end of the job (done or done_with_errors), tried for about a minute. If MQTT stays
        down, the state is kept in install_final.json and install.lock stays, so the report sends
        it later."""
        self.ended = True
        if not self.ctx.creds.usable:
            return
        for pause in (0, 5, 15, 30):
            if pause:
                self.sleep(pause)
            if self.send_state(state, result):
                return
        try:
            write_atomic(self.ctx.install_final, self.state_json(state, result))
            self.end_pending = True
            self.log(f"End state '{state}' not sent, kept for the report ({self.ctx.install_final}).")
        except OSError as err:
            self.log(f"Warning: end state '{state}' neither sent nor kept: {err}")

    def send_pending_end(self) -> None:
        """Sends the end state the last job could not send (install_final.json), then forgets it."""
        text = read_text(self.ctx.install_final)
        if text and self.ctx.creds.usable:
            try:
                self.ctx.publish("job", self.ctx.names.job, text.strip(), retain=True)
                self.log("End state of the last job sent late.")
            except mqtt.MqttError as err:
                self.log(f"Warning: end state of the last job not sent: {err}")
        try:
            self.ctx.install_final.unlink()
        except OSError:
            pass

    def complete(self, app_id: str, kind: str, reason: str = "", code: str = "", space: dict[str, Any] | None = None, detail: str = "") -> None:
        """The result of one game: log line, state on steam/job and the list for the final message.
        Kinds: ok, failed, skipped (the Steam client handles it already), no_space, game_running."""
        if app_id in self.handled:
            if reason:
                self.log(f"appid={app_id}: {reason}")
            return
        self.handled.add(app_id)
        attrs: dict[str, Any] = {"appid": app_id, "position": self.position, "count": len(self.app_ids)}
        log_reason = f"{reason} ({detail})" if detail else reason
        if kind == "ok":
            self.ok.append(app_id)
            if self.game_is_new:
                self.new.append(app_id)
            # The report tells by this line that a Steam Engine job did it (source 'ha')
            self.log(f"OK: appid={app_id} installed/updated by the Steam client.")
            attrs["percent"] = 100
            self.send_state("installed", attrs)
            return
        if kind == "failed":
            self.failed.append(app_id)
            self.log(f"ERROR: appid={app_id} - {log_reason}")
            state = "error"
        else:
            if kind == "no_space" and space:
                self.no_space.append(space)
            elif kind == "game_running":
                self.game_running.append(app_id)
            else:
                self.skipped.append(app_id)
            self.log(f"Skipped: appid={app_id} - {log_reason}.")
            state = "skipped"
        attrs["reason"] = reason
        attrs["reason_code"] = code
        if space:
            for key in ("needed_gb", "free_gb", "drive"):
                attrs[key] = space[key]
        self.send_state(state, attrs)

    def result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "count": len(self.app_ids),
            "ok": self.ok,
            "failed": self.failed,
            "skipped": self.skipped,
            "no_space": self.no_space,
            "game_running": self.game_running,
            "new": self.new,
        }
        if self.game_running:
            # The game that runs now: Home Assistant waits for it to close, also while the agent
            # does not report it yet
            running = steam.running_app_id()
            if running:
                result["game_appid"] = str(running)
        return result

    # --- Steam client -----------------------------------------------------------------------------

    def stop_client(self) -> bool:
        """True when the client is not running (any more). As every job: 90 s, then 60 s more, then
        a short pause for it to let go of its files."""
        if not self.ctx.client.running():
            return True
        self.steam_stopped = True
        # A client asked to exit right after its start can take well over a minute
        if self.ctx.client.stop(90) or self.ctx.client.wait_exit(60):
            self.sleep(3)
            return True
        return False

    def start_client(self) -> None:
        if self.ctx.client.start():
            self.steam_started = time.time()
        self.steam_stopped = False

    @staticmethod
    def game_running_reason(app_id: str, was_installed: bool) -> str | None:
        """Why the game cannot be started now, or None."""
        running = steam.running_app_id()
        if running == int(app_id):
            return "the game is running"
        # First install: Steam reads new manifests only when it starts
        if not was_installed and running:
            return f"a game is running (appid={running}), the Steam client cannot restart for a first install"
        return None

    def wait_logged_on(self, since: float, timeout: float) -> bool:
        """The client is ready for steam:// commands once connection_log shows "[Logged On" after
        since (the log has local time)."""
        deadline = time.monotonic() + timeout
        tries = 0
        while time.monotonic() < deadline:
            # The client signs in only while the screen is on, and an idle PC's screen may go off
            # again meanwhile
            if tries % 5 == 0:
                self.ctx.client.wake_display()
            tries += 1
            self.sleep(3)
            for line in (read_tail(self.ctx.connection_log, 65536) or "").splitlines():
                m = _LOGGED_ON.match(line)
                if m and datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp() >= since:
                    return True
        return False

    def client_start_time(self) -> float | None:
        """When the running client last started and whether it has signed in since, from
        connection_log: the time of its last "Client version" line when no "[Logged On" line
        follows it, None when it is signed in (or the log does not tell)."""
        started: float | None = None
        for line in (read_tail(self.ctx.connection_log, 262144) or "").splitlines():
            m = _CLIENT_VERSION.match(line)
            if m:
                started = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
            elif started is not None and _LOGGED_ON.match(line):
                started = None
        return started

    def client_took_command(self, app_pattern: "re.Pattern[str]", manifest: str, log_offset: int, timeout: float = 30) -> bool:
        """After steam://validate: does the client work on the game? Its log names the game within
        seconds then ("Start validating appID ..."), or the manifest shows it busy."""
        waited = 0.0
        while True:
            lines, _ = read_new_lines(self.ctx.content_log, log_offset)
            if any(app_pattern.search(line) for line in lines):
                return True
            flags = vdf.file_number(manifest, "StateFlags")
            if flags is not None and flags & steam.ACTIVE:
                return True
            if waited >= timeout:
                return False
            self.sleep(3)
            waited += 3

    def update_by_manifest(self, app_id: str, manifest: str) -> tuple[str, str, str] | None:
        """Asks for an update the way a first install does: with the client closed, the manifest
        gets "update required" and "update started", and the client takes it up when it starts.
        Works whatever the client shows (desktop or Big Picture); a game without changes ends at
        once. None when the client was started with it, else the result for the game."""
        running = steam.running_app_id()
        if running:
            return "game_running", f"a game is running (appid={running}), the Steam client cannot restart for the update", "game_running"
        self.log(f"appid={app_id}: the Steam client did not act on steam://validate, asking for the update in the manifest (the client is restarted).")
        if not self.stop_client():
            return "error", "the Steam client did not exit", "steam_did_not_exit"
        text = read_text(manifest)
        flags = vdf.number_of(text, "StateFlags")
        if not text or flags is None:
            self.start_client()
            return "error", "the manifest of the game cannot be read", "unexpected_error"
        wanted = flags | steam.UPDATE_REQUIRED | steam.UPDATE_STARTED
        changed = re.sub(r'("StateFlags"\s+)"\d+"', lambda m: f'{m.group(1)}"{wanted}"', text, count=1)
        # Steam puts an update it found by itself off to a time of its own (at night, or days
        # later) and then leaves the flags above alone until that time: asked for here means now
        planned = vdf.number_of(text, "ScheduledAutoUpdate")
        if planned:
            changed = re.sub(r'("ScheduledAutoUpdate"\s+)"\d+"', lambda m: f'{m.group(1)}"0"', changed, count=1)
            self.log(f"appid={app_id}: Steam had put this update off (ScheduledAutoUpdate={planned}), that time is taken out of the manifest.")
        try:
            write_atomic(manifest, changed)
        except OSError as err:
            self.start_client()
            return "error", f"manifest not written: {err}", "manifest_not_written"
        self.restart_log_offset = file_size(self.ctx.content_log)
        self.sleep(2)
        self.start_client()
        if self.steam_started and not self.wait_logged_on(self.steam_started - 1, 180):
            self.log(f"Warning: appid={app_id} - the Steam client has not signed in 3 minutes after its start (is the screen off, or Steam waiting for a login?).")
        return None

    # --- manifests written by this job ------------------------------------------------------------

    def add_pending_cleanup(self, app_id: str, manifest: str) -> None:
        """A manifest this job wrote but could not take back now (a game runs, Steam did not exit).
        The next job removes it, otherwise it would block the shutdown for ever."""
        try:
            with open(self.pending_cleanup, "a", encoding="utf-8") as f:
                f.write(f"{app_id}|{manifest}\n")
        except OSError:
            pass

    def save_pending_cleanup(self, entries: list[str]) -> None:
        try:
            if entries:
                self.pending_cleanup.write_text("".join(e + "\n" for e in entries), encoding="utf-8")
            else:
                self.pending_cleanup.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def remove_manifest_files(manifest: str, app_id: str) -> None:
        downloading = os.path.join(os.path.dirname(manifest), "downloading")
        _remove_tree(os.path.join(downloading, app_id))
        try:
            os.unlink(manifest)
        except OSError:
            pass
        try:
            for name in os.listdir(downloading):
                if name.startswith(f"state_{app_id}_"):
                    os.unlink(os.path.join(downloading, name))
        except OSError:
            pass

    def remove_client_manifest(self, manifest: str, app_id: str) -> bool:
        """Takes back a manifest written by this job that Steam never installed, otherwise it hangs
        as "update started" for ever (and the agent reports a download that blocks the shutdown).
        Steam keeps a known manifest in memory and writes it again on exit, so a running client is
        closed first and started again; one that does not run stays closed. True when removed;
        otherwise the next job removes it."""
        flags = vdf.file_number(manifest, "StateFlags")
        if flags is None or flags & steam.FULLY_INSTALLED:
            return True
        if not self.ctx.client.running():
            self.remove_manifest_files(manifest, app_id)
            self.log(f"Unused manifest of appid={app_id} removed (Steam client not running).")
            return True
        if steam.running_app_id():
            self.log(f"Warning: appid={app_id} - a game is running, the unused manifest stays until the next job ({manifest}).")
            self.add_pending_cleanup(app_id, manifest)
            return False
        if not self.stop_client():
            self.log(f"Warning: appid={app_id} - the Steam client did not exit, the unused manifest stays until the next job ({manifest}).")
            self.add_pending_cleanup(app_id, manifest)
            return False
        self.remove_manifest_files(manifest, app_id)
        self.sleep(2)
        self.start_client()
        self.log(f"Unused manifest of appid={app_id} removed, Steam client started again.")
        return True

    def clear_pending_manifests(self) -> None:
        """Removes manifests left behind by an earlier job while no game runs. Only a manifest
        Steam never took on is touched: still as written, nothing downloaded. One that Steam has
        started to download in the meantime stays (Steam goes on with it)."""
        text = read_text(self.pending_cleanup)
        if text is None:
            return
        entries = [line for line in text.splitlines() if re.match(r"\d+\|", line)]

        def there(entry: str) -> bool:
            return os.path.isdir(os.path.dirname(entry.split("|", 1)[1]))

        # Entries on a drive that is not there now stay for a later job
        keep = [e for e in entries if not there(e)]
        todo = []
        for entry in entries:
            app_id, manifest = entry.split("|", 1)
            written = read_text(manifest)
            if (
                there(entry)
                and vdf.number_of(written, "StateFlags") == NEW_MANIFEST_FLAGS
                and not vdf.number_of(written, "BytesToDownload")
                and not os.path.exists(os.path.join(os.path.dirname(manifest), "downloading", app_id))
            ):
                todo.append((app_id, manifest))
        if not todo:
            self.save_pending_cleanup(keep)
            return
        if steam.running_app_id():
            self.log(f"Left-behind manifests ({len(todo)}) stay, a game is running.")
            return
        was_running = self.ctx.client.running()
        if not self.stop_client():
            self.log(f"Left-behind manifests ({len(todo)}) stay, the Steam client did not exit.")
            return
        for app_id, manifest in todo:
            self.remove_manifest_files(manifest, app_id)
            self.log(f"Left-behind manifest of appid={app_id} removed ({manifest}).")
        self.save_pending_cleanup(keep)
        if was_running:
            self.sleep(2)
            self.start_client()

    def manifest_owner(self, steamapps: str) -> str:
        """The Steam account of the installed games (LastOwner of a manifest) for a hand-made
        manifest: looked for in steamapps first, then in every other library ('' when none has one)."""
        folders = [steamapps]
        try:
            folders += [lib.steamapps for lib in steam.read_libraries(self.ctx.steam_root, self.ctx.drives) if lib.ready]
        except OSError:
            pass
        for folder in folders:
            try:
                names = sorted(os.listdir(folder))
            except OSError:
                continue
            for name in names:
                if name.startswith("appmanifest_") and name.endswith(".acf"):
                    owner = vdf.file_value(os.path.join(folder, name), "LastOwner") or ""
                    if re.fullmatch(r"[1-9]\d+", owner):
                        return owner
        return ""

    # --- one game ---------------------------------------------------------------------------------

    def client_install(self, app_id: str, app_name: str | None, install_dir: str, manifest: str, was_installed: bool) -> tuple[str, str, str]:
        """Has the Steam client install or update one game and waits for it: (result, reason, code)
        with result 'ok', 'error' or 'game_running'."""
        ctx = self.ctx
        # Checked again here: a game may have started during the app info call
        why = self.game_running_reason(app_id, was_installed)
        if why:
            return "game_running", why, "game_running"
        log_offset = file_size(ctx.content_log)
        trigger = time.time()
        trigger_unix = int(trigger)
        created_manifest = False
        app_pattern = re.compile(r"appid " + re.escape(app_id) + r"\b", re.IGNORECASE)

        if not was_installed:
            # First install: Steam reads new manifests only when it starts
            if not self.stop_client():
                return "error", "the Steam client did not exit", "steam_did_not_exit"
            added: newlib.NewLibrary | None = None
            if self.new_library_path:
                try:
                    added = newlib.create(ctx.steam_root, self.new_library_path, ctx.client.running)
                except newlib.LibraryError as err:
                    self.start_client()
                    return "error", str(err), err.code
                self.log(f"New library {added.path} added to libraryfolders.vdf (index {added.index}, backups: {', '.join(b for _f, b in added.files if b)}).")
            # The owner as the other games have it: from the main library when this one is new
            owner = self.manifest_owner(os.path.join(ctx.steam_root, "steamapps") if added else os.path.dirname(manifest))
            lines = ['"AppState"', "{", f'\t"appid"\t\t"{app_id}"', '\t"Universe"\t\t"1"']
            if app_name:
                # The name as a vdf string: no quotes or control characters, a backslash escaped
                safe = re.sub(r'["\x00-\x1f]', "", app_name).replace("\\", "\\\\")
                lines.append(f'\t"name"\t\t"{safe}"')
            # Update Required + Update Started: Steam starts the download right away
            lines.append(f'\t"StateFlags"\t\t"{NEW_MANIFEST_FLAGS}"')
            lines.append(f'\t"installdir"\t\t"{install_dir}"')
            if owner:
                lines.append(f'\t"LastOwner"\t\t"{owner}"')
            lines += ['\t"AutoUpdateBehavior"\t\t"0"', "}"]
            try:
                # Through a temporary file: a failed write never leaves an empty or cut-off manifest
                # that later jobs would take for an installed game
                write_atomic(manifest, "\n".join(lines) + "\n")
            except OSError as err:
                if added:
                    self.take_library_back(added, True)
                self.start_client()
                return "error", f"manifest not written: {err}", "manifest_not_written"
            created_manifest = True
            self.log(f"Manifest written: {manifest} (installdir='{install_dir}'), starting the Steam client.")
            log_offset = file_size(ctx.content_log)
            self.sleep(2)
            self.start_client()
            if added:
                # Steam must load the new library and keep every library from before
                failed = self.check_new_library(added, manifest, app_id, log_offset)
                if failed:
                    return failed
            # Steam takes the manifest once it is signed in (with the screen switched on, see
            # steam.display_wake_command). Not signed in after 3 minutes: said in the log, and the
            # start timeout below decides.
            if self.steam_started and not self.wait_logged_on(self.steam_started - 1, 180):
                self.log(f"Warning: appid={app_id} - the Steam client has not signed in 3 minutes after its start (is the screen off, or Steam waiting for a login?).")
            # The start timeout counts from the client start, not from before the shutdown
            trigger = time.time()
        else:
            # Update: steam://validate starts a pending update at once, without a restart
            if not ctx.client.running():
                self.start_client()
            if self.steam_started and time.time() - self.steam_started < 300:
                # The client was (re)started by this job just now: wait until it is logged on
                if not self.wait_logged_on(self.steam_started - 1, 180):
                    return "error", "the Steam client did not log on", "steam_not_logged_on"
                self.sleep(5)
            else:
                # A client somebody else started (with the desktop, after Home Assistant woke the
                # PC) that has not signed in yet: with the screen off it never does, and a
                # steam:// command would go nowhere. Wait for it, with the screen switched on.
                waiting_since = self.client_start_time()
                if waiting_since is not None:
                    self.log(f"appid={app_id}: the Steam client is running but has not signed in yet, waiting for it.")
                    if not self.wait_logged_on(waiting_since - 1, 180):
                        return "error", "the Steam client did not log on", "steam_not_logged_on"
                    self.sleep(5)
            # The log is read from before the client start: Steam may have begun the update by
            # itself right after starting. Only the start timeout counts from the validate.
            trigger = time.time()
            ctx.client.open_url(f"steam://validate/{app_id}")
            self.log(f"Update of appid={app_id} started with steam://validate.")
            if not self.client_took_command(app_pattern, manifest, log_offset):
                # The client's Big Picture mode takes the command and does nothing with it (seen
                # on a living-room PC): then the update is asked for in the manifest instead
                failed = self.update_by_manifest(app_id, manifest)
                if failed:
                    return failed
                # Read from before the client's start: it takes the update up within seconds of
                # signing in, and a game without changes is done right then
                log_offset = self.restart_log_offset
                trigger = time.time()

        # run_cancel: the reason of the last 'update canceled' line, until its 'scheduler finished'
        activity = started = suspend_logged = held = False
        finished: str | None = None
        last_cancel = run_cancel = last_result = ""
        fail_since: float | None = None
        phase = "prepare"
        dl_total = st_total = st_done = 0
        max_pct = verify_pct = 0.0
        io_pid: int | None = None
        base_w = base_r = acc_w = acc_r = last_w = last_r = 0
        written = read_bytes = last_written = last_read = 0
        last_activity = time.time()
        # What lies in the game's download folder, the surest sign of progress on Linux: the bytes
        # the kernel counts for the client came well after the files (seen on Btrfs: 16 % by the
        # counter when 52 % were there)
        download_folder = os.path.join(os.path.dirname(manifest), "downloading", app_id)
        staged = last_staged = 0
        # Steam reserved room for the files before the download (its log says so): then their
        # sizes say nothing, and only the counter is left
        reserved = False
        no_steam_since: float | None = None
        revalidated = 0
        round_at = time.time()
        size_on_disk = vdf.file_number(manifest, "SizeOnDisk") or 0
        # Steam is on it already (e.g. started the update by itself after the client start): no
        # start timeout
        flags_now = vdf.file_number(manifest, "StateFlags")
        if was_installed and flags_now is not None and flags_now & steam.ACTIVE:
            activity = True

        while True:
            self.sleep(ROUND_SEC)
            now = time.time()
            # The PC slept (standby, hibernation) since the last round: that time counts for no limit
            gap = now - round_at
            round_at = now
            if gap > SLEEP_GAP_SEC:
                last_activity += gap
                trigger += gap
                if fail_since:
                    fail_since += gap
                if no_steam_since:
                    no_steam_since += gap
                self.log(f"appid={app_id}: no round for {gap / 60:.0f} minutes (the PC slept?), the time limits leave that time out.")
            lines_read, log_offset = read_new_lines(ctx.content_log, log_offset)
            for line in lines_read:
                if not app_pattern.search(line):
                    continue
                activity = True
                # No progress while an error waits for Steam's retry: its failing retries log lines too
                if not fail_since:
                    last_activity = now
                m = _UPDATE_STARTED.search(line)
                if m:
                    started = True
                    dl_total = int(m.group(2))
                    st_total = int(m.group(4))
                    # A download Steam goes on with (paused, held for a game, a job sent again)
                    # starts with what is staged already: the progress counts from there
                    st_done = min(int(m.group(3)), st_total)
                    io_pid = None
                    acc_w = acc_r = last_written = last_read = 0
                    last_staged = 0
                    if st_done > 0:
                        self.log(f"appid={app_id}: Steam goes on with the download ({st_done / GB:.2f} of {st_total / GB:.2f} GB written, {dl_total / GB:.2f} GB to download).")
                    else:
                        self.log(f"appid={app_id}: Steam started the download ({dl_total / GB:.2f} GB to download, {st_total / GB:.2f} GB to write).")
                    continue
                m = _PREALLOCATED.search(line)
                if m:
                    reserved = int(m.group(1)) > 0
                    continue
                m = _UPDATE_CHANGED.search(line)
                if m:
                    change = m.group(1)
                    # Steam works on the game (again)
                    if change.startswith("Running Update"):
                        held = False
                    phase = client_phase(change) or phase
                    continue
                m = _UPDATE_CANCELED.search(line)
                if m:
                    last_cancel = run_cancel = m.group(1).strip()
                    continue
                m = _SCHEDULER_FINISHED.search(line)
                if m:
                    res = m.group(1).strip()
                    held = held_for_game(res, run_cancel)
                    run_cancel = ""
                    if res == "No Error":
                        finished = res
                    else:
                        # Steam retries by itself (~30 s); only an error it does not get past ends
                        # the job
                        last_result = res
                        if not fail_since:
                            fail_since = now
                            # Steam got past it only with real progress from here
                            last_written, last_read = written, read_bytes
                            self.log(f"appid={app_id}: Steam reports '{res}' ({last_cancel}), waiting for Steam to retry.")
                    continue
                m = _STAYING.search(line)
                if m:
                    # Kept queued. Suspended: held for a game, the client exits, another download
                    # goes first (Steam goes on with this one after it), or paused
                    res = m.group(1).strip()
                    held = held_for_game(res, run_cancel)
                    run_cancel = ""
                    if not suspend_logged:
                        suspend_logged = True
                        self.log(f"appid={app_id}: Steam keeps the update queued ({res}, {last_cancel}).")

            io = steam.client_io()
            if io:
                no_steam_since = None
                pid, io_w, io_r = io
                if io_pid is None:
                    io_pid, base_w, base_r = pid, io_w, io_r
                elif io_pid != pid:
                    # The client restarted itself: keep what the old process did, the new one
                    # counts from 0
                    acc_w += last_w - base_w
                    acc_r += last_r - base_r
                    io_pid, base_w, base_r = pid, 0, 0
                last_w, last_r = io_w, io_r
                written = acc_w + last_w - base_w
                read_bytes = acc_r + last_r - base_r
            elif no_steam_since is None:
                no_steam_since = now
            # Real progress only: idle Steam writes a few KB now and then, a download many MB, and a
            # check of the files reads many MB. Only such progress shows that Steam got past an error.
            if written - last_written >= CLIENT_PROGRESS_BYTES:
                last_activity, last_written, fail_since = now, written, None
            if read_bytes - last_read >= CLIENT_PROGRESS_BYTES:
                last_activity, last_read, fail_since = now, read_bytes, None
            if started and not reserved:
                staged = staged_bytes(download_folder)
                if staged - last_staged >= CLIENT_PROGRESS_BYTES:
                    last_activity, last_staged, fail_since = now, staged, None

            # Backstop for a missed end line: the manifest says installed, nothing pending, and
            # updated since the start
            if not finished and activity:
                text = read_text(manifest)
                f = vdf.number_of(text, "StateFlags")
                updated_at = vdf.number_of(text, "LastUpdated") or 0
                if f is not None and f & steam.FULLY_INSTALLED and not f & steam.UPDATE_REQUIRED and not f & (steam.ACTIVE | steam.QUEUED) and updated_at >= trigger_unix:
                    self.log(f"appid={app_id}: manifest shows the game installed (StateFlags={f}), no end line seen.")
                    finished = "No Error"

            if finished:
                flags = vdf.file_number(manifest, "StateFlags")
                for _ in range(6):
                    if flags is not None and flags & steam.FULLY_INSTALLED:
                        break
                    self.sleep(5)
                    flags = vdf.file_number(manifest, "StateFlags")
                if flags is not None and flags & steam.FULLY_INSTALLED and not flags & steam.UPDATE_REQUIRED:
                    return "ok", "", ""
                if flags is not None and flags & steam.UPDATE_REQUIRED and revalidated < 2:
                    # Verified, but the update itself is still pending: ask once more
                    revalidated += 1
                    finished = None
                    self.log(f"appid={app_id} still needs an update after the check (StateFlags={flags}), steam://validate again.")
                    ctx.client.open_url(f"steam://validate/{app_id}")
                    continue
                return "error", f"Steam finished, but the game is not installed (StateFlags={flags})", "not_installed_after"

            if held:
                # Steam holds downloads while a game runs (its default) and goes on after it: the
                # game waits for that in Home Assistant, which sends it again once the game is closed
                running = steam.running_app_id()
                if running:
                    why = "the game was started" if running == int(app_id) else f"a game was started (appid={running})"
                    return "game_running", f"{why}, Steam holds the download", "game_running"
            if fail_since and now - fail_since > CLIENT_RETRY_TIMEOUT:
                reason = f"Steam: {last_result}" + (f" ({last_cancel})" if last_cancel else "")
                if created_manifest and not started:
                    if not self.remove_client_manifest(manifest, app_id):
                        reason += "; manifest left behind, removed by the next job"
                elif started:
                    # The partial download stays: Steam keeps it queued and goes on by itself
                    reason += "; Steam keeps the download queued"
                return "error", reason, "steam_error"
            if not activity and now - trigger > CLIENT_START_TIMEOUT:
                reason = "the Steam client did not start the download (game not owned, or Steam offline)"
                if created_manifest and not self.remove_client_manifest(manifest, app_id):
                    reason += "; manifest left behind, removed by the next job"
                return "error", reason, "download_not_started"
            if no_steam_since and now - no_steam_since > 120:
                # A manifest Steam never touched is taken back (Steam is closed, so no restart)
                if created_manifest and not activity:
                    self.remove_client_manifest(manifest, app_id)
                return "error", "the Steam client is not running", "steam_not_running"
            if now - last_activity > CLIENT_IDLE_TIMEOUT:
                reason = f"no progress for {CLIENT_IDLE_TIMEOUT // 60} minutes" + (f" ({last_cancel})" if last_cancel else "")
                return "error", reason, "no_progress"

            attrs: dict[str, Any] = {"appid": app_id, "position": self.position, "count": len(self.app_ids)}
            if started and st_total > 0:
                # Round down: 100 % is only reported as 'installed'
                # The download folder holds what was staged before too; the counter only what
                # was written since
                pct = math.floor(min(0.999, max(st_done + written, staged) / st_total) * 1000) / 10
                max_pct = max(max_pct, pct)
                attrs["downloaded_gb"] = round(dl_total * max_pct / 100 / GB, 2)
                attrs["total_gb"] = round(dl_total / GB, 2)
            attrs["phase"] = phase
            if phase == "download":
                attrs["phase_percent"] = max_pct
            elif phase == "verify" and size_on_disk > 0 and not started:
                # A check before the download reads the whole game
                verify_pct = max(verify_pct, math.floor(min(0.999, read_bytes / size_on_disk) * 1000) / 10)
                attrs["phase_percent"] = verify_pct
            else:
                attrs["phase_percent"] = 0
            attrs["updated"] = utc_iso(last_activity)
            attrs["percent"] = max_pct
            # Sent every round, also unchanged: only end states are retained, so after a restart of
            # Home Assistant or an MQTT reconnect the running job shows again within seconds
            self.send_state("downloading", attrs)

    def take_library_back(self, added: "newlib.NewLibrary", remove_folder: bool) -> str:
        """Puts libraryfolders.vdf back after a new library that failed (the Steam client is
        closed) and removes what was created there when remove_folder. Returns what could not be
        done ('' when all is back)."""
        left = ""
        if not newlib.restore_config(added):
            newlib.set_restore_pending(added, "the backups could not be put back")
            left = f"libraryfolders.vdf NOT restored, see {newlib.restore_pending_file(added.steam_root)}"
        if remove_folder and not newlib.remove_folder(added):
            left += ("; " if left else "") + f"{added.path} not fully removed"
        return left

    def check_new_library(self, added: "newlib.NewLibrary", manifest: str, app_id: str, log_offset: int) -> tuple[str, str, str] | None:
        """After the client start with a new library: Steam must load it (its line in
        content_log.txt within 90 s) and still list every library from before. Otherwise the client
        is closed, libraryfolders.vdf put back, the manifest removed and the client started again;
        returns the error then, None when Steam took the library."""
        ctx = self.ctx
        loaded = newlib.wait_loaded(ctx.content_log, added.steamapps, log_offset, newlib.LOAD_TIMEOUT, sleep=self.sleep)
        lost = newlib.lost_libraries(ctx.steam_root, added.old_paths)
        if loaded and lost == []:
            self.log(f"Steam loaded the new library {added.path}.")
            newlib.remove_old_backups(added)
            return None
        if lost:
            code, reason = "library_config_lost", f"Steam no longer lists {', '.join(lost)} after the new library {added.path}"
        else:
            code, reason = "library_not_created", f"Steam did not load the new library {added.path}"
        self.log(f"ERROR: {reason}; taking it back.")
        if not self.stop_client():
            newlib.set_restore_pending(added, reason + "; the Steam client did not exit")
            return "error", f"{reason}; the Steam client did not exit, libraryfolders.vdf NOT restored, see {newlib.restore_pending_file(added.steam_root)}", code
        # With lost libraries the new folder stays (with its libraryfolder.vdf it is no longer offered)
        self.remove_manifest_files(manifest, app_id)
        left = self.take_library_back(added, remove_folder=not lost)
        self.start_client()
        return "error", reason + (f"; {left}" if left else "; libraryfolders.vdf was put back"), code

    def resolve_new_game_library(self) -> None:
        """Steam's default library, read before this job stops the Steam client (Steam rewrites
        localconfig.vdf when it exits) and kept for all games of the job. When the star cannot be
        read, the main Steam folder, as Steam itself would do."""
        try:
            default = steam.default_library(self.ctx.steam_root, steam.read_libraries(self.ctx.steam_root, self.ctx.drives))
        except OSError as err:
            self.new_game_library_problem = str(err)
            self.log(f"Warning: no library for first installs: {err}")
            return
        if default.library is None:
            self.new_game_library_problem = "no Steam library found"
            self.log(f"Warning: no library for first installs: {self.new_game_library_problem}")
            return
        self.new_game_library = default.library.path
        if default.from_star:
            self.log(f"Library for first installs: {self.new_game_library} (Steam's default library, index {default.index}).")
        else:
            self.log(f"Library for first installs: {self.new_game_library} (main Steam folder: {default.problem}).")

    def install_game(self, app_id: str) -> None:
        """The cheap local checks first, then the one web call (app info), then the space check."""
        ctx = self.ctx
        self.game_is_new = False
        self.new_library_path = ""
        ctx.drives.refresh()
        try:
            libs = steam.read_libraries(ctx.steam_root, ctx.drives)
        except OSError as err:
            # Without the list of libraries neither an installed game nor a library for a new one
            # is known
            self.complete(app_id, "failed", f"libraryfolders.vdf cannot be read: {err}", "library_unreadable")
            return
        where = steam.find_game(libs, app_id)
        if where.offline_library:
            # Steam lists the game for a library whose drive is not there: no second install elsewhere
            self.complete(app_id, "failed", f"the drive of the library {where.offline_library.path} is not available", "drive_unavailable", detail="the game is installed there")
            return
        was_installed = bool(where.manifest)
        if where.library and where.manifest:
            # An installed game stays in its library (a target drive is ignored)
            library = where.library
            manifest = where.manifest
            if app_id in self.targets:
                self.log(f"appid={app_id} is installed in {library.path}, the target drive is ignored.")
            # A first install Steam has not finished yet (held for a game, cut off, sent again)
            # still counts as new: Steam never had the game fully installed
            before = vdf.file_number(manifest, "StateFlags")
            if before is not None and not before & steam.FULLY_INSTALLED:
                self.game_is_new = True
        elif app_id in self.targets:
            # A first install to the drive chosen in HA: the library there by the rule of the
            # drives list, never another drive
            letter = self.targets[app_id]
            key = ctx.drives.key_of_letter(letter)
            if key is None or ctx.drives.mount_of_key(key) is None:
                # A hand start may have named a place no drive is mounted at: say which
                asked = f" {letter}" if letter.startswith("/") else ""
                self.complete(app_id, "failed", f"the target drive{asked} is not available", "drive_unavailable")
                return
            target = steam.drive_library(libs, letter, self.new_game_library or "")
            if target is None:
                dead = next((lib for lib in libs if lib.letter == letter), None)
                if dead:
                    # Steam lists a library there whose folder is gone: not replaced by a second one
                    self.complete(app_id, "failed", f"the library {dead.path} on the target drive has no steamapps folder (see libraryfolders.vdf)", "not_a_library")
                    return
                # A drive without a library: it gets <mount point>/SteamLibrary while the client is
                # closed for this install (client_install)
                taken = {k for k in (ctx.drives.key_of_letter(lib.letter) for lib in libs if lib.letter) if k}
                mount = ctx.drives.new_library_mount(letter, taken)
                if mount is None:
                    there = ctx.drives.mount_of_key(key)
                    problem = (drives.mount_problem(there) or drives.library_folder_problem(drives.new_library_path(there))) if there else ""
                    self.complete(app_id, "failed", f"the target drive {steam.drive_name(ctx.drives, libs, letter, self.new_game_library or '')} cannot take a Steam library", "drive_not_suitable", detail=problem)
                    return
                target = steam.Library(drives.new_library_path(mount), drive_ready=True, ready=False, letter=letter, mount=mount)
                self.new_library_path = target.path
            library = target
            self.log(f"Library for appid={app_id}: {library.path} (target drive {steam.drive_name(ctx.drives, libs, letter, self.new_game_library or '')}{', a new library' if self.new_library_path else ''}).")
            manifest = library.manifest(app_id)
            self.game_is_new = True
        else:
            # A first install goes to Steam's default library (the star), found at the start of the
            # job. Its drive not there: no first install, never silently to another drive.
            if not self.new_game_library:
                self.complete(app_id, "failed", f"no library for first installs: {self.new_game_library_problem}", "library_unreadable")
                return
            found = next((lib for lib in libs if lib.path == self.new_game_library), None)
            if found is None or not found.drive_ready:
                self.complete(app_id, "failed", f"the drive of the library {self.new_game_library} is not available", "drive_unavailable")
                return
            if not found.ready:
                self.complete(app_id, "failed", f"the default library '{self.new_game_library}' has no steamapps folder (see libraryfolders.vdf)", "not_a_library")
                return
            library = found
            manifest = library.manifest(app_id)
            self.game_is_new = True

        # Steam works on the game right now: leave it to Steam. Paused or queued alone is no
        # reason, steam://validate starts it at once.
        flags = vdf.file_number(manifest, "StateFlags")
        if flags is not None and flags & steam.ACTIVE:
            self.complete(app_id, "skipped", "the Steam client is handling this game already", "steam_busy", detail=f"StateFlags={flags}")
            return
        why = self.game_running_reason(app_id, was_installed)
        if why:
            self.complete(app_id, "game_running", why, "game_running")
            return

        self.log(f"Finding install folder and size for appid={app_id} ...")
        info = self.app_info(app_id)
        app_name: str | None = None
        if info:
            install_dir = info["installdir"]
            app_name = info["name"]
            # A first install writes installdir into the manifest: only a plain folder name
            if not was_installed and not vdf.plain_folder_name(install_dir):
                self.complete(app_id, "failed", "install folder unknown", "install_folder_unknown", detail=f"installdir '{install_dir}' from api.steamcmd.net is not a plain folder name")
                return
        elif was_installed:
            # An update needs no app info (Steam knows the game); only the space check is left out
            install_dir = vdf.file_value(manifest, "installdir") or ""
            self.log(f"Warning: appid={app_id} - no app info from api.steamcmd.net, updating anyway (installdir='{install_dir}' from the manifest), size unknown.")
        else:
            self.complete(app_id, "failed", "install folder unknown", "install_folder_unknown", detail="no app info from api.steamcmd.net")
            return
        if not self.new_library_path and not os.path.isdir(library.steamapps):
            self.complete(app_id, "failed", f"the drive of the library {library.path} is not available", "drive_unavailable")
            return

        # Space check: the missing part of the game size plus a reserve. A first install counts
        # without DLC (minimum); only a sure lack of space blocks.
        if info:
            manifest_text = read_text(manifest) or ""
            state = vdf.parse(manifest_text).get("AppState")
            installed = list(state["InstalledDepots"]) if isinstance(state, dict) and isinstance(state.get("InstalledDepots"), dict) else []
            size = depot_size(info["app"], installed, False)
            if not installed and size is not None:
                with_dlc = depot_size(info["app"], installed, True)
                if with_dlc and with_dlc > size:
                    self.log(f"First install appid={app_id}: with all DLC it would be {with_dlc / GB:.1f} GB.")
            if size is None:
                self.log(f"Warning: appid={app_id} - size unknown (no depot sizes from api.steamcmd.net), installing without a space check.")
            else:
                missing = max(0, size - (vdf.number_of(manifest_text, "SizeOnDisk") or 0))
                reserve = space_reserve(size)
                needed = missing + reserve
                # A library that is added only now has no folder yet: its drive counts
                space_path = library.mount.mountpoint if self.new_library_path and library.mount else library.path
                mounted = library.mount.mountpoint if library.mount else ""
                free = drives.free_bytes(ctx.space_test, space_path, library.letter, mounted)
                test = " (TEST VALUE from space_test_free_gb.txt)" if drives.space_test_gb(ctx.space_test, library.letter, mounted) is not None else ""
                if free is None:
                    self.log(f"Warning: appid={app_id} - free space on {library.path} unknown, installing without a space check.")
                else:
                    needed_gb = round(needed / GB, 1)
                    free_gb = round(free / GB, 1)
                    self.log(f"Space appid={app_id}: game {size / GB:.1f} GB, missing {missing / GB:.1f} GB + reserve {reserve / GB:.1f} GB = {needed_gb} GB, free on {mounted or library.path} {free_gb} GB{test}.")
                    if free < needed:
                        # The letter as in the drives list and the games' drive, so HA can compare them
                        self.complete(app_id, "no_space", "not enough space", "no_space", {"appid": app_id, "needed_gb": needed_gb, "free_gb": free_gb, "drive": library.letter or None})
                        return

        self.log(f"Installing appid={app_id} (installdir='{install_dir}') with the Steam client ({self.position} of {len(self.app_ids)}) ...")
        self.send_state("downloading", {"appid": app_id, "position": self.position, "count": len(self.app_ids), "percent": 0, "phase": "prepare", "phase_percent": 0})
        result, reason, code = self.client_install(app_id, app_name, install_dir, manifest, was_installed)
        if result == "ok":
            self.complete(app_id, "ok")
        elif result == "game_running":
            self.complete(app_id, "game_running", reason, code)
        else:
            self.complete(app_id, "failed", reason, code)

    def library_report(self) -> None:
        """The library changed: HA sees the new builds with the end of the job, not only with the
        agent's next report. Once per job, in its own process with a time limit (a hanging report
        would hold this job and its lock)."""
        try:
            done = subprocess.run(context.job_command("report"), env=context.job_environment(), timeout=REPORT_MAX_SEC, check=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
            if done.returncode != 0:
                self.log(f"Warning: library report ended with exit code {done.returncode} (see report.log).")
            else:
                self.log("Library report updated.")
        except subprocess.TimeoutExpired:
            self.log(f"Warning: library report still running after {REPORT_MAX_SEC} s, stopped.")
        except OSError as err:
            self.log(f"Warning: library report failed: {err}")

    # --- the job ----------------------------------------------------------------------------------

    def open_app_ids(self, ids: list[str], holder: context.Marker) -> list[str]:
        """The games of ids that no other install job has (running, per install.lock) or had (one
        that ended after this process started, per install_last.txt): HA sends a command again when
        it does not see the job start in time, so several copies of this job can wait for the same
        games. The first to get the lock takes them, the others leave them."""
        last: context.Marker | None = None
        try:
            if self.last_job.stat().st_mtime >= self.started_at:
                last = context.read_marker(self.last_job)
        except OSError:
            pass
        return [i for i in ids if not (holder.running and i in holder.app_ids) and not (last and i in last.app_ids)]

    def save_last_job(self, ids: list[str]) -> None:
        try:
            context.write_marker(self.last_job, ids)
        except OSError as err:
            self.log(f"Warning: install_last.txt not written: {err}")

    def run(self) -> int:
        ctx = self.ctx
        if not ctx.creds.usable:
            self.log(f"Warning: no state messages, MQTT login not usable: {ctx.creds.problem}.")
        if ctx.settings.problem:
            self.log(f"Warning: {ctx.settings.problem}.")
        # One job at a time. While the job lock is held this copy waits in short steps and looks
        # each time which of its games are still open; it ends quietly once none are. A running
        # install job is waited for as long as it runs (every game in it has its own time limits);
        # anything else (an uninstall) at most JOB_LOCK_WAIT_SEC.
        lock = ctx.job_lock()
        waited = 0
        wait_logged = False
        got = lock.acquire(0)
        while not got:
            holder = context.read_marker(ctx.install_lock)
            open_ids = self.open_app_ids(self.app_ids, holder)
            if not open_ids:
                # HA sent the command again (it did not see the job start): nothing to do
                self.log(f"Skipped: another install job has or had these games since this command came ({', '.join(self.app_ids)}).")
                return 0
            if not holder.running:
                if waited >= JOB_LOCK_WAIT_SEC:
                    reason = f"another Steam job still runs after {JOB_LOCK_WAIT_SEC // 60} minutes"
                    self.log(f"Stopped: {reason}, not installed: {', '.join(open_ids)}.")
                    self.send_state("done_with_errors", {"count": len(open_ids), "ok": [], "failed": open_ids, "skipped": [], "no_space": [], "game_running": [], "new": [], "reason": reason, "reason_code": "job_running"})
                    # Reported: other copies waiting for the same games leave them
                    self.save_last_job(open_ids)
                    return 1
                waited += JOB_LOCK_STEP_SEC
            if not wait_logged:
                what = f"an install job, PID {holder.pid}" if holder.running else "an uninstall"
                self.log(f"Waiting: the job lock is held ({what}); open: {', '.join(open_ids)}.")
                wait_logged = True
            got = lock.acquire(JOB_LOCK_STEP_SEC)
        # Also when the lock came at once: a job that ended just before may have had some of the games
        open_ids = self.open_app_ids(self.app_ids, context.read_marker(ctx.install_lock))
        if not open_ids:
            self.log(f"Skipped: the job that just ended had these games ({', '.join(self.app_ids)}).")
            lock.release()
            return 0
        if len(open_ids) < len(self.app_ids):
            self.log(f"Left out, handled by the job waited for: {', '.join(i for i in self.app_ids if i not in open_ids)}.")
            self.app_ids = open_ids

        exit_code = 1
        job_error = ""
        try:
            # A lock file left behind: the last job was interrupted, or its end state could not be sent
            if ctx.install_lock.exists():
                self.log("The last job did not end cleanly (install.lock left behind).")
                self.send_pending_end()
            # The job ID too: the report names the job in 'aborted' when this job is interrupted
            context.write_marker(ctx.install_lock, self.app_ids, self.job_id)
            named = ", ".join(f"{i} to {self.ctx.drives.name_of_letter(self.targets[i])}" if i in self.targets else i for i in self.app_ids)
            self.log(f"Accepted: {len(self.app_ids)} game(s) ({named}){f', job {self.job_id}' if self.job_id else ''}.")
            self.send_state("started", {"appids": self.app_ids, "count": len(self.app_ids)})
            self.resolve_new_game_library()
            try:
                self.clear_pending_manifests()
            except OSError as err:
                self.log(f"Warning: left-behind manifests not cleared: {err}")
            for index, app_id in enumerate(self.app_ids):
                self.position = index + 1
                try:
                    self.install_game(app_id)
                except Exception as err:  # noqa: BLE001 - one game must not end the job
                    self.complete(app_id, "failed", f"unexpected exception: {err}", "unexpected_error")
            if self.ok:
                self.library_report()
            if self.failed or self.no_space or self.game_running:
                self.send_end("done_with_errors", self.result())
            else:
                self.send_end("done", self.result())
                exit_code = 0
        except Exception as err:  # noqa: BLE001 - the job ends for HA in any case
            job_error = str(err)
            self.log(f"ERROR: the job stopped: {job_error}")
        finally:
            if not self.ended:
                # Games not handled yet count as failed
                self.failed += [i for i in self.app_ids if i not in self.handled]
                result = self.result()
                result["reason"] = f"the job stopped: {job_error}" if job_error else "the job stopped"
                result["reason_code"] = "job_failed"
                self.send_end("done_with_errors", result)
            # A client this job shut down is started again, also when it exits only now
            if self.steam_stopped:
                try:
                    if ctx.client.start(wait_exit=60):
                        self.log("Steam client started again (it was shut down by this job).")
                    else:
                        self.log("Warning: the Steam client this job shut down did not exit, it keeps running.")
                except OSError as err:
                    self.log(f"Warning: the Steam client could not be started again: {err}")
            # Before the job lock is free: a copy of this job that waited for it leaves these games
            self.save_last_job(self.app_ids)
            # With an unsent end state the lock file stays: the report sends the state later
            if not self.end_pending:
                try:
                    ctx.install_lock.unlink()
                except OSError:
                    pass
            lock.release()
        return exit_code


def _remove_tree(path: str) -> None:
    """Deletes a folder with everything in it, without following links. Never raises."""
    if os.path.islink(path):
        try:
            os.unlink(path)
        except OSError:
            pass
    elif os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def main(app_ids_text: str, job_id: str = "") -> int:
    log = Log(context.state_dir() / "install.log")
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        log(f"Stopped: {err}")
        return 1
    app_ids, targets = parse_app_ids(app_ids_text)
    if not app_ids:
        log(f"No job: no app IDs given ('{app_ids_text[:80]}').")
        return 0
    if not re.fullmatch(r"[a-z0-9]{0,16}", job_id):
        log("Warning: job ID ignored, not 1 to 16 of a-z and 0-9.")
        job_id = ""
    return InstallJob(ctx, log, app_ids, targets, job_id).run()
