"""Drives: the file systems Steam libraries lie on, named by a letter as the protocol wants it.

Home Assistant and the protocol (PROTOCOL.md) know a drive by its letter ("F:"): in the list of
drives, in the drive of each game and in the target of an install. Linux has mount points instead,
so every file system that holds a Steam library gets a letter of its own here, kept in drives.json:
the first one found is C:, the next D:, and so on. A letter belongs to the file system (its UUID),
not to the place it is mounted at, so a USB disk keeps its letter when it comes back somewhere else,
and the sub-volumes of one Btrfs file system (/ and /home) are one drive, as they share their space.

drives.json also remembers which file system each library was last seen on. A library whose folder
is gone while another file system lies under its path now (the disk is not mounted) is "not there",
like an unplugged drive on Windows; its games then keep their last known state.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .util import GB, FileLock, read_text, write_atomic

LETTERS = "CDEFGHIJKLMNOPQRSTUVWXYZAB"


@dataclass(frozen=True)
class Mount:
    mountpoint: str
    fstype: str
    source: str
    # The mount options, e.g. "rw,nosuid,nodev,relatime" ('' when unknown)
    options: str = ""


def _unescape(text: str) -> str:
    # /proc/self/mountinfo writes blank, tab, newline and backslash as \040, \011, \012 and \134
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def read_mounts(path: str = "/proc/self/mountinfo") -> list[Mount]:
    """The mounted file systems, in the order they were mounted."""
    mounts: list[Mount] = []
    for line in (read_text(path) or "").splitlines():
        left, sep, right = line.partition(" - ")
        fields = left.split()
        tail = right.split()
        if not sep or len(fields) < 5 or len(tail) < 2:
            continue
        mounts.append(Mount(_unescape(fields[4]), tail[0], _unescape(tail[1]), fields[5] if len(fields) > 5 else ""))
    return mounts


def mount_of(path: str, mounts: list[Mount]) -> Mount | None:
    """The file system a path lies on: the mount with the longest mount point above it (the last
    one mounted there). The path does not have to exist."""
    real = os.path.realpath(path)
    best: Mount | None = None
    for m in mounts:
        mp = m.mountpoint.rstrip("/") or "/"
        if real == mp or real.startswith(mp.rstrip("/") + "/"):
            if best is None or len(mp) >= len(best.mountpoint.rstrip("/") or "/"):
                best = m
    return best


def _names_by_device(folder: str) -> dict[str, str]:
    """{device: name} of a folder of /dev/disk (by-uuid, by-partuuid, by-id); of several names of
    one device the first in the alphabet, so that it is the same one every time."""
    found: dict[str, str] = {}
    try:
        for name in sorted(os.listdir(folder), reverse=True):
            found[os.path.realpath(os.path.join(folder, name))] = name
    except OSError:
        pass
    return found


def drive_key(mount: Mount, disk_dir: str = "/dev/disk") -> str:
    """What makes a file system the same drive next time: its UUID; without one (rare) the UUID of
    its partition or the name of its device by hardware, which stay the same when the disk is
    plugged in again while /dev/sdX does not; else its kind and source (a network share, a FUSE
    mount)."""
    if mount.source.startswith("/"):  # a device (/dev/...); anything else has no name in disk_dir
        device = os.path.realpath(mount.source)
        for kind, folder in (("uuid", "by-uuid"), ("partuuid", "by-partuuid"), ("id", "by-id")):
            name = _names_by_device(os.path.join(disk_dir, folder)).get(device)
            if name:
                return f"{kind}:{name}"
    return f"{mount.fstype}:{mount.source}"


def normalize_letter(value: str | None) -> str:
    """A drive as the protocol names it, 'F:', from 'f', 'F' or 'f:'; '' for anything else."""
    text = (value or "").strip()
    if re.fullmatch(r"[A-Za-z]:?", text):
        return text[0].upper() + ":"
    return ""


def space_of(path: str) -> tuple[int, int] | None:
    """Free (for this user) and total bytes of the file system of a path, None when unreadable."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


# --- kind of disk ---------------------------------------------------------------------------------


def _base_disks(name: str, sys_block: str, seen: set[str] | None = None) -> list[str]:
    """The whole disks behind a block device: through device-mapper and RAID (slaves) and from a
    partition to its disk."""
    seen = seen if seen is not None else set()
    if name in seen:
        return []
    seen.add(name)
    node = os.path.join(sys_block, name)
    try:
        slaves = sorted(os.listdir(os.path.join(node, "slaves")))
    except OSError:
        slaves = []
    if slaves:
        disks: list[str] = []
        for s in slaves:
            for d in _base_disks(s, sys_block, seen):
                if d not in disks:
                    disks.append(d)
        return disks
    if os.path.exists(os.path.join(node, "partition")):
        parent = os.path.basename(os.path.dirname(os.path.realpath(node)))
        return _base_disks(parent, sys_block, seen) if parent and parent != name else []
    return [name] if os.path.exists(node) else []


