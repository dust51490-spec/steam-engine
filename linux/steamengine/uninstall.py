"""Uninstalls a Steam game from the libraries of the Steam client. Started by the agent (command
uninstall:<appid>). The result goes to Home Assistant over MQTT (topic steam/uninstall, see
PROTOCOL.md) with a reason code on errors. The agent notices the removed manifest in its next round
and sends the library then.

One Steam job at a time: the job lock is shared with the install and the move job. The Steam client is closed for
the uninstall and always started again afterwards, also when it exits late.

The Linux counterpart of windows/jobs/uninstall.ps1; the messages are the same.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
from typing import Any

from . import context, mqtt, steam, vdf
from .drives import space_of
from .util import GB, Log, read_text

# Waiting for the job lock while another uninstall runs (an install job is answered at once)
JOB_LOCK_WAIT_SEC = 180


class Stop(Exception):
    """An expected end of the job: the reason code for Home Assistant, the game's name if known,
    and a detail for the log."""

    def __init__(self, code: str, name: str | None = None, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.name = name
        self.detail = detail


def remove_folder(path: str, retry_sec: float = 2) -> str:
    """Deletes a folder with everything in it, without following links: a symbolic link (also the
    folder itself) is removed itself, never what it points to. An entry that cannot be deleted is
    passed over, the rest still goes; then one more try. Returns '' when the folder is gone (or was
    none), else what failed."""
    if not path or not os.path.lexists(path):
        return ""
    problem = ""
    for attempt in (1, 2):
        problem = _remove_once(path)
        if not os.path.lexists(path):
            return ""
        if attempt == 1:
            time.sleep(retry_sec)
    return problem or f"{path} is still there"


def _remove_once(path: str) -> str:
    errors: list[str] = []
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            os.unlink(path)
        except OSError as err:
            return str(err)
        return ""

    tried: set[str] = set()

    def failed(function: Any, name: str, error: Any) -> None:
        # A folder without permission keeps its entries or cannot even be opened: give it the
        # permission and try once more, by what the entry is (the function that failed may be one
        # that takes more than the name, as os.open does)
        err = error[1] if isinstance(error, tuple) else error
        if name in tried:
            if os.path.lexists(name) and len(errors) < 3:
                errors.append(f"{name}: {err}")
            return
        tried.add(name)
        try:
            parent = os.path.dirname(name)
            os.chmod(parent, os.stat(parent).st_mode | stat.S_IRWXU)
            if os.path.isdir(name) and not os.path.islink(name):
                os.chmod(name, os.stat(name).st_mode | stat.S_IRWXU)
                shutil.rmtree(name, onerror=failed)
            else:
                os.unlink(name)
        except OSError:
            if os.path.lexists(name) and len(errors) < 3:
                errors.append(f"{name}: {err}")

    shutil.rmtree(path, onerror=failed)
    return "; ".join(errors)


class UninstallJob:
    def __init__(self, ctx: context.Context, log: Log, app_id: str) -> None:
        self.ctx = ctx
        self.log = log
        self.app_id = app_id

    def send(self, state: str, name: str | None, code: str | None, detail: str | None, free_gb: float | None) -> None:
        """state ok or error; on error code (reason_code) and detail (reason, English, for the log),
        as the install job and the move name them."""
        try:
            body = {"appid": self.app_id, "name": name, "state": state, "reason_code": code, "reason": detail or None, "free_gb": free_gb}
            self.ctx.publish("uninstall", self.ctx.names.uninstall, json.dumps(body))
        except mqtt.MqttError as err:
            self.log(f"Warning: could not report the result to HA: {err}")

    def _own_folder(self, steamapps: str, install_dir: str, game_dir: str, name: str) -> None:
        """The game folder goes as a whole: not when another app of the library (e.g. an editor of
        the game) has it too, nor while that cannot be told (a manifest there cannot be read)."""
        other = steam.shared_install_dir(steamapps, self.app_id, install_dir)
        if other and other[2]:
            raise Stop("steam_busy", name, other[2])
        if other:
            raise Stop("shared_folder", name, f"{game_dir} is also the install folder of appid={other[0]} ({other[1]})")

    def _running_reason(self, game_dir: str) -> str:
        """Why the game counts as running, or '': Steam runs it, or a program runs from its folder,
        also one Steam did not start (its files are in use all the same)."""
        if self.app_id in steam.running_apps():
            return f"Steam runs the game (appid={self.app_id})"
        procs = steam.folder_processes(game_dir) if os.path.isdir(game_dir) else []
        if procs:
            return f"{procs[0].name} (PID {procs[0].pid}) runs from {game_dir}"
        return ""

    def run(self) -> int:
        ctx = self.ctx
        if not self.app_id.isdigit():
            self.log(f"ERROR: appid={self.app_id[:20]} - invalid_appid")
            self.send("error", None, "invalid_appid", None, None)
            return 1
        self.log(f"Uninstall requested: appid={self.app_id}")
        if ctx.settings.problem:
            self.log(f"Warning: {ctx.settings.problem}.")
        lock = ctx.job_lock()
        name: str | None = None
        steam_stopped = False
        exit_code = 1
        try:
            if not lock.acquire(0):
                holder = context.read_marker(ctx.install_lock)
                if holder.running:
                    raise Stop("job_running", None, f"install job, PID {holder.pid}")
                self.log("Waiting for another uninstall to end.")
                if not lock.acquire(JOB_LOCK_WAIT_SEC):
                    raise Stop("job_running", None, f"another job still runs after {JOB_LOCK_WAIT_SEC} s")
            # A move of this game cut off after its switch: its journal decides where the game is
            from .move import switch_journal_of

            waiting = switch_journal_of(ctx.state, self.app_id)
            if waiting:
                raise Stop("job_running", None, f"an interrupted move of the game is not dealt with yet ({waiting.name})")
            ctx.drives.refresh()
            try:
                libs = steam.read_libraries(ctx.steam_root, ctx.drives)
            except OSError as err:
                raise Stop("library_unreadable", None, str(err)) from None
            where = steam.find_game(libs, self.app_id)
            if not where.manifest or not where.library:
                if where.offline_library:
                    raise Stop("drive_unavailable", None, where.offline_library.path)
                raise Stop("not_installed")
            manifest = where.manifest
            library = where.library
            text = read_text(manifest)
            if not text:
                raise Stop("not_installed", None, "manifest not readable")
            name = vdf.value_of(text, "name") or self.app_id
            install_dir = vdf.value_of(text, "installdir") or ""
            flags = vdf.number_of(text, "StateFlags")
            size = vdf.number_of(text, "SizeOnDisk")
            size_gb = round(size / GB, 1) if size is not None else None
            # Steam works on the game right now (download, check, its own uninstall), or writes the
            # manifest (cut off, no StateFlags): nothing is deleted
            if flags is None:
                raise Stop("steam_busy", name, "StateFlags not readable")
            if flags & (steam.ACTIVE | steam.UNINSTALLING):
                raise Stop("steam_busy", name, f"StateFlags={flags}")
            # installdir comes from the manifest; only a plain folder name may be deleted
            if not vdf.plain_folder_name(install_dir):
                raise Stop("unexpected_folder", name, f"'{install_dir}'")
            apps = library.steamapps
            game_dir = os.path.join(apps, "common", install_dir)
            workshop_dir = os.path.join(apps, "workshop", "content", self.app_id)
            self._own_folder(apps, install_dir, game_dir, name)
            # A game or workshop folder that is a link points somewhere else: nothing is deleted there
            for folder in (game_dir, workshop_dir):
                if os.path.islink(folder):
                    raise Stop("unexpected_folder", name, f"{folder} is a symbolic link")
            running = steam.running_app_id()
            if running:
                raise Stop("game_running", name, f"appid={running}")
            why = self._running_reason(game_dir)
            if why:
                raise Stop("game_running", name, why)

            # Stop the Steam client, otherwise it keeps the game as installed in memory (started
            # again below)
            if ctx.client.running():
                self.log("Stopping the Steam client.")
                steam_stopped = True
                if not ctx.client.stop(90):
                    self.log("The Steam client did not exit within 90 s, waiting 60 s more.")
                    if not ctx.client.wait_exit(60):
                        raise Stop("steam_did_not_exit", name, "within 150 s")
                time.sleep(3)
            # Nothing may have started from the folder or taken it meanwhile (with Steam closed its
            # manifests stay as they are)
            why = self._running_reason(game_dir)
            if why:
                raise Stop("game_running", name, why)
            self._own_folder(apps, install_dir, game_dir, name)

            # Game files first, then the manifest: if something stays behind, Steam does not see
            # the game as gone
            failure = ""
            left = remove_folder(game_dir)
            if left:
                failure = f"{game_dir} not fully deleted: {left}"
            else:
                try:
                    os.unlink(manifest)
                except OSError as err:
                    failure = str(err)
            if not failure:
                # What Proton keeps for a Windows game (compatdata: its Wine prefix, with saves that
                # are not in the Steam Cloud) stays unless the settings say otherwise
                for rest in (os.path.join(apps, "downloading", self.app_id), os.path.join(apps, "shadercache", self.app_id), workshop_dir):
                    remove_folder(rest, retry_sec=0)
                try:
                    os.unlink(os.path.join(apps, "workshop", f"appworkshop_{self.app_id}.acf"))
                except OSError:
                    pass
                prefix = os.path.join(apps, "compatdata", self.app_id)
                if ctx.settings.delete_proton_prefix and os.path.lexists(prefix):
                    left = remove_folder(prefix, retry_sec=0)
                    self.log(f"Proton folder {prefix} {'not fully deleted: ' + left if left else 'deleted (delete_proton_prefix)'}.")
            space = space_of(library.path)
            free_gb = round(space[0] / GB, 1) if space else None
            if failure:
                raise Stop("delete_failed", name, failure)
            self.log(f"OK: appid={self.app_id} ({name}) uninstalled from {game_dir} (about {size_gb} GB), free on the drive: {free_gb} GB.")
            self.send("ok", name, None, None, free_gb)
            exit_code = 0
        except Stop as stop:
            self.log(f"ERROR: appid={self.app_id} - {stop.code}{f' ({stop.detail})' if stop.detail else ''}")
            self.send("error", stop.name or name, stop.code, stop.detail, None)
        except Exception as err:  # noqa: BLE001 - HA still gets an answer
            self.log(f"ERROR: appid={self.app_id} - unexpected_error ({err})")
            self.send("error", name, "unexpected_error", str(err), None)
        finally:
            if steam_stopped:
                # Also when it exited only late: the Steam client must not stay closed
                try:
                    if ctx.client.start(wait_exit=60):
                        self.log("Steam client started again.")
                    else:
                        self.log("Warning: the Steam client did not exit, it keeps running.")
                except OSError as err:
                    self.log(f"Warning: the Steam client could not be started again: {err}")
            lock.release()
        return exit_code


def main(app_id: str) -> int:
    log = Log(context.state_dir() / "uninstall.log")
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        log(f"Stopped: {err}")
        return 1
    return UninstallJob(ctx, log, app_id).run()

