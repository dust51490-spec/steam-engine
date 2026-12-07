"""A new Steam library on a drive without one (PROTOCOL.md "New library"), for a first install to
that drive and for a move there.

Steam has no interface for adding a library, so this writes what Steam's storage manager writes:
<mount point>/SteamLibrary/steamapps, a libraryfolder.vdf in the folder and one block more in both
libraryfolders.vdf. Only while the Steam client is closed. Both files are backed up first; when
Steam does not load the library after its start, or no longer lists one from before, the caller
puts them back (restore_config) and removes what was created (remove_folder).

The Linux counterpart of New-SteamLibrary and its helpers in windows/common/mqtt_publish.ps1.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import vdf
from .drives import library_folder_problem
from .util import read_new_lines, read_text, write_atomic

# Steam's line for each library it reads at its start, see loaded_pattern
LOAD_TIMEOUT = 90


class LibraryError(Exception):
    """The library was not added: the reason code for Home Assistant and an English text."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class NewLibrary:
    steam_root: str
    path: str
    content_id: str
    index: int
    # The library paths in libraryfolders.vdf before
    old_paths: list[str] = field(default_factory=list)
    # (file, backup) per libraryfolders.vdf; backup '' when there was no file
    files: list[tuple[str, str]] = field(default_factory=list)
    created_root: bool = False
    created_steamapps: bool = False
    created_marker: bool = False

    @property
    def steamapps(self) -> str:
        return os.path.join(self.path, "steamapps")

    def as_dict(self) -> dict[str, Any]:
        return {
            "steam_root": self.steam_root,
            "path": self.path,
            "content_id": self.content_id,
            "index": self.index,
            "old_paths": self.old_paths,
            "files": [list(f) for f in self.files],
            "created_root": self.created_root,
            "created_steamapps": self.created_steamapps,
            "created_marker": self.created_marker,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NewLibrary":
        return cls(
            steam_root=str(data["steam_root"]),
            path=str(data["path"]),
            content_id=str(data["content_id"]),
            index=int(data["index"]),
            old_paths=[str(p) for p in data.get("old_paths", [])],
            files=[(str(f[0]), str(f[1])) for f in data.get("files", [])],
            created_root=bool(data.get("created_root")),
            created_steamapps=bool(data.get("created_steamapps")),
            created_marker=bool(data.get("created_marker")),
        )


def config_files(steam_root: str) -> list[str]:
    """Both libraryfolders.vdf: config/ counts, Steam reads the copy in steamapps/ at its start."""
    return [os.path.join(steam_root, "config", "libraryfolders.vdf"), os.path.join(steam_root, "steamapps", "libraryfolders.vdf")]


def restore_pending_file(steam_root: str) -> str:
    """Written when the backups could not be put back: while it exists no new library is created
    and no backup is removed; deleted by hand after the backups are put back."""
    return os.path.join(steam_root, "config", "libraryfolders.vdf.restore_pending")


def _block_key(block: dict[str, Any]) -> tuple[int, str, str]:
    return int(block["index"]), os.path.normpath(str(block["path"] or "")), str(block["contentid"] or "")


def config_ok(text: str | None, old_blocks: list[dict[str, Any]], new: tuple[int, str, str]) -> bool:
    """True when the text is a well-formed libraryfolders.vdf that keeps every old block (same
    number, path and contentid) and has the new one as the only other block."""
    blocks = vdf.library_blocks(text)
    if blocks is None or len(blocks) != len(old_blocks) + 1:
        return False
    have = {_block_key(b) for b in blocks}
    return all(_block_key(b) in have for b in old_blocks) and (new[0], os.path.normpath(new[1]), new[2]) in have


def _vdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def new_config_text(text: str, index: int, path: str, content_id: str) -> str:
    """The libraryfolders.vdf text with one block more before the last brace, in Steam's layout."""
    nl = "\r\n" if "\r\n" in text else "\n"
    block = (
        nl.join(
            [
                f'\t"{index}"',
                "\t{",
                f'\t\t"path"\t\t"{_vdf_escape(path)}"',
                '\t\t"label"\t\t""',
                f'\t\t"contentid"\t\t"{content_id}"',
                '\t\t"totalsize"\t\t"0"',
                '\t\t"update_clean_bytes_tally"\t\t"0"',
                '\t\t"time_last_update_verified"\t\t"0"',
                '\t\t"apps"',
                "\t\t{",
                "\t\t}",
                "\t}",
            ]
        )
        + nl
    )
    last = text.rfind("}")
    line_start = text.rfind("\n", 0, max(0, last)) + 1
    if line_start <= 0 or text[line_start:last].strip():
        return text[:last] + nl + block + text[last:]
    return text[:line_start] + block + text[line_start:]


def create(
    steam_root: str,
    path: str,
    client_running: Callable[[], bool],
    taken_paths: list[str] | None = None,
    now: Callable[[], float] = time.time,
) -> NewLibrary:
    """Adds the Steam library at path (see the top of this file). Raises LibraryError:
    drive_not_suitable when nothing was tried (the client runs, the path is a library already, the
    folder is not empty or an old library), library_not_created for every failure after that (what
    was changed is put back; when that fails too, the restore-pending file names the backups)."""
    steam_root = os.path.normpath(steam_root)
    path = os.path.normpath(path)
    if client_running():
        raise LibraryError("drive_not_suitable", "the Steam client is running")
    pending = restore_pending_file(steam_root)
    if os.path.exists(pending):
        raise LibraryError("library_not_created", f"an earlier new library left libraryfolders.vdf unrestored, see {pending}")

    # The current state: both files, read once (Steam is closed, nobody writes them)
    files = config_files(steam_root)
    old: dict[tuple[int, str, str], dict[str, Any]] = {}
    source: str | None = None
    for file in files:
        if not os.path.exists(file):
            continue
        text = read_text(file)
        blocks = vdf.library_blocks(text)
        if blocks is None or text is None:
            raise LibraryError("library_not_created", f"{file} cannot be parsed")
        for b in blocks:
            old[_block_key(b)] = b
        if source is None:
            source = text
    if source is None:
        raise LibraryError("library_not_created", "no libraryfolders.vdf found")
    old_blocks = list(old.values())
    for known in [os.path.normpath(str(b["path"] or "")) for b in old_blocks] + [os.path.normpath(p) for p in (taken_paths or [])]:
        if known == path:
            raise LibraryError("drive_not_suitable", f"{path} is registered as a Steam library already")
    problem = library_folder_problem(path)
    if problem:
        raise LibraryError("drive_not_suitable", problem)
    if not os.path.isdir(os.path.dirname(path)):
        raise LibraryError("drive_not_suitable", f"{os.path.dirname(path)} is not there")

    # A new contentid: 1..2^63-1, none of the others
    ids = {str(b["contentid"]) for b in old_blocks}
    content_id = "0"
    while content_id == "0" or content_id in ids:
        content_id = str(secrets.randbits(63))
    index = max([int(b["index"]) for b in old_blocks] + [0]) + 1
    new_text = new_config_text(source, index, path, content_id)
    want = (index, path, content_id)
    if not config_ok(new_text, old_blocks, want):
        raise LibraryError("library_not_created", "the new libraryfolders.vdf did not pass the check, nothing changed")

    lib = NewLibrary(steam_root, path, content_id, index, old_paths=sorted({os.path.normpath(str(b["path"])) for b in old_blocks if b["path"]}))
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now()))
    try:
        for file in files:
            backup = ""
            if os.path.exists(file):
                backup = f"{file}.bak_{stamp}"
                shutil.copy2(file, backup)
            lib.files.append((file, backup))
        if not os.path.isdir(path):
            os.mkdir(path)
            lib.created_root = True
        os.mkdir(lib.steamapps)
        lib.created_steamapps = True
        marker = "\n".join(['"libraryfolder"', "{", f'\t"contentid"\t\t"{content_id}"', '\t"label"\t\t""', "}"]) + "\n"
        write_atomic(os.path.join(path, "libraryfolder.vdf"), marker)
        lib.created_marker = True
        for file in files:
            if not os.path.isdir(os.path.dirname(file)):
                continue
            write_atomic(file, new_text)
            # Read back: what Steam will read
            back = read_text(file)
            if back != new_text or not config_ok(back, old_blocks, want):
                raise OSError(f"{file} differs after writing")
    except OSError as err:
        restored = restore_config(lib)
        removed = remove_folder(lib)
        message = f"new library {path} not created: {err}"
        if not restored:
            message += "; libraryfolders.vdf NOT restored, backups: " + ", ".join(b for _f, b in lib.files if b)
            set_restore_pending(lib, str(err))
        if not removed:
            message += f"; {path} not fully removed"
        raise LibraryError("library_not_created", message) from None
    return lib


