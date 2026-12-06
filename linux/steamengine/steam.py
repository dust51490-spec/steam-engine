"""The Steam client on Linux: where it lives, its libraries and manifests, what it runs right now,
and how it is started, asked to exit and given steam:// commands.

The files are the ones the Windows side reads (libraryfolders.vdf, appmanifest_*.acf,
localconfig.vdf, logs/content_log.txt); what Windows keeps in the registry comes from /proc here.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from . import vdf
from .config import Settings
from .drives import DriveMap, Mount
from .util import read_text

# Bits of StateFlags in an appmanifest (EAppState of the Steam client)
UPDATE_REQUIRED = 2
FULLY_INSTALLED = 4
UPDATE_RUNNING = 256
UPDATE_PAUSED = 512
UPDATE_STARTED = 1024
UNINSTALLING = 2048
RECONFIGURING = 65536
VALIDATING = 131072
ADDING_FILES = 262144
PREALLOCATING = 524288
DOWNLOADING = 1048576
STAGING = 2097152
COMMITTING = 4194304
# Steam works on the game right now. Not FULLY_INSTALLED (set on every installed game), and not
# UPDATE_PAUSED or UPDATE_STARTED alone: those only mean paused or queued, which can last for weeks.
ACTIVE = UPDATE_RUNNING | RECONFIGURING | VALIDATING | ADDING_FILES | PREALLOCATING | DOWNLOADING | STAGING | COMMITTING
# Paused or queued, nothing happening right now
QUEUED = UPDATE_PAUSED | UPDATE_STARTED

FLATPAK_ID = "com.valvesoftware.Steam"

# Apps that have an appmanifest but are no games: Steam installs and updates them by itself, and
# they must never show up in the library or be offered for deletion. By ID where known, and by
# name for the Proton versions and runtimes still to come.
TOOL_APP_IDS = frozenset(
    {
        "228980",  # Steamworks Common Redistributables
        "1070560",  # Steam Linux Runtime 1.0 (scout)
        "1391110",  # Steam Linux Runtime 2.0 (soldier)
        "1628350",  # Steam Linux Runtime 3.0 (sniper)
        "4183110",  # Steam Linux Runtime 4.0
        "1493710",  # Proton Experimental
        "2180100",  # Proton Hotfix
        "1826330",  # Proton EasyAntiCheat Runtime
        "1161040",  # Proton BattlEye Runtime
    }
)
_TOOL_NAME = re.compile(
    r"^(Steam Linux Runtime\b|Steamworks Common Redistributables$|Proton (\d|Experimental|Hotfix|Next|EasyAntiCheat|BattlEye))",
    re.IGNORECASE,
)


def is_tool(app_id: str, name: str | None) -> bool:
    return app_id in TOOL_APP_IDS or bool(name and _TOOL_NAME.match(name.strip()))


# --- where Steam lives ----------------------------------------------------------------------------


def find_steam_root(settings: Settings | None = None) -> str:
    """The main Steam folder (the one with steamapps): from the settings, else the usual places of
    the package, the Flatpak and the Snap. The first place when none has a Steam."""
    home = Path.home()
    places = [
        home / ".steam" / "root",
        home / ".steam" / "steam",
        home / ".local" / "share" / "Steam",
        home / ".var" / "app" / FLATPAK_ID / ".local" / "share" / "Steam",
        home / ".var" / "app" / FLATPAK_ID / "data" / "Steam",
        home / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
    ]
    if settings and settings.steam_root:
        places.insert(0, Path(os.path.expanduser(settings.steam_root)))
    for p in places:
        if (p / "steamapps").is_dir():
            return os.path.realpath(p)
    return os.path.realpath(places[0])


def steam_command(settings: Settings | None, steam_root: str) -> list[str]:
    """How the client is called: the setting, else "steam", else the Flatpak or the Snap."""
    if settings and settings.steam_command:
        return shlex.split(settings.steam_command)
    if f"/.var/app/{FLATPAK_ID}/" in steam_root + "/" and shutil.which("flatpak"):
        return ["flatpak", "run", FLATPAK_ID]
    if "/snap/steam/" in steam_root + "/" and shutil.which("snap"):
        return ["snap", "run", "steam"]
    if shutil.which("steam"):
        return ["steam"]
    if shutil.which("flatpak"):
        return ["flatpak", "run", FLATPAK_ID]
    return ["steam"]


# --- processes ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Proc:
    pid: int
    exe: str  # '' when it cannot be read (another user's process, a kernel thread)
    argv: tuple[str, ...]

    @property
    def name(self) -> str:
        return os.path.basename(self.exe or (self.argv[0] if self.argv else ""))


def processes(proc: str = "/proc") -> Iterator[Proc]:
    """The running processes this user can see."""
    try:
        names = os.listdir(proc)
    except OSError:
        return
    for name in names:
        if not name.isdigit():
            continue
        base = os.path.join(proc, name)
        try:
            with open(os.path.join(base, "cmdline"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        try:
            exe = os.readlink(os.path.join(base, "exe"))
        except OSError:
            exe = ""
        # The file was replaced meanwhile (Steam updated itself)
        if exe.endswith(" (deleted)"):
            exe = exe[: -len(" (deleted)")]
        argv = tuple(a.decode("utf-8", errors="replace") for a in raw.split(b"\0") if a)
        yield Proc(int(name), exe, argv)


def process_alive(pid: int, proc: str = "/proc") -> bool:
    return pid > 0 and os.path.isdir(os.path.join(proc, str(pid)))


def client_pids(proc: str = "/proc") -> list[int]:
    """The PIDs of the Steam client itself: the program "steam" (not the shell script of the same
    name that starts it, and not steamwebhelper)."""
    return sorted(p.pid for p in processes(proc) if p.exe and os.path.basename(p.exe) == "steam")


def client_running(proc: str = "/proc") -> bool:
    return bool(client_pids(proc))


def reaper_app_id(p: Proc) -> str | None:
    """The app a process of Steam's launcher "reaper" runs (reaper SteamLaunch AppId=<id> -- ...),
    or None. Steam starts every game through it, also those of Proton."""
    if os.path.basename(p.argv[0] if p.argv else "") != "reaper" and p.name != "reaper":
        return None
    for i, arg in enumerate(p.argv[:-1]):
        if arg == "SteamLaunch":
            m = re.fullmatch(r"AppId=(\d+)", p.argv[i + 1])
            return m.group(1) if m else None
    return None


def running_apps(proc: str = "/proc") -> dict[str, int]:
    """The apps Steam runs right now, each with the PID of its reaper (several games at once
    included), oldest first."""
    found: dict[str, int] = {}
    for p in sorted(processes(proc), key=lambda p: p.pid):
        app_id = reaper_app_id(p)
        if app_id and app_id != "0" and app_id not in found:
            found[app_id] = p.pid
    return found


def running_app_id(proc: str = "/proc") -> int:
    """The app ID of the game Steam runs right now, or 0."""
    apps = running_apps(proc)
    return int(next(iter(apps))) if apps else 0


def children_of(pid: int, proc: str = "/proc") -> list[int]:
    """All processes below a process (its children and theirs), nearest first."""
    parents: dict[int, list[int]] = {}
    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return []
    for name in names:
        stat = read_text(os.path.join(proc, name, "stat"))
        if not stat:
            continue
        # "<pid> (<name, may hold blanks and brackets>) <state> <ppid> ..."
        rest = stat.rpartition(")")[2].split()
        if len(rest) >= 2 and rest[1].isdigit():
            parents.setdefault(int(rest[1]), []).append(int(name))
    found: list[int] = []
    todo = [pid]
    while todo:
        for child in parents.get(todo.pop(0), []):
            if child not in found:
                found.append(child)
                todo.append(child)
    return found


def folder_processes(folder: str, proc: str = "/proc") -> list[Proc]:
    """The processes that run from a folder: their program or working directory lies in it, or an
    argument names a file in it (a Windows game under Proton: the program is Wine, the game's .exe
    is its argument, as a path or as Z:\\...)."""
    base = os.path.realpath(folder).rstrip("/") + "/"
    wine = ("Z:" + base.replace("/", "\\")).lower()
    found: list[Proc] = []
    for p in processes(proc):
        try:
            cwd = os.readlink(os.path.join(proc, str(p.pid), "cwd"))
        except OSError:
            cwd = ""
        inside = (p.exe + "/").startswith(base) or (cwd + "/").startswith(base)
        if not inside:
            inside = any(a.startswith(base) or a.lower().startswith(wine) for a in p.argv)
        if inside:
            found.append(p)
    return found


def client_io(proc: str = "/proc") -> tuple[int, int, int] | None:
    """(PID, bytes written, bytes read) of the Steam client, None when it does not run. Steam does
    not write the download progress anywhere, but the bytes it writes match what it has to stage.
    The client can be more than one process named "steam" (a launcher and the client itself): their
    bytes are added up, and the PID is the oldest one's (a new one means the client restarted)."""
    first: int | None = None
    written = read = 0
    for pid in client_pids(proc):
        values: dict[str, int] = {}
        for line in (read_text(os.path.join(proc, str(pid), "io")) or "").splitlines():
            key, _, value = line.partition(":")
            if value.strip().isdigit():
                values[key.strip()] = int(value.strip())
        if not values:
            continue
        if first is None:
            first = pid
        # What went to and came from the disk; where the kernel does not count that, what was
        # written and read at all
        written += values.get("write_bytes") or values.get("wchar", 0)
        read += values.get("read_bytes") or values.get("rchar", 0)
    return None if first is None else (first, written, read)


