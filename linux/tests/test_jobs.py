"""The install and the uninstall job, with a made-up Steam client: the job reads what Steam writes
(its log, its manifests, the bytes it wrote), so the client here is a script of those."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

import pytest
from conftest import FakeSteam, manifest_text

from steamengine import context, install, steam, uninstall
from steamengine.drives import Mount
from steamengine.util import GB, Log


class Clock:
    """Time that only moves when the job sleeps; each sleep also lets "Steam" take a step."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0
        self.steps: list[Callable[[], None]] = []
        self.on_sleep: Callable[[], None] | None = None

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if seconds >= install.ROUND_SEC and self.steps:
            self.steps.pop(0)()
        if self.on_sleep:
            self.on_sleep()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    return clock


def tf2_info(size: int = 2 * GB, oslist: str = "windows,linux") -> dict[str, Any]:
    return {
        "installdir": "Team Fortress 2",
        "name": "Team Fortress 2",
        "app": {
            "common": {"name": "Team Fortress 2", "oslist": oslist},
            "depots": {
                "441": {"config": {"oslist": "windows"}, "manifests": {"public": {"size": str(9 * GB)}}},
                "442": {"config": {"oslist": "linux"}, "manifests": {"public": {"size": str(size)}}},
                "443": {"config": {"language": "german"}, "manifests": {"public": {"size": str(GB)}}},
                "444": {"dlcappid": "459", "manifests": {"public": {"size": str(GB)}}},
                "branches": {"public": {"buildid": "1"}},
            },
        },
    }


def make_job(ctx: context.Context, clock: Clock, ids: str, tmp_path: Path, job_id: str = "j1", info: Any = None) -> install.InstallJob:
    app_ids, targets = install.parse_app_ids(ids)
    job = install.InstallJob(ctx, Log(tmp_path / "install.log"), app_ids, targets, job_id)
    job.sleep = clock.sleep
    job.app_info = lambda app_id: info
    job.library_report = lambda: None  # type: ignore[method-assign]
    return job


def states(sent: list) -> list[str]:
    return [body["state"] for _kind, topic, body, _retain in sent if topic == "steam/job"]


def test_parse_app_ids() -> None:
    assert install.parse_app_ids("440@e,570, 440@f,x,730@Z,") == (["440", "570", "730"], {"440": "E:", "730": "Z:"})
    # A hand start names a drive by the place it is mounted at (Linux has no drive letters)
    assert install.parse_app_ids("440@/mnt/games,570@/run/media/me/My Disk,730") == (
        ["440", "570", "730"],
        {"440": "/mnt/games", "570": "/run/media/me/My Disk"},
    )
    # ... also one with a comma in it; what Home Assistant sends (letters) is split as before
    assert install.parse_app_ids("440@/mnt/a,b,570@/mnt/c, d ,730,10@e") == (
        ["440", "570", "730", "10"],
        {"440": "/mnt/a,b", "570": "/mnt/c, d", "10": "E:"},
    )
    assert install.parse_app_ids("440@/mnt/a,b") == (["440"], {"440": "/mnt/a,b"})
    assert install.parse_app_ids("440,,570@e,") == (["440", "570"], {"570": "E:"})
    assert install.parse_app_ids("") == ([], {})


def test_depot_size_by_platform() -> None:
    app = tf2_info()["app"]
    # A game with Linux depots: those count, not the Windows ones; no other language, no DLC
    assert install.depot_platform(app) == "linux"
    assert install.depot_size(app, [], False) == 2 * GB
    assert install.depot_size(app, [], True) == 3 * GB
    # Installed depots always count (an update of a game installed in German)
    assert install.depot_size(app, ["443"], False) == 3 * GB
    # A Windows game (run with Proton): its Windows depots
    windows = tf2_info(oslist="windows")["app"]
    assert install.depot_platform(windows) == "windows"
    assert install.depot_size(windows, [], False) == 9 * GB
    assert install.depot_size({"depots": {}}, [], False) is None
    assert install.space_reserve(GB) == 5 * GB and install.space_reserve(100 * GB) == 10 * GB


