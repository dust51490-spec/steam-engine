"""Library report: sends the installed depots per game (steam/depots), the installed Steam games
(steam/library) and the update history (steam/history) to Home Assistant, all retained (see
PROTOCOL.md). Also notices a Steam job that was interrupted and reports it as 'aborted' on steam/job
(or sends the end state the job could not send). Started by the agent (a minute after its start,
every 30 minutes, when a manifest is gone, on its command 'library') and by the install job at the
end of a job that installed or updated a game; one run at a time.

The Linux counterpart of windows/library/report.ps1; the messages are the same.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import context, mqtt, steam, vdf
from .util import MB, FileLock, Log, read_tail, read_text, write_atomic

HISTORY_SHOWN = 30
# Only the end of history.jsonl is parsed for the newest entries (it only grows)
HISTORY_TAIL = 200
_OK_LINE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+OK: appid=(\d+) ")
_INSTALLED_DEPOTS = re.compile(r'"InstalledDepots"\s*\{((?:[^{}]|\{[^{}]*\})*)\}')
_DEPOT = re.compile(r'"(\d+)"\s*\{\s*"manifest"\s+"(\d+)"')
# Where localconfig.vdf has the apps of an account (keys without case)
_LOCAL_APPS = ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps")


def local_iso(when: datetime) -> str:
    """Local time with its offset, 2026-10-31T12:34:56+01:00 (the form of the history entries)."""
    text = when.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    return text[:-2] + ":" + text[-2:]


def time_key(entry: dict[str, Any]) -> datetime:
    """Sort key for history times (local time with offset; across a change of the offset the text
    alone would sort wrong)."""
    try:
        return datetime.fromisoformat(str(entry.get("time"))).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def ok_times(path: str) -> dict[str, list[datetime]]:
    """Times of the OK lines per app ID at the end of a job log (and of its rotated .old part)."""
    found: dict[str, list[datetime]] = {}
    text = (read_tail(path + ".old", 65536) or "") + "\n" + (read_tail(path, 262144) or "")
    for line in text.splitlines():
        m = _OK_LINE.match(line)
        if m:
            found.setdefault(m.group(2), []).append(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").astimezone())
    return found


def history_entry(ok: dict[str, dict[str, list[datetime]]], when: datetime, app_id: str, name: str, kind: str, old_build: str, new_build: str) -> dict[str, Any]:
    """'ha' when a Steam Engine job did it within 20 minutes of the time (OK line in install.log or,
    for a removal, in uninstall.log), otherwise 'steam' (the Steam client by itself)."""
    times = ok["removed" if kind == "removed" else "installed"].get(str(app_id), [])
    source = "ha" if any(abs((t - when).total_seconds()) <= 20 * 60 for t in times) else "steam"
    return {
        "time": local_iso(when),
        "appid": str(app_id),
        "name": name,
        "kind": kind,
        "source": source,
        "old_build": str(old_build),
        "new_build": str(new_build),
    }


def installed_depots(manifest_text: str) -> dict[str, str]:
    """The installed depots of a manifest with their manifest IDs. Only the InstalledDepots block:
    "StagedDepots" (an update half done) has the same shape with the new IDs and would hide the
    update."""
    m = _INSTALLED_DEPOTS.search(manifest_text)
    return {d.group(1): d.group(2) for d in _DEPOT.finditer(m.group(1))} if m else {}


def last_played_times(steam_root: str, log: Log) -> dict[str, int]:
    """Last played per app (for the deletion suggestions when space runs out): reliable in the
    Steam account's localconfig.vdf, in the appmanifest often only 0. Several accounts: the latest
    value counts."""
    found: dict[str, int] = {}
    userdata = os.path.join(steam_root, "userdata")
    try:
        accounts = sorted(os.listdir(userdata))
    except OSError:
        return found
    for account in accounts:
        file = os.path.join(userdata, account, "config", "localconfig.vdf")
        if not os.path.exists(file):
            continue
        text = read_text(file)
        if text is None:
            log(f"Warning: localconfig.vdf not readable ({file}).")
            continue
        # UserLocalConfigStore > Software > Valve > Steam > apps > <appid> > LastPlayed, read as a
        # tree: an app's block can have blocks of its own before the value (cloud, ...)
        node: Any = vdf.parse(text)
        for key in _LOCAL_APPS:
            node = _child(node, key)
        if not isinstance(node, dict):
            continue
        for app_id, app in node.items():
            played = _child(app, "LastPlayed")
            if app_id.isdigit() and isinstance(played, str) and played.isdigit() and found.get(app_id, 0) < int(played):
                found[app_id] = int(played)
    return {app_id: value for app_id, value in found.items() if value > 0}


def _child(node: Any, key: str) -> Any:
    """The entry of a vdf block by its key, without case; None when there is none."""
    if not isinstance(node, dict):
        return None
    return next((value for name, value in node.items() if name.lower() == key.lower()), None)


def local_time(seconds: int) -> datetime | None:
    """A time Steam wrote (seconds since 1970) as local time; None for one that is none (0, or a
    number no date can hold: a damaged manifest must not stop the whole report)."""
    if seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def send_late_move_end(ctx: context.Context, log: Log) -> None:
    """The end state a move could not send (move_final.json), while no Steam job runs."""
    if not ctx.file("move_final.json").exists():
        return
    lock = ctx.job_lock()
    if not lock.acquire(0):
        return
    try:
        from .move import send_pending_final

        send_pending_final(ctx, log)
    finally:
        lock.release()


def check_interrupted_job(ctx: context.Context, log: Log) -> None:
    """An interrupted Steam job: install.lock is still there, but no job holds the job lock (the PC
    was switched off in the middle of a job, or it was stopped). HA would otherwise keep the last
    (not retained) 'downloading' and report a stuck download. A job that could not send its end
    state left it in install_final.json: that one is sent instead of 'aborted'."""
    if not ctx.install_lock.exists():
        return
    lock = ctx.job_lock()
    # Held = a job runs (the install job also starts this report while it holds the lock)
    if not lock.acquire(0):
        return
    try:
        # Looked at again with the lock: a job that ended cleanly just now removed install.lock
        # before it freed the lock
        if not ctx.install_lock.exists():
            return
        payload = None
        pending = read_text(ctx.install_final)
        if pending:
            try:
                if json.loads(pending).get("state") in ("done", "done_with_errors"):
                    payload = pending.strip()
            except (ValueError, AttributeError):
                pass
        what = "end state of the last job sent late"
        if payload is None:
            body: dict[str, Any] = {"state": "aborted"}
            # The job ID from install.lock: Home Assistant knows which job ended
            job = context.read_marker(ctx.install_lock).job
            if job:
                body["job"] = job
            body["reason"] = "The job was interrupted (PC off or job stopped). Start it again."
            payload = json.dumps(body)
            what = "state 'aborted' sent"
        ctx.publish("job-check", ctx.names.job, payload, retain=True)
        for leftover in (ctx.install_final, ctx.install_lock):
            try:
                leftover.unlink()
            except OSError:
                pass
        Log(ctx.file("install.log"))(f"Interrupted job found (lock file without a running install job) - {what}.")
        log(f"Interrupted Steam job found - {what}.")
    except mqtt.MqttError as err:
        log(f"Warning: check for an interrupted Steam job failed: {err}")
    finally:
        lock.release()


def collect_games(ctx: context.Context, log: Log) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], dict[str, datetime], set[str]]:
    """The installed games (as sent on steam/library), their depots, the time each was last updated
    and the games of libraries that are not there right now. Raises OSError while
    libraryfolders.vdf stays unreadable: a list without the other libraries would make their games
    look uninstalled."""
    libs = steam.read_libraries(ctx.steam_root, ctx.drives)
    last_played = last_played_times(ctx.steam_root, log)
    games: list[dict[str, Any]] = []
    depots_by_app: dict[str, dict[str, str]] = {}
    last_updated: dict[str, datetime] = {}
    # Games on a library that is not there right now (USB disk unplugged): listed with their last
    # known data from the cache and not reported as removed, so they do not look uninstalled in HA
    unavailable: dict[str, str | None] = {}
    seen: set[str] = set()
    for lib in libs:
        drive: str | None = lib.letter or None
        files: list[str] | None = None
        if lib.ready:
            try:
                files = sorted(n for n in os.listdir(lib.steamapps) if n.startswith("appmanifest_") and n.endswith(".acf"))
            except OSError:
                files = None  # the drive went away just now: like an unplugged one
        if files is None:
            if lib.ready or not lib.drive_ready:
                for listed in lib.app_ids:
                    unavailable.setdefault(listed, drive)
                log(f"Library not available right now: {lib.path} ({len(lib.app_ids)} games keep their last known state).")
            else:
                # Drive there, library folder gone (deleted): its games are gone too
                log(f"Library folder missing: {lib.path} (still listed by Steam, games counted as removed).")
            continue
        for name in files:
            # A manifest deleted between listing and reading is left out
            text = read_text(os.path.join(lib.steamapps, name))
            if not text:
                continue
            app_id = vdf.value_of(text, "appid")
            if not app_id or not app_id.isdigit():
                continue
            game_name = vdf.value_of(text, "name") or ""
            # Proton, the Steam Linux Runtime and the like: no games, Steam looks after them itself
            if steam.is_tool(app_id, game_name):
                continue
            # One entry per game: the first manifest of a game wins (a stale copy elsewhere)
            if app_id in seen:
                continue
            seen.add(app_id)
            workshop_mb = 0
            workshop = read_text(os.path.join(lib.steamapps, "workshop", f"appworkshop_{app_id}.acf"))
            if workshop:
                workshop_mb = round((vdf.number_of(workshop, "SizeOnDisk") or 0) / MB)
            updated = local_time(vdf.number_of(text, "LastUpdated") or 0)
            if updated:
                last_updated[app_id] = updated
            played = local_time(last_played.get(app_id) or vdf.number_of(text, "LastPlayed") or 0)
            build = vdf.value_of(text, "buildid") or ""
            depots_by_app[app_id] = installed_depots(text)
            games.append(
                {
                    "appid": app_id,
                    "name": game_name,
                    "buildid": build if build.isdigit() else "",
                    "size_mb": round((vdf.number_of(text, "SizeOnDisk") or 0) / MB),
                    "workshop_mb": workshop_mb,
                    "drive": drive,
                    "last_played": played.strftime("%Y-%m-%d") if played else "",
                }
            )

    # Games of an unavailable library: last known data from the cache
    cache_file = ctx.file("library_cache.json")
    cache: dict[str, dict[str, Any]] = {}
    if cache_file.exists():
        try:
            for g in json.loads(read_text(cache_file) or "[]"):
                cache[str(g["appid"])] = {
                    "appid": str(g["appid"]),
                    "name": str(g.get("name") or ""),
                    "buildid": str(g.get("buildid") or ""),
                    "size_mb": g.get("size_mb", 0),
                    "workshop_mb": g.get("workshop_mb") or 0,
                    "drive": None,
                    "last_played": str(g.get("last_played") or ""),
                }
        except (ValueError, KeyError, TypeError) as err:
            log(f"Warning: library cache not readable: {err}")
    for app_id, last_drive in unavailable.items():
        if app_id not in seen and app_id in cache and not steam.is_tool(app_id, cache[app_id]["name"]):
            # Marked, so HA leaves it out of update checks and deletion suggestions until the drive
            # is back
            games.append({**cache[app_id], "drive": last_drive, "unavailable": True})
            seen.add(app_id)
    games.sort(key=lambda g: str(g["name"]).lower())
    try:
        write_atomic(cache_file, json.dumps(games, indent=1))
    except OSError as err:
        log(f"Warning: library cache not written: {err}")
    return games, depots_by_app, last_updated, set(unavailable)


def update_history(ctx: context.Context, log: Log, games: list[dict[str, Any]], last_updated: dict[str, datetime], unavailable: set[str]) -> bool:
    """Compares the build IDs with the last known state and writes every change to history.jsonl
    (one JSON line per event). True when something was added."""
    state_file = ctx.file("history_state.json")
    history_file = ctx.file("history.jsonl")
    ok = {"installed": ok_times(str(ctx.file("install.log"))), "removed": ok_times(str(ctx.file("uninstall.log")))}
    now = datetime.now().astimezone()
    entries: list[dict[str, Any]] = []
    known: dict[str, dict[str, Any]] = {}
    known_exists = state_file.exists()
    known_time = now
    if known_exists:
        known_time = datetime.fromtimestamp(state_file.stat().st_mtime).astimezone()
        try:
            raw = json.loads(read_text(state_file) or "{}")
            if not isinstance(raw, dict):
                raise ValueError("not a list of games")
            known = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except ValueError as err:
            # A damaged file would fail every report from now on: the games as they are now are
            # the new state (what changed since the last good one is not in the history)
            log(f"Warning: {state_file.name} not readable ({err}), started anew from the games installed now.")
            known = {g["appid"]: {"buildid": g["buildid"], "name": g["name"]} for g in games if g["buildid"] and g["buildid"] != "0"}
            write_atomic(state_file, json.dumps(known, indent=1))
    current = {g["appid"]: g for g in games}
    for g in games:
        build = g["buildid"]
        if not build or build == "0":
            continue
        app_id = g["appid"]
        when = last_updated.get(app_id, now)
        if not known_exists:
            # First run: rebuild the history from LastUpdated of the manifests (old build unknown)
            if app_id in last_updated:
                entries.append(history_entry(ok, when, app_id, g["name"], "updated", "", build))
        elif app_id not in known:
            if when < known_time - timedelta(minutes=5):
                when = now
            entries.append(history_entry(ok, when, app_id, g["name"], "installed", "", build))
        elif str(known[app_id].get("buildid")) != build:
            if when < known_time - timedelta(minutes=5):
                when = now
            entries.append(history_entry(ok, when, app_id, g["name"], "updated", str(known[app_id].get("buildid") or ""), build))
    if known_exists:
        for app_id, old in known.items():
            # A game on a library that is not there right now is not removed
            if app_id not in current and app_id not in unavailable:
                entries.append(history_entry(ok, now, app_id, str(old.get("name") or ""), "removed", str(old.get("buildid") or ""), ""))
    if entries:
        entries.sort(key=time_key)
        with open(history_file, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(e) + "\n" for e in entries))
        for e in entries:
            log(f"History: {e['kind']} appid={e['appid']} ({e['source']}) {e['old_build']} -> {e['new_build']}")
    # The new state; games without a valid build ID keep their old state
    new_known: dict[str, dict[str, Any]] = {}
    for g in games:
        if not g["buildid"] or g["buildid"] == "0":
            if g["appid"] in known:
                new_known[g["appid"]] = known[g["appid"]]
        else:
            new_known[g["appid"]] = {"buildid": g["buildid"], "name": g["name"]}
    for app_id in unavailable:
        if app_id not in new_known and app_id in known:
            new_known[app_id] = known[app_id]
    if not known_exists or entries:
        write_atomic(state_file, json.dumps(new_known, indent=1))
    return bool(entries)


def history_payload(ctx: context.Context) -> dict[str, Any]:
    """The newest entries for steam/history. All lines are counted, only the last ones are parsed."""
    lines = [line for line in (read_text(ctx.file("history.jsonl")) or "").splitlines() if line.strip()]
    recent = []
    for line in lines[-HISTORY_TAIL:]:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            recent.append(entry)
    latest = sorted(recent, key=time_key, reverse=True)[:HISTORY_SHOWN]
    return {"latest": latest[0]["time"] if latest else None, "total": len(lines), "entries": latest}


def run(ctx: context.Context, log: Log) -> int:
    if ctx.settings.problem:
        log(f"Warning: {ctx.settings.problem}.")
    if not ctx.creds.usable:
        log(f"Stopped: MQTT login not usable: {ctx.creds.problem}.")
        return 1
    check_interrupted_job(ctx, log)
    send_late_move_end(ctx, log)
    try:
        games, depots, last_updated, unavailable = collect_games(ctx, log)
    except OSError as err:
        log(f"Stopped: {err}")
        return 1
    changed = False
    try:
        changed = update_history(ctx, log, games, last_updated, unavailable)
    except (OSError, ValueError) as err:
        log(f"Warning: update history failed: {err}")
    try:
        # The depots first: HA checks for updates as soon as the library changes, and must then
        # already compare with the depots after the download
        ctx.publish("library-depots", ctx.names.depots, json.dumps(depots), retain=True)
        ctx.publish("library", ctx.names.library, json.dumps({"count": len(games), "games": games}), retain=True)
        log(f"OK: {len(games)} installed games sent over MQTT (retained, topic {ctx.names.library}).")
        history = history_payload(ctx)
        ctx.publish("library-history", ctx.names.history, json.dumps(history), retain=True)
        if changed:
            log(f"OK: update history sent ({len(history['entries'])} of {history['total']} entries, topic {ctx.names.history}).")
    except mqtt.MqttError as err:
        # Only the error message itself (return code or generic text), never the login
        log(f"MQTT publish failed: {err}")
        return 1
    return 0


def main() -> int:
    log = Log(context.state_dir() / "report.log")
    try:
        ctx = context.Context.load()
    except (ValueError, OSError) as err:
        log(f"Stopped: {err}")
        return 1
    # One report at a time: the install job runs it at the end of a job, the agent on its timer and
    # on HA's command, often in the same second. The second one waits here and then reads what the
    # first one wrote.
    lock = FileLock(ctx.file("report.lock"))
    started = time.monotonic()
    if not lock.acquire(120):
        log("Stopped: another library report still runs after 2 minutes.")
        return 1
    try:
        if time.monotonic() - started > 1:
            ctx.drives.refresh()
        return run(ctx, log)
    except Exception as err:  # noqa: BLE001 - the log must say why a report ended
        log(f"Stopped: {err}")
        return 1
    finally:
        lock.release()