def restore_config(lib: NewLibrary) -> bool:
    """Puts both libraryfolders.vdf back as they were before create (a file that was not there is
    removed again). True when every file is back. Only while the Steam client is closed."""
    fine = True
    for file, backup in lib.files:
        try:
            if backup:
                data = open(backup, "rb").read()  # noqa: SIM115
                write_atomic(file, data)
            elif os.path.exists(file):
                os.unlink(file)
        except OSError:
            fine = False
    return fine


def set_restore_pending(lib: NewLibrary, why: str) -> None:
    try:
        body = {"reason": why, "library": lib.path, "restore": [{"file": f, "backup": b} for f, b in lib.files if b]}
        write_atomic(restore_pending_file(lib.steam_root), json.dumps(body, indent=2) + "\n")
    except OSError:
        pass


def remove_folder(lib: NewLibrary) -> bool:
    """Removes what create made in the library folder: its libraryfolder.vdf, then folders that
    are empty (Steam may have added some), the library folder only when create made it. Files
    Steam put there stay. True when nothing of it is left."""
    try:
        if lib.created_marker:
            marker = os.path.join(lib.path, "libraryfolder.vdf")
            if os.path.exists(marker):
                os.unlink(marker)
        if lib.created_steamapps and os.path.isdir(lib.steamapps):
            # Deepest first; a folder with a file in it stays, and so do its parents
            for root, _dirs, _files in os.walk(lib.steamapps, topdown=False):
                if not os.path.islink(root) and not os.listdir(root):
                    os.rmdir(root)
        if lib.created_root and os.path.isdir(lib.path) and not os.listdir(lib.path):
            os.rmdir(lib.path)
    except OSError:
        return False
    if lib.created_root:
        return not os.path.exists(lib.path)
    return not os.path.exists(lib.steamapps)