def test_held_for_game_and_phase() -> None:
    assert install.held_for_game("Suspended", "") and install.held_for_game("Suspended", "Disabled (Suspended)")
    assert not install.held_for_game("Suspended", "Priority (Suspended)")
    assert not install.held_for_game("No Error", "")
    assert install.client_phase("Running Update,Downloading,Staging,") == "download"
    assert install.client_phase("Running Update,Verifying Staged,") == "verify"
    assert install.client_phase("Running Update,Committing,") == "commit"
    assert install.client_phase("None") is None


def test_update(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An update of an installed game: steam://validate, progress from the bytes Steam writes, the
    end from Steam's log."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    io = {"written": 0}
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, io["written"], 0))

    def started() -> None:
        fake_steam.log("AppID 440 update started : download 0/1000000000, store 0/0, reuse 0/0, delta 0/0, stage 0/2000000000 ")
        fake_steam.log("AppID 440 App update changed : Running Update,Downloading,Staging,")
        fake_steam.log("AppID 441 update started : download 0/5, stage 0/5 ")  # another game: not ours

    def half() -> None:
        io["written"] = 1_000_000_000

    def finished() -> None:
        io["written"] = 2_000_000_000
        fake_steam.log("AppID 440 App update changed : Running Update,Committing,")
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2", build="101"))

    clock.steps = [started, half, finished]
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 0
    assert ctx.client.urls == ["steam://validate/440"]  # type: ignore[attr-defined]
    assert states(sent) == ["started", "downloading", "downloading", "downloading", "installed", "done"]
    bodies = [body for _k, _t, body, _r in sent]
    assert all(body["job"] == "j1" for body in bodies)
    assert bodies[0]["appids"] == ["440"]
    assert (bodies[2]["phase"], bodies[2]["percent"], bodies[2]["total_gb"]) == ("download", 0.0, 0.93)
    assert (bodies[3]["percent"], bodies[3]["downloaded_gb"]) == (50.0, 0.47)
    assert bodies[-1] == {"state": "done", "job": "j1", "count": 1, "ok": ["440"], "failed": [], "skipped": [], "no_space": [], "game_running": [], "new": []}
    # Only the end is retained; the lock file is gone and the games are noted for a waiting copy
    assert [retain for _k, _t, _b, retain in sent] == [False] * 5 + [True]
    assert not ctx.install_lock.exists()
    assert context.read_marker(ctx.file("install_last.txt")).app_ids == ["440"]
    assert "OK: appid=440 " in (tmp_path / "install.log").read_text()


def test_progress_from_the_download_folder(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The percentage follows what lies in the download folder, also while the kernel's counter of
    the client's writes has not moved yet, and a growing folder counts as progress."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    there = {"bytes": 0}
    monkeypatch.setattr(install, "staged_bytes", lambda folder: there["bytes"] if folder.endswith("/downloading/440") else 0)

    def started() -> None:
        fake_steam.log("AppID 440 update started : download 0/1000000000, store 0/0, reuse 0/0, delta 0/0, stage 0/2000000000 ")
        fake_steam.log("AppID 440 App update changed : Running Update,Downloading,Staging,")
        there["bytes"] = 500_000_000

    def more() -> None:
        there["bytes"] = 1_500_000_000

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [started, more, finished]
    assert make_job(ctx, clock, "440", tmp_path, info=tf2_info()).run() == 0
    assert [body["percent"] for _k, _t, body, _r in sent if body["state"] == "downloading"] == [0, 25.0, 75.0]

    # Steam reserved room for the files first: their sizes say nothing, the folder is not used
    sent.clear()
    fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)

    def started_reserved() -> None:
        fake_steam.log("AppID 440 preallocated 120 files (1900 MB) ")
        started()

    clock.steps = [started_reserved, more, finished]
    assert make_job(ctx, clock, "440", tmp_path, info=tf2_info()).run() == 0
    assert [body["percent"] for _k, _t, body, _r in sent if body["state"] == "downloading"] == [0, 0.0, 0.0]