# --- the client -----------------------------------------------------------------------------------


def launch_detached(argv: list[str]) -> None:
    """Starts a program that outlives this one and is no part of it: as a unit of its own with
    systemd (the agent is a systemd service, and what it starts would be stopped with it), else in
    a session of its own. Raises OSError when it cannot be started."""
    if os.environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
        run = ["systemd-run", "--user", "--quiet", "--collect", "--no-block", "--same-dir", "--"]
        try:
            done = subprocess.run(run + argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=False)
            if done.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)  # noqa: S603


# --- input caused by this side's own Steam calls --------------------------------------------------
# A client start or a steam:// command makes the desktop see input although nobody is at the PC
# (Steam sets up its virtual input devices and brings up its window; seen on KDE Plasma: "last input"
# jumped to 3 s after a client start, while switching the screen on or off changed nothing). The
# jobs note the time of such a call, and the agent does not report an input that comes up right
# after one, so Home Assistant does not take a PC it woke itself for one used by hand.

# How long after an own call an input still counts as caused by it
OWN_CALL_WINDOW_SEC = 30


def own_call_times(path: str | os.PathLike[str]) -> list[float]:
    """The noted times of own calls (seconds since the epoch, oldest first)."""
    times = []
    for line in (read_text(path) or "").splitlines():
        try:
            times.append(float(line.strip()))
        except ValueError:
            continue
    return times