def remove_old_backups(lib: NewLibrary) -> None:
    """Once Steam has taken the new library: the backups of earlier new libraries go, those of
    this one stay. Nothing is removed while a restore is pending."""
    if os.path.exists(restore_pending_file(lib.steam_root)):
        return
    keep = {b for _f, b in lib.files if b}
    for file, _backup in lib.files:
        folder, name = os.path.split(file)
        try:
            for entry in os.listdir(folder):
                full = os.path.join(folder, entry)
                if re.fullmatch(re.escape(name) + r"\.bak_\d{8}_\d{6}", entry) and full not in keep:
                    os.unlink(full)
        except OSError:
            pass


def loaded_pattern(steamapps: str) -> "re.Pattern[str]":
    """Steam's content_log.txt line for a library it read at its start, e.g.
    Loaded 0 apps from install folder "/mnt/games/SteamLibrary/steamapps\\appmanifest_*.acf"."""
    return re.compile(r'Loaded \d+ apps from install folder "' + re.escape(os.path.normpath(steamapps)) + r'[\\/]')


def wait_loaded(content_log: str, steamapps: str, offset: int, timeout: float, tick: Callable[[], None] | None = None, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Waits up to timeout seconds for Steam's line that it loaded the library (read from offset)."""
    pattern = loaded_pattern(steamapps)
    # Counted in steps of a second (not by the clock: the tests do not sleep)
    for step in range(int(timeout) + 1):
        lines, offset = read_new_lines(content_log, offset)
        if any(pattern.search(line) for line in lines):
            return True
        if step < int(timeout):
            if tick:
                tick()
            sleep(1)
    return False


def lost_libraries(steam_root: str, old_paths: list[str], tries: int = 5, pause: float = 1.0) -> list[str] | None:
    """The libraries from before that config/libraryfolders.vdf no longer lists (Steam resets all
    libraries to its main folder when it cannot read the file). None when the file cannot be read."""
    file = config_files(steam_root)[0]
    for attempt in range(tries):
        blocks = vdf.library_blocks(read_text(file))
        if blocks is not None:
            have = {os.path.normpath(str(b["path"])) for b in blocks if b["path"]}
            return [p for p in old_paths if os.path.normpath(p) not in have]
        if attempt + 1 < tries:
            time.sleep(pause)
    return None


def listed(steam_root: str, path: str) -> bool:
    """True when config/libraryfolders.vdf lists the library at path."""
    blocks = vdf.library_blocks(read_text(config_files(steam_root)[0]))
    return blocks is not None and any(b["path"] and os.path.normpath(str(b["path"])) == os.path.normpath(path) for b in blocks)