def _disk_kind(disk: str, sys_block: str) -> tuple[str | None, str | None]:
    node = os.path.realpath(os.path.join(sys_block, disk))
    bus: str | None = None
    if "/usb" in node:
        bus = "usb"
    elif disk.startswith("nvme"):
        bus = "nvme"
    elif disk.startswith("mmcblk"):
        bus = "mmc"
    elif "/virtio" in node or disk.startswith("vd"):
        bus = "virtual"
    elif "/ata" in node:
        bus = "sata"
    elif disk.startswith("sd"):
        bus = "scsi"
    media: str | None = None
    rotational = (read_text(os.path.join(sys_block, disk, "queue", "rotational")) or "").strip()
    if rotational == "1":
        media = "hdd"
    elif rotational == "0":
        media = "ssd"
    if media is None and bus == "nvme":
        media = "ssd"
    return bus, media


def hardware_of(source: str, sys_block: str = "/sys/class/block") -> tuple[str | None, str | None]:
    """How the disk behind a device is connected ('usb', 'nvme', 'sata', ...) and whether it is an
    'ssd' or 'hdd', each None when unknown. A device over several disks gets a value only when all
    its disks agree."""
    if not source.startswith("/dev/"):
        return None, None
    disks = _base_disks(os.path.basename(os.path.realpath(source)), sys_block)
    if not disks:
        return None, None
    kinds = [_disk_kind(d, sys_block) for d in disks]
    buses = {k[0] for k in kinds}
    medias = {k[1] for k in kinds}
    return (buses.pop() if len(buses) == 1 else None), (medias.pop() if len(medias) == 1 else None)


# --- letters --------------------------------------------------------------------------------------


@dataclass
class LibraryDrive:
    letter: str  # 'C:', or '' when the drive has none (more than 26 drives)
    key: str | None  # the file system (drive_key), None when unknown
    drive_ready: bool  # the file system of the library is there
    ready: bool  # ... and its steamapps folder too
    mount: Mount | None  # where it is mounted now (None when not there)