def test_staged_bytes(tmp_path: Path) -> None:
    folder = tmp_path / "downloading" / "440"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.bin").write_bytes(b"x" * 200_000)
    (folder / "sub" / "b.bin").write_bytes(b"x" * 100_000)
    assert install.staged_bytes(str(folder)) == 300_000
    assert install.staged_bytes(str(tmp_path / "missing")) == 0


def test_update_waits_for_a_client_that_has_not_signed_in(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a start of the PC the client runs but is not signed in yet (with the screen off it
    never gets there): the job switches the screen on and waits before it sends steam://validate."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    log = fake_steam.root / "logs" / "connection_log.txt"
    log.write_text("[2026-11-21 16:00:00] [Logged On, 4, 7] [U:1:1] RecvMsgClientLogOnResponse() : processing complete\n[2027-01-15 08:00:00] Client version: 1\n")
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.client_start_time() is not None
    urls_when_signed_in: list[int] = []

    def sign_in_later() -> None:
        # the screen was switched on three times by then: only now the client signs in
        if ctx.client.wakes == 3 and "[2099" not in log.read_text():  # type: ignore[attr-defined]
            urls_when_signed_in.append(len(ctx.client.urls))  # type: ignore[attr-defined]
            with open(log, "a") as f:
                f.write("[2099-01-01 00:00:00] [Logged On, 4, 7] [U:1:1] RecvMsgClientLogOnResponse() : processing complete\n")

    clock.on_sleep = sign_in_later

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [finished]
    assert job.run() == 0
    # Nothing was sent to the client before it had signed in
    assert urls_when_signed_in == [0] and ctx.client.urls == ["steam://validate/440"]  # type: ignore[attr-defined]
    assert "has not signed in yet" in (tmp_path / "install.log").read_text()
    assert job.client_start_time() is None


def test_update_when_the_client_ignores_validate(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Steam in Big Picture mode takes steam://validate and does nothing: the job asks for the
    update in the manifest and restarts the client instead. A time Steam had put the update off
    to goes from the manifest: until then the client would leave the game alone."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED, extra='\t"ScheduledAutoUpdate"\t\t"1797069415"\n')
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    ctx.client.on_url = None  # type: ignore[attr-defined]
    seen: dict[str, Any] = {}

    def at_start() -> None:
        # The client takes the update up as soon as it runs, and a game without changes is done
        # at once: all of it is in the log before the job has seen the client sign in
        seen["flags"] = int(manifest.read_text().split('"StateFlags"')[1].split('"')[1])
        seen["planned"] = manifest.read_text().split('"ScheduledAutoUpdate"')[1].split('"')[1]
        fake_steam.log("AppID 440 has no changes, 1 active: 441 (1), 1 target: 441 (1),")
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    ctx.client.on_start = at_start  # type: ignore[attr-defined]
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    began = clock.now
    assert job.run() == 0
    assert clock.now - began < 120
    assert ctx.client.urls == ["steam://validate/440"] and ctx.client.calls == ["stop", "start"]  # type: ignore[attr-defined]
    assert seen["flags"] == steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED | steam.UPDATE_STARTED
    assert seen["planned"] == "0" and "ScheduledAutoUpdate=1797069415" in (tmp_path / "install.log").read_text()
    assert '"installdir"\t\t"Team Fortress 2"' in manifest.read_text()
    assert sent[-1][2]["ok"] == ["440"] and sent[-1][2]["new"] == []
    assert "did not act on steam://validate" in (tmp_path / "install.log").read_text()

    # While a game runs the client cannot be restarted: the game waits in Home Assistant
    sent.clear()
    ctx.client.calls.clear()  # type: ignore[attr-defined]
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 570)
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 1
    assert sent[-1][2]["game_running"] == ["440"] and ctx.client.calls == []  # type: ignore[attr-defined]


def test_first_install(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A first install: the client is closed, the manifest written into Steam's default library,
    the client started again."""
    fake_steam.add_game("570", "Dota 2")  # gives the manifest its owner
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    manifest = fake_steam.root / "steamapps" / "appmanifest_440.acf"
    seen: dict[str, Any] = {}

    def started() -> None:
        seen["text"] = manifest.read_text()
        seen["client_running"] = ctx.client.running()
        fake_steam.log("AppID 440 update started : download 0/10, store 0/0, reuse 0/0, delta 0/0, stage 0/10 ")

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [started, finished]
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 0
    assert ctx.client.calls == ["stop", "start"] and ctx.client.urls == []  # type: ignore[attr-defined]
    assert seen["client_running"] is True
    assert '"StateFlags"\t\t"1026"' in seen["text"] and '"installdir"\t\t"Team Fortress 2"' in seen["text"]
    assert '"LastOwner"\t\t"76561190000000000"' in seen["text"]
    assert sent[-1][2]["new"] == ["440"] and sent[-1][2]["ok"] == ["440"]
    # The screen was switched on while the job waited for the client to sign in
    assert ctx.client.wakes >= 1  # type: ignore[attr-defined]


def test_first_install_while_steam_does_not_sign_in(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The client starts but stays signed out (seen with the screen off): the job keeps switching
    the screen on, says so in its log and ends with download_not_started."""
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    (fake_steam.root / "logs" / "connection_log.txt").write_text("")
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 1
    assert sent[-2][2]["reason_code"] == "download_not_started"
    assert ctx.client.wakes >= 10  # type: ignore[attr-defined]
    assert "has not signed in" in (tmp_path / "install.log").read_text()


def test_display_wake_command(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    for name in ("HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert steam.display_wake_command("auto") == ["kscreen-doctor", "--dpms", "on"]
    assert steam.display_wake_command("off") == []
    assert steam.display_wake_command("my-wake --now") == ["my-wake", "--now"]
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "Hyprland")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "x")
    assert steam.display_wake_command("") == ["hyprctl", "dispatch", "dpms", "on"]
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert steam.display_wake_command("auto") == []


def test_first_install_to_a_drive(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    steam.read_libraries(ctx.steam_root, ctx.drives)  # the letters as the agent gave them: C:, D:
    # One more drive, without a Steam library
    empty = tmp_path / "mnt" / "empty"
    empty.mkdir()
    fake_steam.mounts.append(Mount(str(empty), "ext4", "/dev/empty"))
    ctx.drives.refresh()
    assert ctx.drives.letter_of_path(str(empty)) == "E:"
    manifest = fake_steam.second / "steamapps" / "appmanifest_440.acf"

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [finished]
    before = (fake_steam.root / "config" / "libraryfolders.vdf").read_text()
    # 440 goes to the library on D:, 570 names a drive without a library, 730 one that is not there
    # A hand start may name a drive by its mount point: the job takes it as the same drive
    assert make_job(ctx, clock, f"570@{empty},730@/nowhere", tmp_path, info=tf2_info()).targets == {"570": "E:", "730": "/nowhere"}
    job = make_job(ctx, clock, "440@d,570@e,730@q", tmp_path, info=tf2_info())
    assert job.run() == 1
    end = sent[-1][2]
    assert end["state"] == "done_with_errors" and end["ok"] == ["440"] and end["failed"] == ["570", "730"]
    assert manifest.exists() and not (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()
    codes = {body["appid"]: body["reason_code"] for _k, _t, body, _r in sent if body["state"] == "error"}
    # This client never loads the new library on E:, so it is taken back: libraryfolders.vdf as
    # before, nothing left on the drive, the client running again
    assert codes == {"570": "library_not_created", "730": "drive_unavailable"}
    assert not (empty / "SteamLibrary").exists()
    for file in ("steamapps", "config"):
        assert (fake_steam.root / file / "libraryfolders.vdf").read_text() == before
    assert ctx.client.running()


def test_no_space_and_game_running(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    steam.read_libraries(ctx.steam_root, ctx.drives)
    ctx.space_test.write_text("C:=3\n")
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 1
    end = sent[-1][2]
    # 2 GB of game plus the reserve of 5 GB do not fit into 3 GB
    assert end["no_space"] == [{"appid": "440", "needed_gb": 7.0, "free_gb": 3.0, "drive": "C:"}]
    assert states(sent) == ["started", "skipped", "done_with_errors"]
    assert sent[1][2]["reason_code"] == "no_space" and not (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()

    # A game runs: a first install would need to restart Steam
    sent.clear()
    ctx.space_test.unlink()
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 570)
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 1
    end = sent[-1][2]
    assert end["game_running"] == ["440"] and end["game_appid"] == "570" and end["failed"] == []
    assert ctx.client.calls == []  # type: ignore[attr-defined]


def test_steam_never_starts_the_download(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Steam does not take a game (not owned, offline): the job gives up after 5 minutes and takes
    its manifest back, so it does not look like a download for ever."""
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    began = clock.now
    assert job.run() == 1
    assert sent[-2][2]["reason_code"] == "download_not_started"
    assert 300 < clock.now - began < 400
    assert not (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()
    # Closed for the manifest, started, closed to take it back, started again
    assert ctx.client.calls == ["stop", "start", "stop", "start"] and ctx.client.running()  # type: ignore[attr-defined]


def test_steam_error_and_held_for_a_game(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))

    def failing() -> None:
        fake_steam.log("AppID 440 update canceled : Disk write failure (Disk Write Failure)")
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result Disk Write Failure, state 0x6) ")

    clock.steps = [failing]
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    began = clock.now
    assert job.run() == 1
    error = sent[-2][2]
    assert error["reason_code"] == "steam_error" and "Disk Write Failure" in error["reason"]
    assert 600 < clock.now - began < 700

    # Somebody starts a game during the download: Steam holds it, HA sends the game again later
    sent.clear()
    running = {"id": 0}
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": running["id"])

    def held() -> None:
        running["id"] = 570
        fake_steam.log("AppID 440 update canceled : Disabled (Suspended)")
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result Suspended, state 0x6) ")

    clock.steps = [held]
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 1
    assert sent[-1][2]["game_running"] == ["440"] and sent[-1][2]["game_appid"] == "570"


def test_the_pc_slept(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hours of standby in the middle of a job count for none of the time limits."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))

    def started() -> None:
        fake_steam.log("AppID 440 update started : download 0/10, store 0/0, reuse 0/0, delta 0/0, stage 0/10 ")

    def sleep_through_the_night() -> None:
        clock.now += 8 * 3600

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [started, sleep_through_the_night, lambda: None, finished]
    assert make_job(ctx, clock, "440", tmp_path, info=tf2_info()).run() == 0
    assert "the PC slept" in (tmp_path / "install.log").read_text()


def test_update_without_app_info_and_unknown_game(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [finished]
    # api.steamcmd.net is down: the installed game is updated all the same, the new one is not installed
    job = make_job(ctx, clock, "440,999", tmp_path, info=None)
    assert job.run() == 1
    end = sent[-1][2]
    assert end["ok"] == ["440"] and end["failed"] == ["999"]
    assert [b["reason_code"] for _k, _t, b, _r in sent if b["state"] == "error"] == ["install_folder_unknown"]
    # A game Steam works on already is left to Steam
    sent.clear()
    fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_RUNNING | steam.DOWNLOADING)
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    assert job.run() == 0
    assert sent[-1][2]["skipped"] == ["440"] and sent[1][2]["reason_code"] == "steam_busy"


def test_end_state_kept_when_mqtt_is_down(fake_steam: FakeSteam, ctx: context.Context, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from steamengine import mqtt

    def down(self: context.Context, kind: str, topic: str, payload: str, retain: bool = False) -> None:
        raise mqtt.MqttError("Cannot connect")

    monkeypatch.setattr(context.Context, "publish", down)
    fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_RUNNING)
    job = make_job(ctx, clock, "440", tmp_path, job_id="abc", info=tf2_info())
    assert job.run() == 0
    # Kept for the report, which sends it instead of 'aborted' (install.lock stays for that)
    assert '"state": "done"' in ctx.install_final.read_text() and '"job": "abc"' in ctx.install_final.read_text()
    assert ctx.install_lock.exists()
    # The next job sends it first, before its own states, and forgets it
    later: list[tuple[str, dict, bool]] = []
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: later.append((topic, json.loads(payload), retain)))
    fake_steam.add_game("570", "dota 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_RUNNING)
    make_job(ctx, clock, "570", tmp_path, job_id="def", info=tf2_info()).run()
    assert later[0][0] == "steam/job" and later[0][2] is True
    assert (later[0][1]["state"], later[0][1]["job"]) == ("done", "abc")
    assert all(body.get("job") == "def" for _topic, body, _retain in later[1:] if _topic == "steam/job")
    assert not ctx.install_final.exists()


def test_a_second_copy_leaves_the_games(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path) -> None:
    """HA sends a command again when it does not see the job start: the copy that waited for the
    job lock finds its games handled and ends quietly."""
    job = make_job(ctx, clock, "440", tmp_path, info=tf2_info())
    holder = ctx.job_lock()
    assert holder.acquire(0)

    def first_job_ends() -> None:
        context.write_marker(ctx.file("install_last.txt"), ["440"])
        os.utime(ctx.file("install_last.txt"), (clock.now + 100, clock.now + 100))
        job.started_at = clock.now
        holder.release()

    clock.on_sleep = None
    real_acquire = job.ctx.job_lock

    class Lock:
        def __init__(self) -> None:
            self.inner = real_acquire()
            self.tries = 0

        def acquire(self, timeout: float = 0) -> bool:
            self.tries += 1
            if self.tries == 2:
                first_job_ends()
            return self.inner.acquire(0)

        def release(self) -> None:
            self.inner.release()

    ctx.job_lock = lambda: Lock()  # type: ignore[method-assign,assignment]
    assert job.run() == 0
    assert sent == []
    assert "Skipped: the job that just ended had these games" in (tmp_path / "install.log").read_text()


def test_marker_of_a_running_job(tmp_path: Path) -> None:
    """install.lock names a running job only while its process is one of ours and older than the
    file (a PID is used again after a restart)."""
    import subprocess
    import sys
    import time

    marker = tmp_path / "install.lock"
    marker.write_text("999999\n440,570\n3f9a0c1e\n")
    found = context.read_marker(marker)
    assert (found.pid, found.app_ids, found.job, found.running) == (999999, ["440", "570"], "3f9a0c1e", False)
    ours = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "steamengine"])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        time.sleep(0.2)
        marker.write_text(f"{ours.pid}\n440\nBAD JOB ID\n")
        found = context.read_marker(marker)
        assert found.running and found.job == ""
        # Its age comes from its start time, not from the time stamp of its /proc entry
        assert abs(context.process_start(ours.pid) - time.time()) < 10
        marker.write_text(f"{other.pid}\n440\n\n")
        assert not context.read_marker(marker).running
        # A process that started after the file was written is not the job it names
        marker.write_text(f"{ours.pid}\n440\n\n")
        os.utime(marker, (time.time() - 3600, time.time() - 3600))
        assert not context.read_marker(marker).running
    finally:
        ours.kill()
        other.kill()
    assert context.read_marker(tmp_path / "missing").pid == 0


# --- uninstall ------------------------------------------------------------------------------------


def run_uninstall(ctx: context.Context, tmp_path: Path, app_id: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(uninstall.time, "sleep", lambda seconds: None)
    return uninstall.UninstallJob(ctx, Log(tmp_path / "uninstall.log"), app_id).run()


def test_remove_folder_does_not_follow_links(tmp_path: Path) -> None:
    keep = tmp_path / "saves"
    keep.mkdir()
    (keep / "save.dat").write_text("precious")
    game = tmp_path / "game"
    (game / "sub").mkdir(parents=True)
    (game / "sub" / "file").write_text("x")
    (game / "linked").symlink_to(keep)
    locked = game / "readonly"
    locked.mkdir()
    (locked / "file").write_text("x")
    os.chmod(locked, 0o500)
    # A folder that cannot even be opened, with one of the same kind inside
    closed = game / "closed"
    (closed / "inner").mkdir(parents=True)
    (closed / "inner" / "file").write_text("x")
    os.chmod(closed / "inner", 0o000)
    os.chmod(closed, 0o000)
    assert uninstall.remove_folder(str(game), retry_sec=0) == ""
    assert not game.exists() and (keep / "save.dat").read_text() == "precious"
    # A folder that is a link itself: only the link goes
    link = tmp_path / "link"
    link.symlink_to(keep)
    assert uninstall.remove_folder(str(link)) == ""
    assert not link.is_symlink() and keep.exists()
    assert uninstall.remove_folder(str(tmp_path / "nothing")) == ""


def test_uninstall(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = fake_steam.add_game("440", "Team Fortress 2")
    apps = fake_steam.root / "steamapps"
    (apps / "shadercache" / "440").mkdir(parents=True)
    (apps / "workshop" / "content" / "440").mkdir(parents=True)
    (apps / "workshop" / "appworkshop_440.acf").write_text('"AppWorkshop"\n{\n}\n')
    (apps / "compatdata" / "440").mkdir(parents=True)
    assert run_uninstall(ctx, tmp_path, "440", monkeypatch) == 0
    assert not manifest.exists() and not (apps / "common" / "Team Fortress 2").exists()
    assert not (apps / "shadercache" / "440").exists() and not (apps / "workshop" / "content" / "440").exists()
    assert not (apps / "workshop" / "appworkshop_440.acf").exists()
    assert ctx.client.calls == ["stop", "start"]  # type: ignore[attr-defined]
    _kind, topic, body, retain = sent[-1]
    assert (topic, retain) == ("steam/uninstall", False)
    assert body["state"] == "ok" and body["name"] == "Team Fortress 2" and body["reason_code"] is None and body["reason"] is None and body["free_gb"] > 0
    assert set(body) == {"appid", "name", "state", "reason_code", "reason", "free_gb"}
    assert "OK: appid=440 " in (tmp_path / "uninstall.log").read_text()
    # The Proton folder (saves of a Windows game) stays ...
    assert (apps / "compatdata" / "440").exists()
    # ... unless the settings say it goes too
    fake_steam.add_game("440", "Team Fortress 2")
    (apps / "compatdata" / "440" / "pfx").mkdir()
    ctx.settings.delete_proton_prefix = True
    assert run_uninstall(ctx, tmp_path, "440", monkeypatch) == 0
    assert not (apps / "compatdata" / "440").exists() and (apps / "compatdata").exists()


@pytest.mark.parametrize(
    ("prepare", "code"),
    [
        ("nothing", "not_installed"),
        ("busy", "steam_busy"),
        ("cut_off", "steam_busy"),
        ("shared", "shared_folder"),
        ("link", "unexpected_folder"),
        ("odd_folder", "unexpected_folder"),
        ("game", "game_running"),
        ("program", "game_running"),
        ("install_job", "job_running"),
        ("offline", "drive_unavailable"),
    ],
)
def test_uninstall_refused(prepare: str, code: str, fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = None
    if prepare != "nothing":
        fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | (steam.DOWNLOADING if prepare == "busy" else 0))
    game_dir = fake_steam.root / "steamapps" / "common" / "Team Fortress 2"
    if prepare == "shared":
        fake_steam.add_game("441", "TF2 Tools", "Team Fortress 2")
    elif prepare == "link":
        (game_dir / "game.bin").unlink()
        game_dir.rmdir()
        game_dir.symlink_to(tmp_path)
    elif prepare == "odd_folder":
        fake_steam.add_game("440", "Team Fortress 2", "../..")
    elif prepare == "cut_off":
        # Steam writes the manifest right now: the text ends in StateFlags
        manifest = fake_steam.root / "steamapps" / "appmanifest_440.acf"
        text = manifest.read_text()
        manifest.write_text(text[: text.index('"StateFlags"') + 15])
    elif prepare == "game":
        monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 570)
    elif prepare == "program":
        monkeypatch.setattr(steam, "folder_processes", lambda folder, proc="/proc": [steam.Proc(5, "/x/tool", ("tool",))])
    elif prepare == "install_job":
        # An install job holds the job lock: answered at once, not waited for
        lock = ctx.job_lock()
        assert lock.acquire(0)
        monkeypatch.setattr(context, "read_marker", lambda path, proc="/proc": context.Marker(4711, ["570"], "", True))
    elif prepare == "offline":
        os.rename(fake_steam.root / "steamapps" / "appmanifest_440.acf", fake_steam.second / "steamapps" / "appmanifest_440.acf")
        steam.read_libraries(ctx.steam_root, ctx.drives)
        fake_steam.write_folders({1: ["440"]})
        fake_steam.mounts.pop()
        os.rename(fake_steam.second, str(fake_steam.second) + ".away")
    assert run_uninstall(ctx, tmp_path, "440", monkeypatch) == 1
    if lock:
        lock.release()
    body = sent[-1][2]
    assert (body["state"], body["reason_code"]) == ("error", code)
    assert body["reason"] is None or isinstance(body["reason"], str)
    # Nothing was deleted and the client was not touched
    assert ctx.client.calls == []  # type: ignore[attr-defined]
    if prepare not in ("nothing", "link", "offline", "odd_folder"):
        assert (game_dir / "game.bin").exists()


def test_a_pause_after_the_client_was_stopped(fake_steam: FakeSteam, ctx: context.Context, clock: Clock, tmp_path: Path) -> None:
    """As every job (and install.ps1): the client gets 3 s to let go of its files once it has
    exited, and no pause when it did not run."""
    job = make_job(ctx, clock, "440", tmp_path)
    pauses: list[float] = []
    job.sleep = pauses.append  # type: ignore[assignment]
    assert job.stop_client() and pauses == [3]
    assert ctx.client.calls == ["stop"]  # type: ignore[attr-defined]
    assert job.stop_client() and pauses == [3]


def test_install_gives_up_when_another_job_keeps_the_lock(fake_steam: FakeSteam, ctx: context.Context, sent: list, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An uninstall or a move that does not end: the games are reported as not installed
    (job_running), not left waiting for ever."""
    fake_steam.add_game("440", "Team Fortress 2", flags=steam.FULLY_INSTALLED | steam.UPDATE_RUNNING)
    holder = ctx.job_lock()
    assert holder.acquire(0)
    monkeypatch.setattr(install, "JOB_LOCK_WAIT_SEC", 0)
    job = make_job(ctx, clock, "440", tmp_path, job_id="abc", info=tf2_info())
    assert job.run() == 1
    holder.release()
    end = sent[-1][2]
    assert (end["state"], end["reason_code"], end["failed"], end["job"]) == ("done_with_errors", "job_running", ["440"], "abc")
    assert ctx.client.calls == [] and ctx.client.urls == []  # type: ignore[attr-defined]


def test_manifests_left_by_an_earlier_job(fake_steam: FakeSteam, ctx: context.Context, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A manifest a job wrote for a first install and could not take back goes with the next job,
    but only one Steam never took on, and not while a game runs."""
    apps = fake_steam.root / "steamapps"
    unused = apps / "appmanifest_570.acf"
    taken = apps / "appmanifest_730.acf"
    unused.write_text(manifest_text("570", "dota 2", "dota 2", flags=install.NEW_MANIFEST_FLAGS))
    taken.write_text(manifest_text("730", "Counter-Strike 2", "cs2", flags=install.NEW_MANIFEST_FLAGS, extra='\t"BytesToDownload"\t\t"5000"\n'))
    away = tmp_path / "unplugged" / "steamapps" / "appmanifest_440.acf"
    job = make_job(ctx, clock, "440", tmp_path)
    entries = f"570|{unused}\n730|{taken}\n440|{away}\nnot an entry\n"
    job.pending_cleanup.write_text(entries)
    # While a game runs nothing is touched
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 620)
    job.clear_pending_manifests()
    assert unused.exists() and job.pending_cleanup.read_text() == entries and ctx.client.calls == []  # type: ignore[attr-defined]
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 0)
    job.clear_pending_manifests()
    # Only the unused one went, with the client closed for it and started again
    assert not unused.exists() and taken.exists()
    assert ctx.client.calls == ["stop", "start"]  # type: ignore[attr-defined]
    # The one on a drive that is not there stays noted for a later job; the one Steam took is forgotten
    assert job.pending_cleanup.read_text() == f"440|{away}\n"