def caused_by_own_call(input_time: float, calls: list[float]) -> bool:
    """True when an input came up right after an own Steam call: from 2 s before it (the clocks are
    read in different processes) to OWN_CALL_WINDOW_SEC after it."""
    return any(-2 <= input_time - call <= OWN_CALL_WINDOW_SEC for call in calls)


def display_wake_command(setting: str = "") -> list[str]:
    """The command that switches the screen back on, [] for none: the setting ("off" for none, or a
    command of your own), else what this desktop has for it.

    Why: a Steam client started while the display is powered off (the idle PC's screen sleeps, the
    TV is off) starts up but does not sign in until the screen comes back, so nothing would be
    installed on a PC nobody sits at. Seen on KDE Plasma (Wayland): signed in 4 s after its start
    with the screen on, not at all within 2 minutes with it off, and 1 s after it came on."""
    text = setting.strip()
    if text.lower() in ("off", "no", "none", "false"):
        return []
    if text and text.lower() != "auto":
        return shlex.split(text)
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
    if "KDE" in desktop and shutil.which("kscreen-doctor"):
        return ["kscreen-doctor", "--dpms", "on"]
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        return ["hyprctl", "dispatch", "dpms", "on"]
    if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
        return ["swaymsg", "output", "*", "power", "on"]
    if "GNOME" in desktop and shutil.which("busctl"):
        mutter = "org.gnome.Mutter.DisplayConfig"
        return ["busctl", "--user", "set-property", mutter, "/org/gnome/Mutter/DisplayConfig", mutter, "PowerSaveMode", "i", "0"]
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11" and shutil.which("xset"):
        return ["xset", "dpms", "force", "on"]
    return []