class DriveMap:
    """The letters of the drives and the file system of each library, kept in drives.json."""

    def __init__(
        self,
        file: Path,
        mounts: Callable[[], list[Mount]] = read_mounts,
        key: Callable[[Mount], str] = drive_key,
    ) -> None:
        self.file = Path(file)
        self._read_mounts = mounts
        self._key = key
        self._mounts: list[Mount] = []
        self._data: dict[str, dict[str, str]] = {"letters": {}, "libraries": {}}
        # Why drives.json cannot be used ('' when it can, or is not there yet): then no letter is
        # given and nothing is written. Home Assistant may still know the letters from before, and
        # a map started anew would hand one of them to another drive, so that a game goes there.
        self.unreadable = ""
        self.refresh()

    def refresh(self) -> None:
        """Reads the mounts and drives.json again (another process may have added a letter)."""
        self._mounts = self._read_mounts()
        self._data = self._load()

    def _load(self) -> dict[str, dict[str, str]]:
        data: dict[str, dict[str, str]] = {"letters": {}, "libraries": {}}
        self.unreadable = ""
        if not os.path.lexists(self.file):
            return data  # the first run
        text = read_text(self.file)
        try:
            raw = json.loads(text) if text and text.strip() else None
        except ValueError:
            raw = None
        if not isinstance(raw, dict) or not all(isinstance(raw.get(part, {}), dict) for part in ("letters", "libraries")):
            self.unreadable = f"{self.file} cannot be read as the list of drive IDs; repair it, or delete it to give the drives new IDs"
            return data
        for part in ("letters", "libraries"):
            data[part] = {str(k): str(v) for k, v in raw.get(part, {}).items()}
        return data

    def _change(self, change: Callable[[dict[str, dict[str, str]]], None]) -> None:
        # Under a lock and from the file as it is now: the agent, a job and the report share it
        lock = FileLock(self.file.with_name(self.file.name + ".lock"))
        locked = lock.acquire(5)
        try:
            data = self._load()
            self._data = data
            if self.unreadable:
                return  # nothing is given, nothing is written over the file
            change(data)
            try:
                self.file.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(self.file, json.dumps(data, indent=2, sort_keys=True) + "\n")
            except OSError:
                pass  # kept in memory for this run; tried again with the next change
        finally:
            if locked:
                lock.release()

    def letter_of_key(self, key: str | None, assign: bool = True) -> str:
        if not key:
            return ""
        letter = self._data["letters"].get(key)
        if not letter and assign:

            def add(data: dict[str, dict[str, str]]) -> None:
                if key in data["letters"]:
                    return
                used = set(data["letters"].values())
                free = next((ch for ch in LETTERS if ch not in used), "")
                if free:
                    data["letters"][key] = free

            self._change(add)
            letter = self._data["letters"].get(key)
        return f"{letter}:" if letter else ""

    def key_of_letter(self, letter: str) -> str | None:
        want = normalize_letter(letter)[:1]
        return next((k for k, v in self._data["letters"].items() if want and v == want), None)

    def name_of_letter(self, letter: str) -> str:
        """A drive as a person reads it: the place it is mounted at. Linux has no drive letters, so
        the letter is only the drive's ID in the protocol and is never shown."""
        key = self.key_of_letter(letter)
        # One file system may be mounted at several places (the sub-volumes of Btrfs: /, /etc,
        # /var/home): the one a Steam library lies at, which is what the drives list sends as mount
        for path, known in sorted(self._data["libraries"].items()):
            there = self.mount_of(path) if known == key else None
            if there and self._key(there) == key:
                return there.mountpoint
        mount = self.mount_of_key(key)
        return mount.mountpoint if mount else "a drive that is not there"

    def letter_of_target(self, value: str | None) -> str:
        """The letter ('F:') of a target drive as a command or a hand start names it: its letter
        (Home Assistant sends that) or the place it is mounted at ('/mnt/games'); '' for anything
        else, and for a path no drive is mounted at."""
        text = (value or "").strip()
        if not text.startswith("/"):
            return normalize_letter(text)
        path = os.path.normpath(text)
        mount = next((m for m in self._mounts if os.path.normpath(m.mountpoint) == path), None)
        if mount is None:
            return ""
        # A drive the agent knows, or one that could take a library: no ID is spent on anything
        # else that happens to be mounted (/proc, a network share)
        key = self._key(mount)
        return self.letter_of_key(key, assign=False) or (self.letter_of_key(key) if not mount_problem(mount) else "")

    def mount_of(self, path: str) -> Mount | None:
        return mount_of(path, self._mounts)

    def mount_of_key(self, key: str | None) -> Mount | None:
        return next((m for m in self._mounts if key and self._key(m) == key), None)

    def mounts_of_letter(self, letter: str) -> list[str]:
        """Every place the drive with this letter is mounted at right now ([] when it is not there)."""
        key = self.key_of_letter(letter)
        return [m.mountpoint for m in self._mounts if key and self._key(m) == key]

    def key_of_mount(self, mount: Mount) -> str:
        return self._key(mount)

    def new_library_mounts(self, taken: set[str]) -> dict[str, Mount]:
        """The drives without a library (new_library_mounts), by their file system."""
        return new_library_mounts(self._mounts, self._key, taken)

    def new_library_mount(self, letter: str, taken: set[str]) -> Mount | None:
        """The mount a new library goes to on the drive with this letter, None when it can take none."""
        key = self.key_of_letter(letter)
        return self.new_library_mounts(taken).get(key) if key else None

    def letter_of_path(self, path: str) -> str:
        """The letter of the drive a path lies on right now ('' when it has none)."""
        mount = self.mount_of(path)
        return self.letter_of_key(self._key(mount)) if mount else ""

    def library(self, path: str) -> LibraryDrive:
        """The drive of a Steam library and whether it is there (see the top of this file)."""
        has_apps = os.path.isdir(os.path.join(path, "steamapps"))
        mount = self.mount_of(path)
        now = self._key(mount) if mount else None
        known = self._data["libraries"].get(path)
        if has_apps and now:
            if known != now:
                self._change(lambda data: data["libraries"].__setitem__(path, now))
            return LibraryDrive(self.letter_of_key(now), now, True, True, mount)
        if known and known != now:
            # Another file system lies under the path: the library's own one is not mounted
            return LibraryDrive(self.letter_of_key(known, assign=False), known, False, False, None)
        # The folder is gone on a drive that is there (or was never seen)
        return LibraryDrive(self.letter_of_key(now) if now else "", now, bool(now), False, mount)


# --- drives without a library (PROTOCOL.md "New library") -----------------------------------------

