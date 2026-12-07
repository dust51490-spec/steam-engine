"""Moves an installed game to the Steam library on another drive. Started by the agent (command
move:<appid>@<letter>); progress and result go to Home Assistant on steam/move (PROTOCOL.md "Move").

The game is copied to a staging folder in the target library while Steam runs. Then the Steam
client is closed, what changed is copied again and compared, the game takes its place (the switch)
and the client is started: only once Steam shows the game installed in the target, the source is
deleted. A failure before that takes everything back. From the switch on a journal
(move_pending_<appid>_<time>.json) says what was done, so a move cut off there is finished or taken
back by the next move, or by "move --recover", which the agent starts when it finds a journal.

The Linux counterpart of windows/jobs/move.ps1; the messages are the same. What is different here:
the Proton folder of a Windows game (steamapps/compatdata/<appid>, with saves that are not in the
Steam Cloud) moves along with the game, and symbolic links inside the folders are copied as links.
"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import context, drives, mqtt, newlib, steam, vdf
from .install import space_reserve
from .uninstall import remove_folder
from .util import GB, Log, file_size, read_text, utc_iso, write_atomic

JOB_LOCK_WAIT_SEC = 180
RUNNING_EVERY_SEC = 5
WATCH_EVERY_SEC = 2
LOAD_TIMEOUT = 180
ACCEPT_TIMEOUT = 90
ACCEPT_STABLE_SEC = 5
# StateFlags a game is moved with: installed, or installed with an update Steam put off
MOVABLE_FLAGS = (steam.FULLY_INSTALLED, steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
COPY_CHUNK = 4 * 1024 * 1024
_JOURNAL = re.compile(r"move_pending_(\d+)_(\d{14})\.json")


class Stop(Exception):
    """An expected end of the move: the reason code and an English text for Home Assistant."""

    def __init__(self, code: str, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.extra = extra


class CopyError(Exception):
    pass


# --- copying --------------------------------------------------------------------------------------


def staging_name(app_id: str) -> str:
    return f".se-move-{app_id}"


# A staging folder of any move: in a library, or on the root of a drive (staging_folders)
_STAGING = re.compile(r"\.se-move-\d+(-workshop|-compatdata)?")


def tree_stats(path: str) -> tuple[int, int, int]:
    """Files, their bytes and symbolic links of a folder (links are not followed)."""
    files = size = links = 0
    for root, dirs, names in os.walk(path):
        for name in list(dirs):
            if os.path.islink(os.path.join(root, name)):
                links += 1
        for name in names:
            st = os.lstat(os.path.join(root, name))
            if stat.S_ISLNK(st.st_mode):
                links += 1
            elif stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
    return files, size, links


def tree_size(path: str) -> int:
    try:
        return tree_stats(path)[1] if os.path.isdir(path) else 0
    except OSError:
        return 0


def _same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return stat.S_ISREG(b.st_mode) and a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns


def _copy_times(src: os.stat_result, dst: str, link: bool = False) -> None:
    if not link:
        os.chmod(dst, stat.S_IMODE(src.st_mode))
    os.utime(dst, ns=(src.st_atime_ns, src.st_mtime_ns), follow_symlinks=not link)


def _inside(path: str, folder: str) -> bool:
    return (path.rstrip("/") + "/").startswith(folder.rstrip("/") + "/")


def link_after_move(link: str, to: str, source_root: str, moving: tuple[str, ...]) -> str:
    """What a symbolic link must say in the copy so that it names the same place once the folders
    have moved, by where it points to (the link itself is not followed, only its text is read):
    - a relative link that stays in its folder, or leads into another folder that moves along (the
      game, its workshop content and its Proton folder keep their places to each other): as it is;
    - a link by its full path to a place that does not move: as it is;
    - a relative link that climbs out of the folders that move with ".." (to another game, to a
      Proton install): the full path of that place, as the same relative link would name another
      place, or none, from the new library. One that leaves them through another link on its way
      stays as it is: that link is copied too and leads to the same place from the copy;
    - a link by its full path into a folder that moves would name the deleted source: CopyError."""
    roots = (source_root, *moving)

    def within(path: str) -> bool:
        return any(_inside(path, root) for root in roots)

    if os.path.isabs(to):
        if within(os.path.normpath(to)) or within(os.path.realpath(to)):
            raise CopyError(f"{link} is a link to {to} inside a folder that moves")
        return to
    # The way the system walks the text: a link on the way is followed where it stands, ".." then
    # goes up from where that link led, not from where it lies (the last name is not followed)
    place = os.path.realpath(os.path.dirname(link))
    names = [name for name in to.split("/") if name not in ("", ".")]
    climbed_out = False
    for index, name in enumerate(names):
        if name == "..":
            inside_before = within(place)
            place = os.path.dirname(place) or "/"
            climbed_out = climbed_out or (inside_before and not within(place))
        else:
            place = os.path.join(place, name)
            if index + 1 < len(names) and os.path.islink(place):
                place = os.path.realpath(place)
    return place if climbed_out and not within(place) else to


def mirror(src: str, dst: str, copied: Callable[[int], None], check: Callable[[], None], source_root: str = "", moving: tuple[str, ...] = ()) -> None:
    """Makes dst the same as src: new and changed files are copied (size or time differs), what
    src no longer has is deleted. Symbolic links are copied as links, never followed, and say what
    link_after_move gives (moving: the other folders that move along); one that points into a
    folder that moves by its full path stops the copy, and so does anything that is neither file,
    folder nor link. copied(bytes) is called as the copy goes on (also for files that are there
    already), check() now and then: it raises to stop the copy. Raises CopyError."""
    source_root = source_root or os.path.realpath(src)
    try:
        os.makedirs(dst, exist_ok=True)
        with os.scandir(src) as it:
            entries = sorted(it, key=lambda e: e.name)
        names = {e.name for e in entries}
        for name in os.listdir(dst):
            if name not in names:
                left = remove_folder(os.path.join(dst, name), retry_sec=0)
                if left:
                    raise CopyError(f"{os.path.join(dst, name)} not deleted: {left}")
        for entry in entries:
            check()
            target = os.path.join(dst, entry.name)
            st = entry.stat(follow_symlinks=False)
            try:
                have: os.stat_result | None = os.lstat(target)
            except FileNotFoundError:
                have = None
            if stat.S_ISLNK(st.st_mode):
                to = link_after_move(entry.path, os.readlink(entry.path), source_root, moving)
                if have is not None and not (stat.S_ISLNK(have.st_mode) and os.readlink(target) == to):
                    remove_folder(target, retry_sec=0)
                    have = None
                if have is None:
                    os.symlink(to, target)
                try:
                    _copy_times(st, target, link=True)
                except (OSError, NotImplementedError):
                    pass
            elif stat.S_ISDIR(st.st_mode):
                if have is not None and not stat.S_ISDIR(have.st_mode):
                    remove_folder(target, retry_sec=0)
                mirror(entry.path, target, copied, check, source_root, moving)
                _copy_times(st, target)
            elif stat.S_ISREG(st.st_mode):
                if have is not None and _same_file(st, have):
                    copied(st.st_size)
                    continue
                if have is not None:
                    remove_folder(target, retry_sec=0)
                with open(entry.path, "rb") as fin, open(target, "wb") as fout:
                    while True:
                        chunk = fin.read(COPY_CHUNK)
                        if not chunk:
                            break
                        fout.write(chunk)
                        copied(len(chunk))
                        check()
                _copy_times(st, target)
            else:
                raise CopyError(f"{entry.path} is neither a file, a folder nor a link")
    except OSError as err:
        raise CopyError(str(err)) from None


# --- the parts of a game --------------------------------------------------------------------------


@dataclass
class Part:
    """One folder that moves: where it is, where it is copied to and where it ends up."""

    kind: str  # game, workshop, compat
    source: str
    staging: str
    final: str


def part_folders(steamapps: str, app_id: str, install_dir: str) -> dict[str, str]:
    return {
        "game": os.path.join(steamapps, "common", install_dir),
        "workshop": os.path.join(steamapps, "workshop", "content", app_id),
        "compat": os.path.join(steamapps, "compatdata", app_id),
    }


def staging_folders(steamapps: str, app_id: str, new_library_mount: str = "") -> dict[str, str]:
    """The staging folders in a library; for a drive without a library on its root, as the new
    library folder must be empty when it is added."""
    name = staging_name(app_id)
    if new_library_mount:
        return {"game": os.path.join(new_library_mount, name), "workshop": os.path.join(new_library_mount, name + "-workshop"), "compat": os.path.join(new_library_mount, name + "-compatdata")}
    return {
        "game": os.path.join(steamapps, "common", name),
        "workshop": os.path.join(steamapps, "workshop", "content", name),
        "compat": os.path.join(steamapps, "compatdata", name),
    }


def workshop_manifest(steamapps: str, app_id: str) -> str:
    return os.path.join(steamapps, "workshop", f"appworkshop_{app_id}.acf")


def journals(state: Path) -> list[Path]:
    try:
        return sorted(p for p in state.iterdir() if _JOURNAL.fullmatch(p.name))
    except OSError:
        return []


def switch_journal_of(state: Path, app_id: str = "") -> Path | None:
    """A journal in phase switch (of this game, or of any): a move that is neither finished nor
    taken back yet."""
    for path in journals(state):
        try:
            data = json.loads(read_text(path) or "")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            # Not readable: it may be one in phase switch, so it counts for the game its name says
            # (as uninstall.ps1)
            m = _JOURNAL.fullmatch(path.name)
            if app_id and m and m.group(1) == app_id:
                return path
            continue
        if data.get("phase") == "switch" and (not app_id or str(data.get("appid")) == app_id):
            return path
    return None


# --- the job --------------------------------------------------------------------------------------


class MoveJob:
    def __init__(self, ctx: context.Context, log: Log, app_id: str, drive: str) -> None:
        self.ctx = ctx
        self.log = log
        self.app_id = app_id
        # The target's ID (a letter, as Home Assistant sends it); a hand start may name the place
        # the drive is mounted at
        self.drive = ctx.drives.letter_of_target(drive)
        self.started = utc_iso()
        self.name: str | None = None
        self.source_letter: str | None = None
        self.sleep: Callable[[float], None] = time.sleep
        self.final_file = ctx.file("move_final.json")
        self.lock_file = ctx.file("move.lock")
        self._last_running = 0.0
        self._total = 0
        self._copied = 0
        self._phase = "copy"
        self.steam_stopped = False

    # --- messages ---------------------------------------------------------------------------------

    def body(self, state: str, extra: dict[str, Any], started: str = "", app_id: str = "", name: str | None = None, source: str | None = None, drive: str | None = None) -> dict[str, Any]:
        return {
            "state": state,
            "started": started or self.started,
            "appid": app_id or self.app_id,
            "name": name if app_id else self.name,
            "from": source if app_id else self.source_letter,
            "drive": drive if app_id else (self.drive or None),
            "updated": utc_iso(),
            **extra,
        }

    def running(self, phase: str = "", force: bool = False) -> None:
        """The progress, about every 5 s (not retained)."""
        if phase:
            self._phase = phase
        now = time.monotonic()
        if not force and now - self._last_running < RUNNING_EVERY_SEC:
            return
        self._last_running = now
        if self._phase in ("copy", "sync"):
            percent = min(99, int(self._copied * 100 / self._total)) if self._total else 0
        else:
            percent = 100
        copied = self._total if percent == 100 else min(self._copied, self._total)
        extra = {"phase": self._phase, "percent": percent, "copied_gb": round(copied / GB, 1), "total_gb": round(self._total / GB, 1)}
        try:
            self.ctx.publish("move", self.ctx.names.move, json.dumps(self.body("running", extra)))
        except mqtt.MqttError:
            pass

    def meanwhile(self, work: Callable[[], Any], phase: str = "") -> Any:
        """Runs work that can take long without a word (deleting or comparing folders) and keeps
        sending the progress meanwhile: Home Assistant counts a move as ended after 5 minutes of
        silence (PROTOCOL.md "Move")."""
        result: list[Any] = []
        failure: list[BaseException] = []

        def do() -> None:
            try:
                result.append(work())
            except BaseException as err:  # noqa: BLE001 - raised again below, in the job's thread
                failure.append(err)

        thread = threading.Thread(target=do, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(1)
            if thread.is_alive():
                self.running(phase)
        if failure:
            raise failure[0]
        return result[0]

    def end(self, body: dict[str, Any]) -> None:
        """An end state (retained), tried for about a minute like an install's; kept in
        move_final.json when the broker does not take it, for the next move or report to send."""
        text = json.dumps(body)
        problem = ""
        for pause in (0, 5, 15, 30):
            if pause:
                self.sleep(pause)
            try:
                self.ctx.publish("move", self.ctx.names.move, text, retain=True)
                return
            except mqtt.MqttError as err:
                problem = str(err)
        try:
            write_atomic(self.final_file, json.dumps({**body, "late": True}))
            self.log(f"End state not sent ({problem}), kept in {self.final_file}.")
        except OSError as err:
            self.log(f"Warning: end state neither sent nor kept: {err}")

    def end_ok(self, library: str, new_library: bool, source_path: str, left: str, **who: Any) -> None:
        def free(path: str) -> float | None:
            space = drives.space_of(path)
            return round(space[0] / GB, 1) if space else None

        extra = {
            "reason_code": None,
            "library": library,
            "new_library": new_library,
            "source_free_gb": free(source_path),
            "target_free_gb": free(library),
            "warning": "source_not_deleted" if left else None,
            "reason": f"the old folder is partly left: {left}" if left else None,
        }
        self.end(self.body("ok", extra, **who))

    def end_error(self, code: str, reason: str, extra: dict[str, Any] | None = None, **who: Any) -> None:
        self.end(self.body("error", {"reason_code": code, "reason": reason, "warning": None, **(extra or {})}, **who))


def send_pending_final(ctx: context.Context, log: Log) -> None:
    """Sends the end state a move could not send (move_final.json); the file stays until sent."""
    file = ctx.file("move_final.json")
    text = read_text(file)
    if not text:
        return
    try:
        ctx.publish("move", ctx.names.move, text.strip(), retain=True)
        file.unlink()
        log("End state of the last move sent late.")
    except (mqtt.MqttError, OSError) as err:
        log(f"Warning: end state of the last move not sent: {err}")


class _Run(MoveJob):
    """The steps of a move (MoveJob holds the messages)."""

    # --- helpers ----------------------------------------------------------------------------------

    def stop_client(self) -> bool:
        if not self.ctx.client.running():
            return True
        self.steam_stopped = True
        self.log("Stopping the Steam client.")
        if self.ctx.client.stop(90) or self.ctx.client.wait_exit(60):
            self.sleep(3)
            return True
        return False

    def start_client(self) -> None:
        try:
            if self.ctx.client.start(wait_exit=60):
                self.log("Steam client started.")
            self.steam_stopped = False
        except OSError as err:
            self.log(f"Warning: the Steam client could not be started: {err}")

    def running_reason(self, game_dir: str) -> str:
        if self.app_id in steam.running_apps():
            return f"Steam runs the game (appid={self.app_id})"
        procs = steam.folder_processes(game_dir) if os.path.isdir(game_dir) else []
        return f"{procs[0].name} (PID {procs[0].pid}) runs from {game_dir}" if procs else ""

    def own_folder(self, steamapps: str, install_dir: str) -> None:
        other = steam.shared_install_dir(steamapps, self.app_id, install_dir)
        if other and other[2]:
            raise Stop("steam_busy", other[2])
        if other:
            raise Stop("shared_folder", f"appid={other[0]} ({other[1]}) has the same install folder {install_dir}")

    def clear_old_staging(self, libs: list[steam.Library], roots: list[str], keep: list[str]) -> None:
        """Deletes staging folders other moves left behind; this move's own stay (mirrored again).
        roots: the mount points of the drives without a library, where a move to a new library
        stages its copy. The mount point of every library is looked at too: a move cut off during
        its copy may have left one there before an install made the library."""
        folders: list[str] = []
        for lib in libs:
            if lib.ready:
                folders += [os.path.join(lib.steamapps, "common"), os.path.join(lib.steamapps, "workshop", "content"), os.path.join(lib.steamapps, "compatdata")]
                mount = self.ctx.drives.mount_of(lib.path)
                if mount and mount.mountpoint not in roots:
                    roots = [*roots, mount.mountpoint]
        for folder in folders + roots:
            try:
                names = os.listdir(folder)
            except OSError:
                continue
            for name in names:
                path = os.path.join(folder, name)
                # Only what a move names its staging folders, and only a real folder
                if not _STAGING.fullmatch(name) or path in keep or os.path.islink(path) or not os.path.isdir(path):
                    continue
                left = remove_folder(path, retry_sec=0)
                if left:
                    raise Stop("unexpected_folder", f"the old staging folder {path} cannot be removed: {left}")
                self.log(f"Old staging folder removed: {path}.")

    def delete_source(self, journal: dict[str, Any]) -> str:
        """Step 5: deletes what is left of the game in the source library. Returns what stays ('')."""
        apps = os.path.join(journal["source_library"], "steamapps")
        if not os.path.isdir(apps):
            return f"the source library {journal['source_library']} is not there"
        if os.path.exists(os.path.join(apps, f"appmanifest_{journal['appid']}.acf")):
            return ""  # installed there again: nothing is deleted
        folders = part_folders(apps, str(journal["appid"]), journal["installdir"])
        left: list[str] = []
        game_dir = folders["game"]
        other = steam.shared_install_dir(apps, str(journal["appid"]), journal["installdir"])
        if other and other[2]:
            left.append(f"{game_dir} ({other[2]})")
        elif other:
            self.log(f"{game_dir} stays: it is the install folder of appid={other[0]} now.")
        elif os.path.isdir(game_dir) and steam.folder_processes(game_dir):
            left.append(f"{game_dir} (a program runs from it)")
        else:
            problem = remove_folder(game_dir)
            if problem:
                left.append(f"{game_dir} ({problem})")
        for path in (folders["workshop"], folders["compat"], os.path.join(apps, "shadercache", str(journal["appid"]))):
            problem = remove_folder(path, retry_sec=0)
            if problem:
                left.append(f"{path} ({problem})")
        try:
            os.unlink(workshop_manifest(apps, str(journal["appid"])))
        except FileNotFoundError:
            pass
        except OSError as err:
            left.append(str(err))
        return "; ".join(left)

    @staticmethod
    def save_journal(path: Path, journal: dict[str, Any]) -> None:
        write_atomic(path, json.dumps(journal, indent=2) + "\n")

    def delete_copy(self, journal: dict[str, Any]) -> str:
        """Deletes this move's copies and manifests at the target. Returns what stays ('')."""
        left: list[str] = []
        apps = os.path.join(journal["target_library"], "steamapps")
        for path in (os.path.join(apps, f"appmanifest_{journal['appid']}.acf"), workshop_manifest(apps, str(journal["appid"]))):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            except OSError as err:
                left.append(str(err))
        for part in journal["parts"]:
            for path in (part["final"], part["staging"]):
                problem = remove_folder(path, retry_sec=0)
                if problem:
                    left.append(f"{path} ({problem})")
        return "; ".join(left)

    def write_source_manifest(self, journal: dict[str, Any]) -> None:
        apps = os.path.join(journal["source_library"], "steamapps")
        write_atomic(os.path.join(apps, f"appmanifest_{journal['appid']}.acf"), journal["manifest"])
        if journal.get("workshop_manifest"):
            write_atomic(workshop_manifest(apps, str(journal["appid"])), journal["workshop_manifest"])

    def game_accepted(self, target_manifest: str, timeout: float) -> bool:
        """The target manifest shows the game installed (StateFlags 4 or 6) for 5 s."""
        fine = 0
        for _step in range(int(timeout)):
            fine = fine + 1 if vdf.file_number(target_manifest, "StateFlags") in MOVABLE_FLAGS else 0
            if fine > ACCEPT_STABLE_SEC:
                return True
            self.running()
            self.sleep(1)
        return False

    # --- journals of earlier moves ----------------------------------------------------------------

    def recover(self) -> None:
        """Deals with the journals of moves that were cut off (see PROTOCOL.md "Journal")."""
        for path in journals(self.ctx.state):
            try:
                journal = json.loads(read_text(path) or "")
                self.recover_one(path, journal)
            except (ValueError, KeyError, TypeError, OSError) as err:
                self.log(f"Warning: journal {path.name} not dealt with: {err}")

    def follow_drives(self, path: Path, journal: dict[str, Any]) -> None:
        """A drive that is mounted at another place than when the move was cut off (a USB disk
        that came back as .../LABEL1): the journal's paths on it are put to where it is now, found
        by the drive's ID. Otherwise the journal would wait for the old place for ever, and keep
        moves and an uninstall of its game from running."""
        changed = False
        for letter_key, mount_key, library_key, part_keys in (
            ("from", "source_mount", "source_library", ("source",)),
            ("drive", "target_mount", "target_library", ("staging", "final")),
        ):
            old, letter = journal.get(mount_key), journal.get(letter_key)
            if not isinstance(old, str) or not old.startswith("/") or not letter:
                continue  # a journal from before these were noted
            now = self.ctx.drives.mounts_of_letter(str(letter))
            if not now or old in now:
                continue  # not there right now, or where it was
            if len(now) != 1:
                self.log(f"Journal {path.name}: the drive that was at {old} is mounted at several places now ({', '.join(now)}), its paths stay as they are.")
                continue
            new = now[0]

            def moved(value: Any, old: str = old, new: str = new) -> Any:
                if not isinstance(value, str) or not _inside(value, old):
                    return value
                return os.path.normpath(os.path.join(new, os.path.relpath(value, old)))

            journal[library_key] = moved(journal[library_key])
            for part in journal["parts"]:
                for key in part_keys:
                    part[key] = moved(part[key])
            if letter_key == "drive" and isinstance(journal.get("new_library"), dict):
                journal["new_library"]["path"] = moved(journal["new_library"].get("path"))
            journal[mount_key] = new
            changed = True
            self.log(f"Journal {path.name}: the drive that was at {old} is at {new} now, the journal follows it.")
        if changed:
            self.save_journal(path, journal)

    def target_there(self, journal: dict[str, Any]) -> bool:
        """The target drive of a journal is there: its library's steamapps folder, or for a new
        library that is gone again the place the drive was mounted at. Without the drive nothing at
        the target can be deleted, and a journal dropped then would leave the copy and its manifest
        on it: Steam would show the game twice once the drive is back. Another drive that is mounted
        where the target was does not count: nothing on it is this move's."""
        letter = journal.get("drive")
        if letter and isinstance(journal.get("target_mount"), str):  # not a journal from before these were noted
            at = self.ctx.drives.mount_of(journal["target_library"])
            if at is None or at.mountpoint not in self.ctx.drives.mounts_of_letter(str(letter)):
                return False
        if os.path.isdir(os.path.join(journal["target_library"], "steamapps")):
            return True
        if not journal.get("new_library"):
            return False
        there = self.ctx.drives.mount_of(journal["target_library"])
        return there is not None and os.path.normpath(there.mountpoint) == os.path.dirname(os.path.normpath(journal["target_library"]))

    def recover_one(self, path: Path, journal: dict[str, Any]) -> None:
        app_id = str(journal["appid"])
        # What is deleted is found by these two: never with a value that leads out of the game's
        # own folders (the journal is the job's own file, but a file all the same)
        if not app_id.isdigit() or not vdf.plain_folder_name(journal["installdir"]):
            raise ValueError(f"app ID or install folder not valid ({app_id[:20]!r}, {str(journal['installdir'])[:60]!r})")
        who = {"started": journal["started"], "app_id": app_id, "name": journal.get("name"), "source": journal.get("from"), "drive": journal.get("drive")}
        self.follow_drives(path, journal)
        src_apps = os.path.join(journal["source_library"], "steamapps")
        dst_apps = os.path.join(journal["target_library"], "steamapps")
        src_manifest = os.path.join(src_apps, f"appmanifest_{app_id}.acf")
        dst_manifest = os.path.join(dst_apps, f"appmanifest_{app_id}.acf")
        game_final = next(p["final"] for p in journal["parts"] if p["kind"] == "game")
        phase = journal.get("phase")
        if not os.path.isdir(src_apps):
            self.log(f"Journal {path.name}: the source library {journal['source_library']} is not there, tried again later.")
            return
        if phase == "cleanup":
            left = self.delete_source(journal)
            if left:
                self.log(f"Journal {path.name}: still left in the source: {left}.")
            else:
                path.unlink()
                self.log(f"Journal {path.name}: the rest of appid={app_id} in the source library is deleted.")
            return
        if phase == "undo":
            if os.path.exists(dst_manifest) and not os.path.exists(src_manifest):
                self.log(f"Journal {path.name}: appid={app_id} is installed in the target since, nothing deleted.")
                path.unlink()
                return
            left = self.delete_copy(journal) if self.target_there(journal) else "the target drive is not there"
            if not left and journal.get("new_library") and not newlib.listed(self.ctx.steam_root, journal["target_library"]):
                # A new library whose folder had to wait for its drive
                newlib.remove_folder(newlib.NewLibrary.from_dict(journal["new_library"]))
            if left:
                self.log(f"Journal {path.name}: still left at the target: {left}.")
            else:
                path.unlink()
                self.log(f"Journal {path.name}: the copy of appid={app_id} at the target is deleted.")
            return
        if phase != "switch":
            raise ValueError(f"unknown phase {phase}")
        if os.path.exists(newlib.restore_pending_file(self.ctx.steam_root)):
            self.log(f"Journal {path.name}: waiting until libraryfolders.vdf is put back by hand ({newlib.restore_pending_file(self.ctx.steam_root)}).")
            return
        has_src = os.path.exists(src_manifest)
        has_dst = os.path.exists(dst_manifest)
        if has_dst and os.path.isdir(game_final) and not has_src and newlib.listed(self.ctx.steam_root, journal["target_library"]):
            journal["phase"] = "cleanup"
            self.save_journal(path, journal)
            left = self.delete_source(journal)
            if not left:
                path.unlink()
            self.log(f"Journal {path.name}: appid={app_id} counts as moved to {journal['target_library']}{f'; left in the source: {left}' if left else ''}.")
            self.end_ok(journal["target_library"], bool(journal.get("new_library")), journal["source_library"], left, **who)
            return
        if not has_src and not has_dst:
            if not os.path.isdir(dst_apps):
                self.log(f"Journal {path.name}: the target library {journal['target_library']} is not there, tried again later.")
                return
            # Uninstalled in the Steam client meanwhile: nothing is written back, no folder deleted
            folders = [p for p in (game_final, part_folders(src_apps, app_id, journal["installdir"])["game"]) if os.path.isdir(p)]
            old_left = part_folders(src_apps, app_id, journal["installdir"])["game"] in folders
            path.unlink()
            self.log(f"Journal {path.name}: appid={app_id} was uninstalled meanwhile; folders left: {', '.join(folders) or 'none'}.")
            extra = {"warning": "source_not_deleted" if old_left else None}
            self.end_error("not_installed", f"the game was uninstalled during the move; folders left: {', '.join(folders) or 'none'}", extra, **who)
            return
        # Taken back: the Steam client must not see the game in the target meanwhile
        stopped_here = False
        if has_dst and self.ctx.client.running():
            if steam.running_app_id():
                self.log(f"Journal {path.name}: a game runs, the move is taken back later.")
                return
            stopped_here = True
            if not self.stop_client():
                self.log(f"Journal {path.name}: the Steam client did not exit, the move is taken back later.")
                self.start_client()
                return
        try:
            if not has_src:
                self.write_source_manifest(journal)
            journal["phase"] = "undo"
            self.save_journal(path, journal)
            there = self.target_there(journal)
            if not there:
                # Kept in phase undo: the copy goes once the drive is back
                left = "the target drive is not there"
            elif has_dst or not os.path.isdir(game_final):
                left = self.delete_copy(journal)
            else:
                left = f"{game_final} stays (not this move's copy for sure)"
            if journal.get("new_library") and not newlib.listed(self.ctx.steam_root, journal["target_library"]):
                left = "; ".join(p for p in (left, self.take_library_back(newlib.NewLibrary.from_dict(journal["new_library"]), there)) if p)
            if not left:
                path.unlink()
            self.log(f"Journal {path.name}: the move of appid={app_id} was taken back{f'; left at the target: {left}' if left else ''}.")
            self.end_error("interrupted", "the move was cut off after its switch and taken back" + (f"; left at the target: {left}" if left else ""), **who)
        finally:
            if stopped_here:
                self.start_client()

    # --- the move ---------------------------------------------------------------------------------

    def run(self, recover_only: bool = False) -> int:
        ctx = self.ctx
        if not recover_only and (not self.app_id.isdigit() or not self.drive):
            self.log(f"ERROR: move of appid={self.app_id[:20]} - invalid_request (the app ID, or the target is no drive)")
            self.end_error("invalid_request", "the app ID or the target drive is not valid")
            return 1
        lock = ctx.job_lock()
        exit_code = 1
        marked = False
        try:
            if not recover_only:
                self.log(f"Move requested: appid={self.app_id} to {ctx.drives.name_of_letter(self.drive)}")
            if not lock.acquire(0):
                holder = context.read_marker(ctx.install_lock)
                if holder.running:
                    raise Stop("job_running", f"an install job runs (PID {holder.pid})")
                self.log("Waiting for another Steam job to end.")
                if not lock.acquire(JOB_LOCK_WAIT_SEC):
                    raise Stop("job_running", f"another job still runs after {JOB_LOCK_WAIT_SEC} s")
            # Only with the job lock held, as move.ps1: a move that waits or is refused must not
            # show as moving, nor take the marker of the one that runs
            context.write_marker(self.lock_file, [self.app_id] if self.app_id.isdigit() else [])
            marked = True
            send_pending_final(ctx, self.log)
            ctx.drives.refresh()
            self.recover()
            if recover_only:
                return 0
            waiting = switch_journal_of(ctx.state)
            if waiting:
                raise Stop("job_running", f"an interrupted move can be neither finished nor taken back yet ({waiting.name})")
            exit_code = self.move()
        except Stop as stop:
            if recover_only:
                self.log(f"Recover: {stop.code} ({stop.reason})")
            else:
                self.log(f"ERROR: appid={self.app_id} - {stop.code} ({stop.reason})")
                self.end_error(stop.code, stop.reason, stop.extra)
        except Exception as err:  # noqa: BLE001 - HA still gets an answer
            self.log(f"ERROR: appid={self.app_id} - unexpected_error ({err})")
            if not recover_only:
                self.end_error("unexpected_error", str(err))
        finally:
            if self.steam_stopped:
                self.start_client()
            if marked:
                try:
                    self.lock_file.unlink()
                except OSError:
                    pass
            lock.release()
        return exit_code

    def move(self) -> int:
        ctx = self.ctx
        app_id = self.app_id
        # --- 1. checks ---
        try:
            libs = steam.read_libraries(ctx.steam_root, ctx.drives)
        except OSError as err:
            raise Stop("library_unreadable", str(err)) from None
        where = steam.find_game(libs, app_id)
        if not where.manifest or not where.library:
            if where.offline_library:
                raise Stop("drive_unavailable", f"the drive of the library {where.offline_library.path} is not there")
            raise Stop("not_installed", "the game is not installed")
        source = where.library
        src_apps = source.steamapps
        src_manifest = where.manifest
        self.source_letter = source.letter or None
        text = read_text(src_manifest)
        if not text:
            raise Stop("not_installed", "the manifest cannot be read")
        self.name = vdf.value_of(text, "name") or app_id
        install_dir = vdf.value_of(text, "installdir") or ""
        if not vdf.plain_folder_name(install_dir):
            raise Stop("unexpected_folder", f"installdir '{install_dir}' is not a plain folder name")
        src = part_folders(src_apps, app_id, install_dir)
        if not os.path.isdir(src["game"]):
            raise Stop("not_installed", f"the game folder {src['game']} is missing")
        for folder in src.values():
            if os.path.islink(folder):
                raise Stop("unexpected_folder", f"{folder} is a symbolic link")
        self.own_folder(src_apps, install_dir)
        flags = vdf.number_of(text, "StateFlags")
        if flags not in MOVABLE_FLAGS:
            raise Stop("steam_busy", f"Steam works on the game (StateFlags={flags})")
        downloading = os.path.join(src_apps, "downloading", app_id)
        if os.path.isdir(downloading) and tree_stats(downloading)[0]:
            raise Stop("steam_busy", f"{downloading} holds files of a download")
        game = steam.running_app_id()
        if game:
            raise Stop("game_running", f"a game runs (appid={game}), the Steam client cannot be closed")
        why = self.running_reason(src["game"])
        if why:
            raise Stop("game_running", why)

        # The target: the library on that drive as the drives list names it, or a new one
        key = ctx.drives.key_of_letter(self.drive)
        target_mount = ctx.drives.mount_of_key(key)
        if key is None or target_mount is None:
            raise Stop("drive_unavailable", "the target drive is not there")
        default = steam.default_library(ctx.steam_root, libs)
        default_path = default.library.path if default.library else ""
        # The drive's name as Home Assistant shows it (a file system may be mounted at several places)
        named = steam.drive_name(ctx.drives, libs, self.drive, default_path)
        if source.letter == self.drive:
            raise Stop("same_drive", f"the game is on {named} already")
        target = steam.drive_library(libs, self.drive, default_path)
        new_mount = ""
        if target is None:
            dead = next((lib for lib in libs if lib.letter == self.drive), None)
            if dead:
                raise Stop("drive_not_suitable", f"Steam lists the library {dead.path} on {named}, whose folder is gone")
            taken = {k for k in (ctx.drives.key_of_letter(lib.letter) for lib in libs if lib.letter) if k}
            mount = ctx.drives.new_library_mount(self.drive, taken)
            if mount is None:
                why = drives.mount_problem(target_mount) or drives.library_folder_problem(drives.new_library_path(target_mount))
                raise Stop("drive_not_suitable", f"the target drive {named} cannot take a Steam library: {why}")
            new_mount = mount.mountpoint
            target_path = drives.new_library_path(mount)
        else:
            target_path = target.path
        dst_apps = os.path.join(target_path, "steamapps")
        dst_manifest = os.path.join(dst_apps, f"appmanifest_{app_id}.acf")
        final = part_folders(dst_apps, app_id, install_dir)
        staging = staging_folders(dst_apps, app_id, new_mount)
        for path in [*final.values(), dst_manifest, workshop_manifest(dst_apps, app_id)]:
            if os.path.lexists(path):
                raise Stop("target_exists", f"{path} is there already")
        if not new_mount:
            for folder in (target_path, dst_apps, *(os.path.dirname(p) for p in staging.values()), os.path.join(dst_apps, "workshop")):
                if os.path.islink(folder):
                    raise Stop("unexpected_folder", f"{folder} is a symbolic link")
        for folder in staging.values():
            # A staging folder that is a link would be filled, and cleared, where it points to
            if os.path.islink(folder):
                raise Stop("unexpected_folder", f"{folder} is a symbolic link")
        roots = [m.mountpoint for m in ctx.drives.new_library_mounts(set()).values()]
        self.meanwhile(lambda: self.clear_old_staging(libs, roots, list(staging.values())))
        parts = [Part(kind, src[kind], staging[kind], final[kind]) for kind in ("game", "workshop", "compat") if os.path.isdir(src[kind])]

        # Space: each part counts at least what its folder holds, plus the reserve of an install
        sizes = {p.kind: tree_stats(p.source)[1] for p in parts}
        self._total = sum(sizes.values())
        game_size = max(vdf.number_of(text, "SizeOnDisk") or 0, sizes["game"])
        shop_size = max(vdf.file_number(workshop_manifest(src_apps, app_id), "SizeOnDisk") or 0, sizes.get("workshop", 0))
        staged = sum(tree_size(p.staging) for p in parts)
        needed = max(0, game_size + shop_size + sizes.get("compat", 0) + space_reserve(game_size) - staged)
        free = drives.free_bytes(ctx.space_test, target_mount.mountpoint, self.drive, named)
        self.log(f"Move of appid={app_id} ({self.name}): {src['game']} to {target_path}{' (a new library)' if new_mount else ''}; {self._total / GB:.1f} GB, needed with the reserve {needed / GB:.1f} GB, free {f'{free / GB:.1f}' if free is not None else '?'} GB.")
        if free is not None and free < needed:
            raise Stop("no_space", "not enough space on the target drive", needed_gb=round(needed / GB, 1), target_free_gb=round(free / GB, 1))

        # --- 2. copy while Steam runs ---
        self.running("copy", force=True)
        unreadable = 0
        last_watch = time.monotonic()

        def watch() -> None:
            nonlocal unreadable, last_watch
            self.running()
            if time.monotonic() - last_watch < WATCH_EVERY_SEC:
                return
            last_watch = time.monotonic()
            game = steam.running_app_id()
            if game:
                raise Stop("game_running", f"a game was started during the copy (appid={game})")
            why = self.running_reason(src["game"])
            if why:
                raise Stop("game_running", why)
            now_flags = vdf.file_number(src_manifest, "StateFlags")
            if now_flags is None:
                unreadable += 1
                if unreadable >= 3:
                    raise Stop("steam_busy", "the manifest cannot be read (Steam works on the game)")
            else:
                unreadable = 0
                if now_flags not in MOVABLE_FLAGS:
                    raise Stop("steam_busy", f"Steam started working on the game (StateFlags={now_flags})")

        def count(size: int) -> None:
            self._copied += size

        journal_path: Path | None = None
        journal: dict[str, Any] = {}
        added: newlib.NewLibrary | None = None
        loaded = False
        try:
            try:
                moving = tuple(os.path.realpath(p.source) for p in parts)
                for part in parts:
                    mirror(part.source, part.staging, count, watch, moving=moving)

                # --- 3. Steam closed: the rest, the compare, the switch ---
                self.running("sync", force=True)
                if not self.stop_client():
                    raise Stop("steam_did_not_exit", "the Steam client did not exit within 150 s")

                def closed() -> None:
                    self.running()
                    if ctx.client.running():
                        raise Stop("steam_busy", "the Steam client was started while it had to stay closed")
                    if steam.running_app_id():
                        raise Stop("game_running", "a game was started while the client was closed")

                self._copied = 0
                for part in parts:
                    mirror(part.source, part.staging, count, closed, moving=moving)
                    a, b = self.meanwhile(lambda part=part: (tree_stats(part.source), tree_stats(part.staging)))  # type: ignore[misc]
                    if a != b:
                        raise CopyError(f"the copy differs from the source: {part.source} has {a[0]} files, {a[1]} bytes, {a[2]} links; {part.staging} has {b[0]}, {b[1]}, {b[2]}")
            except CopyError as err:
                raise Stop("copy_failed", str(err)) from None
            text = read_text(src_manifest) or ""
            if vdf.number_of(text, "StateFlags") not in MOVABLE_FLAGS:
                raise Stop("steam_busy", f"Steam worked on the game meanwhile (StateFlags={vdf.number_of(text, 'StateFlags')})")
            shop_text = read_text(workshop_manifest(src_apps, app_id))
            closed()
            why = self.running_reason(src["game"])
            if why:
                raise Stop("game_running", why)
            self.own_folder(src_apps, install_dir)
            self.running("switch", force=True)
            if new_mount:
                try:
                    added = newlib.create(ctx.steam_root, target_path, ctx.client.running)
                except newlib.LibraryError as err:
                    raise Stop(err.code, str(err)) from None
                self.log(f"New library {added.path} added to libraryfolders.vdf (index {added.index}).")
            closed()

            def mount_point(folder: str) -> str:
                there = ctx.drives.mount_of(folder)
                return there.mountpoint if there else ""

            journal = {
                "appid": app_id,
                "name": self.name,
                "installdir": install_dir,
                "started": self.started,
                "from": self.source_letter,
                "drive": self.drive,
                "source_library": source.path,
                "target_library": target_path,
                # Where the two drives are mounted now: a drive that comes back at another place is
                # found again by its ID (follow_drives)
                "source_mount": mount_point(source.path),
                "target_mount": mount_point(target_path),
                "manifest": text,
                "workshop_manifest": shop_text,
                "new_library": added.as_dict() if added else None,
                "parts": [{"kind": p.kind, "source": p.source, "staging": p.staging, "final": p.final} for p in parts],
                "phase": "switch",
            }
            journal_path = ctx.file(f"move_pending_{app_id}_{time.strftime('%Y%m%d%H%M%S', time.gmtime())}.json")
            self.save_journal(journal_path, journal)
            try:
                write_atomic(dst_manifest, text)
                if shop_text:
                    os.makedirs(os.path.dirname(workshop_manifest(dst_apps, app_id)), exist_ok=True)
                    write_atomic(workshop_manifest(dst_apps, app_id), shop_text)
                for part in parts:
                    os.makedirs(os.path.dirname(part.final), exist_ok=True)
                    os.rename(part.staging, part.final)
                os.unlink(src_manifest)
            except OSError as err:
                raise Stop("copy_failed", f"the game could not be put in place: {err}") from None
            self.log(f"Switch done: manifest in {dst_apps}, the source's files are untouched.")

            # --- 4. Steam must take the game at the target ---
            self.running("verify", force=True)
            offset = file_size(ctx.content_log)
            self.start_client()
            self.steam_stopped = True  # until the move is through: a failure closes it again
            loaded = newlib.wait_loaded(ctx.content_log, dst_apps, offset, LOAD_TIMEOUT, tick=self.running, sleep=self.sleep)
            lost = newlib.lost_libraries(ctx.steam_root, added.old_paths) if added else []
            if lost is None or lost:
                # Also when libraryfolders.vdf cannot be read now: as the install job counts it
                loaded = False
                what = f"Steam no longer lists {', '.join(lost)}" if lost else "libraryfolders.vdf cannot be read"
                raise Stop("library_config_lost", f"{what} after the new library {target_path}")
            if not loaded:
                raise Stop("library_not_created" if added else "not_accepted", f"Steam did not load the library {target_path} within {LOAD_TIMEOUT} s")
            if not self.game_accepted(dst_manifest, ACCEPT_TIMEOUT):
                raise Stop("not_accepted", f"Steam did not show the game installed in {target_path} within {ACCEPT_TIMEOUT} s (StateFlags={vdf.file_number(dst_manifest, 'StateFlags')})")
            if added:
                newlib.remove_old_backups(added)
            self.steam_stopped = False
        except Exception as err:  # noqa: BLE001 - whatever went wrong, the move is taken back
            stop = err if isinstance(err, Stop) else Stop("unexpected_error", str(err) or type(err).__name__)
            self.running("rollback", force=True)
            self.log(f"ERROR: appid={app_id} - {stop.code} ({stop.reason}); taking the move back.")
            outcome = self.take_back(journal_path, journal, parts, added, loaded and stop.code == "not_accepted", dst_manifest)
            if outcome == "moved":
                self.log("The Steam client did not exit, but it shows the game installed in the target: the move counts.")
            elif outcome:
                raise Stop("rollback_failed", f"{stop.reason}; {outcome}") from None
            else:
                raise Stop(stop.code, f"{stop.reason}; the move was taken back", **stop.extra) from None

        # --- 5. only now the source goes ---
        assert journal_path is not None
        self.running("cleanup", force=True)
        journal["phase"] = "cleanup"
        self.save_journal(journal_path, journal)
        left = self.meanwhile(lambda: self.delete_source(journal))
        if left:
            self.log(f"Warning: left in the source library, deleted later: {left}")
        else:
            journal_path.unlink()
        self.log(f"OK: appid={app_id} ({self.name}) moved from {source.path} to {target_path}.")
        self.end_ok(target_path, bool(added), source.path, left)
        return 0

    def take_library_back(self, added: newlib.NewLibrary, there: bool = True) -> str:
        """For a move taken back from its journal: a new library Steam does not list goes again,
        and when Steam lost libraries it had before (it resets its list when it cannot read the
        file with the new one), both libraryfolders.vdf are put back from their backups, as the
        take-back of a running move does. there: the target drive is there; without it the folder
        of the new library is left alone (what lies at its path then is not this move's, another
        drive may be mounted there), it goes with the copy once the drive is back. Returns what
        could not be done ('')."""
        ctx = self.ctx
        lost = newlib.lost_libraries(ctx.steam_root, added.old_paths, tries=1)
        if lost == []:
            if there:
                newlib.remove_folder(added)
            return ""
        what = f"Steam no longer lists {', '.join(lost)}" if lost else "libraryfolders.vdf cannot be read"
        if ctx.client.running() or not newlib.restore_config(added):
            # Not while the client runs (it would write its own list over it), or the backups are gone
            newlib.set_restore_pending(added, f"{what} after a move that was cut off")
            self.log(f"Warning: {what}; libraryfolders.vdf NOT restored, see {newlib.restore_pending_file(ctx.steam_root)}.")
            return f"libraryfolders.vdf not restored, see {newlib.restore_pending_file(ctx.steam_root)}"
        self.log(f"{what}: libraryfolders.vdf put back as it was before the new library {added.path}.")
        if there:
            newlib.remove_folder(added)
        return ""

    def take_back(self, journal_path: Path | None, journal: dict[str, Any], parts: list[Part], added: newlib.NewLibrary | None, library_taken: bool, dst_manifest: str) -> str:
        """Takes a failed move back. Returns '' when all is as before, 'moved' when it counts as
        moved after all, else what could not be taken back."""
        ctx = self.ctx
        if journal_path is None:
            # Before the switch: only the copies (and a new library nobody has seen) go
            self.meanwhile(lambda: [remove_folder(part.staging, retry_sec=0) for part in parts])
            if added and not ctx.client.running():
                left = "" if newlib.restore_config(added) else "libraryfolders.vdf NOT restored"
                newlib.remove_folder(added)
                if left:
                    newlib.set_restore_pending(added, "a move failed before its switch")
                    return f"{left}, see {newlib.restore_pending_file(ctx.steam_root)}"
            return ""
        if not self.stop_client():
            if library_taken and vdf.file_number(dst_manifest, "StateFlags") in MOVABLE_FLAGS:
                return "moved"
            if added and not library_taken:
                newlib.set_restore_pending(added, "the Steam client did not exit after a failed move")
            return f"the Steam client did not exit: the game is in {journal['target_library']}, its old folder still in {journal['source_library']}; finished or taken back later"
        try:
            self.write_source_manifest(journal)
            journal["phase"] = "undo"
            self.save_journal(journal_path, journal)
        except OSError as err:
            return f"the source manifest could not be written back ({err}); finished or taken back later"
        left = self.meanwhile(lambda: self.delete_copy(journal))
        if added and not library_taken:
            # A new library Steam did not load, or after which it lost libraries
            if not newlib.restore_config(added):
                newlib.set_restore_pending(added, "the backups could not be put back")
                self.log(f"Warning: libraryfolders.vdf NOT restored, see {newlib.restore_pending_file(ctx.steam_root)}.")
            newlib.remove_folder(added)
        if left:
            self.log(f"Warning: left at the target, deleted later: {left}")
        else:
            journal_path.unlink()
        return ""


def main(app_id: str, drive: str, recover: bool = False) -> int:
    log = Log(context.state_dir() / "move.log")
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        log(f"Stopped: {err}")
        return 1
    return _Run(ctx, log, app_id, drive).run(recover_only=recover)