class Client:
    """Starting and stopping the Steam client. Never closed by force: -shutdown asks it to exit. A
    job that closed it must start it again, also when it exits only after the wait."""

    # A client that only just started is given this long before it is asked to exit again. (Asked
    # 8 s and 25 s after its start, a client took 75 s to exit; asked after 40 s, 4 s. What it was
    # busy with is not known, so the jobs also wait longer for the exit.)
    SETTLE_SEC = 25

    def __init__(self, command: list[str], proc: str = "/proc", wake_command: list[str] | None = None, calls_file: str | os.PathLike[str] | None = None) -> None:
        self.command = list(command)
        self.proc = proc
        self.wake_command = list(wake_command or [])
        # Where the times of this side's own client starts and steam:// commands are noted
        # (own_call_times), None for nowhere
        self.calls_file = calls_file

    def _note_own_call(self) -> None:
        if self.calls_file is None:
            return
        try:
            now = time.time()
            keep = [t for t in own_call_times(self.calls_file) if now - t < 3600][-9:]
            with open(self.calls_file, "w", encoding="ascii") as f:
                f.write("".join(f"{t:.3f}\n" for t in [*keep, now]))
        except OSError:
            pass

    def wake_display(self) -> None:
        """Switches the screen on (display_wake_command); the client signs in only with it on."""
        if not self.wake_command:
            return
        try:
            subprocess.run(self.wake_command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            pass

    def age(self) -> float | None:
        """Seconds since the client started, None when it does not run."""
        ages = []
        for pid in client_pids(self.proc):
            try:
                ages.append(time.time() - os.stat(os.path.join(self.proc, str(pid))).st_mtime)
            except OSError:
                pass
        return max(ages) if ages else None

    def running(self) -> bool:
        return client_running(self.proc)

    def wait_exit(self, timeout: float) -> bool:
        """Waits up to timeout seconds for the client to exit; True when it does not run (any more)."""
        deadline = time.monotonic() + timeout
        while self.running() and time.monotonic() < deadline:
            time.sleep(1)
        return not self.running()

    def stop(self, timeout: float = 90) -> bool:
        """Asks the client to exit and waits up to timeout seconds; True when it does not run."""
        if not self.running():
            return True
        # With the screen on, as for a start: the jobs that stop the client start it again
        self.wake_display()
        age = self.age()
        if age is not None and age < self.SETTLE_SEC:
            time.sleep(self.SETTLE_SEC - age)
        launch_detached(self.command + ["-shutdown"])
        return self.wait_exit(timeout)

    def start(self, wait_exit: float = 0) -> bool:
        """Starts the client in the background (-silent). wait_exit first waits that long for a
        client that is still shutting down. True when started, False when a client still runs."""
        if wait_exit > 0:
            self.wait_exit(wait_exit)
        if self.running():
            return False
        self.wake_display()
        self._note_own_call()
        launch_detached(self.command + ["-silent"])
        return True

    def open_url(self, url: str, own: bool = True) -> None:
        """Hands a steam:// command to the client (it starts first if it does not run). own: a
        call of a job, not something a person asked for at the PC (see own_call_times)."""
        if own:
            self._note_own_call()
        launch_detached(self.command + [url])


# --- libraries ------------------------------------------------------------------------------------


@dataclass
class Library:
    path: str
    # The drive is there (a USB disk can be unplugged while Steam keeps its library listed)
    drive_ready: bool = False
    # Drive there and steamapps readable (a deleted library folder: drive_ready, not ready)
    ready: bool = False
    # The games Steam lists for this library in the vdf (also when it is not ready)
    app_ids: list[str] = field(default_factory=list)
    # The number of its block in libraryfolders.vdf (the main folder is 0), None if not found
    index: int | None = None
    # The letter of its drive ('C:', '' for none) and where that is mounted now
    letter: str = ""
    mount: Mount | None = None

    @property
    def steamapps(self) -> str:
        return os.path.join(self.path, "steamapps")

    def manifest(self, app_id: str) -> str:
        return os.path.join(self.steamapps, f"appmanifest_{app_id}.acf")


def _same_folder(a: str, b: str) -> bool:
    if os.path.normpath(a) == os.path.normpath(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def read_libraries(steam_root: str, drive_map: DriveMap, tries: int = 5, pause: float = 0.5) -> list[Library]:
    """The Steam libraries: the main Steam folder plus every library in libraryfolders.vdf. Steam
    rewrites the file at every start, so it is tried again; if it stays unreadable this raises
    OSError (a list without the other libraries would make their games look uninstalled)."""
    libs: list[Library] = []

    def add(path: str, ids: list[str], index: int | None) -> None:
        path = os.path.normpath(path)
        for lib in libs:
            if _same_folder(lib.path, path):
                lib.app_ids += [i for i in ids if i not in lib.app_ids]
                if lib.index is None:
                    lib.index = index
                return
        where = drive_map.library(path)
        libs.append(Library(path, where.drive_ready, where.ready, list(dict.fromkeys(ids)), index, where.letter, where.mount))

    add(steam_root, [], 0)
    for file in (os.path.join(steam_root, "steamapps", "libraryfolders.vdf"), os.path.join(steam_root, "config", "libraryfolders.vdf")):
        if not os.path.exists(file):
            continue
        blocks = None
        for attempt in range(tries):
            blocks = vdf.library_blocks(read_text(file))
            if blocks is not None:
                break
            if attempt + 1 < tries:
                time.sleep(pause)
        if blocks is None:
            raise OSError(f"libraryfolders.vdf not readable ({file}): incomplete")
        for block in blocks:
            if block["path"]:
                add(block["path"], block["apps"], block["index"])
    return libs


@dataclass
class GamePlace:
    library: Library | None = None  # the first ready library with the game's appmanifest
    manifest: str | None = None
    # Otherwise a library on a drive that is not there but listed with the game (USB disk
    # unplugged): the game must not be installed twice
    offline_library: Library | None = None


def find_game(libs: list[Library], app_id: str) -> GamePlace:
    """Where a game is installed. All empty: not installed."""
    for lib in libs:
        if lib.ready and os.path.exists(lib.manifest(app_id)):
            return GamePlace(lib, lib.manifest(app_id))
    for lib in libs:
        if not lib.drive_ready and app_id in lib.app_ids:
            return GamePlace(offline_library=lib)
    return GamePlace()


def drive_library(libs: list[Library], letter: str, default_path: str = "") -> Library | None:
    """The Steam library a game goes to on a drive, or None when no ready library is there. Several
    libraries on one drive: the default library wins, else the lowest index. The same rule for the
    drives list sent to HA and for the target drive of an install, so both name the same library."""
    best: Library | None = None
    for lib in libs:
        if not lib.ready or not letter or lib.letter != letter:
            continue
        if default_path and lib.path == default_path:
            return lib
        if best is None or (lib.index if lib.index is not None else 1 << 30) < (best.index if best.index is not None else 1 << 30):
            best = lib
    return best


def drive_name(drive_map: DriveMap, libs: list[Library], letter: str, default_path: str = "") -> str:
    """A drive as a person reads it, the place it is mounted at: the same one the drives list sends
    to HA as mount (where the library of drive_library lies), so that logs, reasons and Home
    Assistant name a drive alike also when its file system is mounted at several places."""
    lib = drive_library(libs, letter, default_path)
    if lib is not None and lib.mount is not None:
        return lib.mount.mountpoint
    return drive_map.name_of_letter(letter)


def shared_install_dir(steamapps: str, app_id: str, install_dir: str, tries: int = 3) -> tuple[str, str, str] | None:
    """Another app of the library whose appmanifest names the same install folder (Steam lets apps
    share one, e.g. a game and its editor): (app ID, name, unclear), or None. unclear is '' for the
    first app found, else what could not be read: then it is not known whether another app shares
    the folder, and the folder must not be deleted."""
    if not install_dir or not os.path.isdir(steamapps):
        return None
    try:
        files = sorted(os.listdir(steamapps))
    except OSError as err:
        return "", "", f"{steamapps} cannot be read: {err}"
    for name in files:
        m = re.fullmatch(r"appmanifest_(\d+)\.acf", name)
        if not m or m.group(1) == app_id:
            continue
        path = os.path.join(steamapps, name)
        text = None
        other_dir = None
        for attempt in range(tries):
            if attempt:
                time.sleep(0.2)
            text = read_text(path)
            other_dir = vdf.value_of(text, "installdir")
            if other_dir:
                break
        if not other_dir:
            if not os.path.exists(path):
                continue
            return m.group(1), "", f"{path} cannot be read or names no installdir"
        # Compared as Steam on Linux names folders: with case
        if other_dir != install_dir:
            continue
        return m.group(1), vdf.value_of(text, "name") or m.group(1), ""
    return None


# --- Steam's default library ----------------------------------------------------------------------


def user_data_folder(steam_root: str) -> str | None:
    """The userdata folder of the Steam account whose settings count, or None: the only account
    folder, else the one whose config/localconfig.vdf was written last (the last one logged on)."""
    userdata = os.path.join(steam_root, "userdata")
    try:
        dirs = [os.path.join(userdata, n) for n in os.listdir(userdata) if n.isdigit() and n != "0"]
    except OSError:
        return None
    dirs = [d for d in dirs if os.path.isdir(d)]
    if len(dirs) == 1:
        return dirs[0]
    latest: str | None = None
    latest_time = 0.0
    for d in dirs:
        try:
            mtime = os.path.getmtime(os.path.join(d, "config", "localconfig.vdf"))
        except OSError:
            continue
        if mtime > latest_time:
            latest, latest_time = d, mtime
    return latest


@dataclass
class DefaultLibrary:
    library: Library | None  # may be on a drive that is not there: check drive_ready
    index: int | None = None  # the index read from Steam, None when it could not be read
    from_star: bool = False  # True when library is the star; False for the fallback
    problem: str = ""  # why the star could not be used


def default_library(steam_root: str, libs: list[Library], tries: int = 3) -> DefaultLibrary:
    """Steam's default library: the one with the star in Steam > Settings > Storage, which Steam
    keeps as "LastInstallFolderIndex" (the block number in libraryfolders.vdf) in the account's
    config/localconfig.vdf. A missing key means 0 (the main folder), as in Steam. When it cannot be
    read, the main Steam folder counts. Only that one value is taken from localconfig.vdf (it holds
    account data): never log the file."""
    result = DefaultLibrary(libs[0] if libs else None)
    account = user_data_folder(steam_root)
    if not account:
        result.problem = "no Steam account folder found"
        return result
    file = os.path.join(account, "config", "localconfig.vdf")
    index: int | None = None
    for attempt in range(tries):
        text = read_text(file)
        if text:
            m = re.search(r'"LastInstallFolderIndex"\s+"(\d+)"', text)
            if m:
                index = int(m.group(1))
            elif text.rstrip().endswith("}") and text.count("{") == text.count("}"):
                # A file Steam is just writing can be cut off: a missing key only counts in a
                # complete file
                index = 0
        if index is not None:
            break
        if attempt + 1 < tries:
            time.sleep(0.3)
    if index is None:
        result.problem = "localconfig.vdf of the Steam account not readable"
        return result
    result.index = index
    star = next((lib for lib in libs if lib.index == index), None)
    if star is None:
        result.problem = f"Steam's default library (index {index}) is not in libraryfolders.vdf"
        return result
    result.library = star
    result.from_star = True
    return result