# The file systems a Steam library is added to: what Steam itself runs games from on Linux
NATIVE_FS = frozenset({"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs"})
# A drive without a library is offered only with this much free
NEW_LIBRARY_MIN_FREE = 10 * GB
NEW_LIBRARY_FOLDER = "SteamLibrary"
# Mount points that are part of the system, also when the user may write there
_SYSTEM_MOUNTS = ("/", "/tmp", "/var/tmp", "/home", "/var/home", "/var", "/root")
_SYSTEM_TREES = ("/boot", "/efi", "/sysroot", "/usr", "/etc", "/proc", "/sys", "/dev", "/var/lib", "/var/log", "/snap", "/nix", "/run/user")


def new_library_path(mount: Mount) -> str:
    return os.path.join(mount.mountpoint, NEW_LIBRARY_FOLDER)


def mount_problem(mount: Mount, access: Callable[[str, int], bool] = os.access) -> str:
    """Why the file system of a mount cannot take a new Steam library, or '': it must be a disk
    with a Linux file system, mounted to write and to run programs, at a place of the user's (not a
    part of the system), where the user may create a folder."""
    mp = mount.mountpoint.rstrip("/") or "/"
    options = mount.options.split(",")
    if not mount.source.startswith("/dev/"):
        return f"{mp} is not a disk ({mount.source})"
    if mount.fstype not in NATIVE_FS:
        return f"{mp} has the file system {mount.fstype} (wanted: {', '.join(sorted(NATIVE_FS))})"
    if "ro" in options:
        return f"{mp} is mounted read-only"
    if "noexec" in options:
        return f"{mp} is mounted noexec (games could not run there)"
    if mp in _SYSTEM_MOUNTS or any(mp == tree or mp.startswith(tree + "/") for tree in _SYSTEM_TREES):
        return f"{mp} is a part of the system"
    if not access(mp, os.W_OK | os.X_OK):
        return f"{mp} cannot be written by this user"
    return ""


def library_folder_problem(path: str) -> str:
    """Why a folder cannot become a new library, or '': it must not exist or be empty. An old
    library there (libraryfolder.vdf) is never taken over or overwritten. Only reads."""
    try:
        if os.path.islink(path):
            return f"{path} is a symbolic link"
        if not os.path.lexists(path):
            return ""
        if not os.path.isdir(path):
            return f"{path} is a file"
        if os.path.exists(os.path.join(path, "libraryfolder.vdf")):
            return f"{path} holds an old Steam library (libraryfolder.vdf)"
        if os.listdir(path):
            return f"{path} is not empty"
        return ""
    except OSError as err:
        return f"{path} cannot be read: {err}"


def new_library_mounts(mounts: list[Mount], key: Callable[[Mount], str], taken: set[str]) -> dict[str, Mount]:
    """The drives without a library a first install or a move may add one to: per file system
    (drive_key) the first mount that can take one (mount_problem, library_folder_problem). taken:
    the file systems Steam lists a library on (also one whose folder is gone)."""
    found: dict[str, Mount] = {}
    for m in mounts:
        if mount_problem(m):
            continue
        k = key(m)
        if not k or k in taken or k in found:
            continue
        if library_folder_problem(new_library_path(m)):
            continue
        found[k] = m
    return found


# --- test switch for the space check (PROTOCOL.md) ------------------------------------------------


def space_test_gb(test_file: Path, letter: str, mount: str = "") -> int | None:
    """The made-up free space in GB for a drive from space_test_free_gb.txt, or None: one value
    per line, '/mnt/games=20' for the drive mounted there (also by its ID, 'F:=20' or 'f=20'), a
    plain number for every drive not named."""
    text = read_text(test_file)
    if not text:
        return None
    want = normalize_letter(letter)
    everything: int | None = None
    for line in text.splitlines():
        entry = line.strip()
        if entry.isdigit():
            everything = int(entry)
            continue
        m = re.fullmatch(r"([A-Za-z]):?\s*=\s*(\d+)", entry)
        if m and want and m.group(1).upper() + ":" == want:
            return int(m.group(2))
        m = re.fullmatch(r"(/.*?)\s*=\s*(\d+)", entry)
        if m and mount and os.path.normpath(m.group(1)) == os.path.normpath(mount):
            return int(m.group(2))
    return everything


def free_bytes(test_file: Path, path: str, letter: str, mount: str = "") -> int | None:
    """The free bytes on the drive of a path, or the test value (space_test_gb)."""
    test = space_test_gb(test_file, letter, mount)
    if test is not None:
        return test * GB
    space = space_of(path)
    return space[0] if space else None
