"""Steam's libraries, what it runs, the agent's state and the library report."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from conftest import REAL_RUNNING_APPS, FakeSteam

from steamengine import agent, context, plugins, report, steam, telemetry
from steamengine.config import Names
from steamengine.util import Log


def fake_proc(tmp: Path, procs: dict[int, tuple[int, str, list[str]]]) -> str:
    """A /proc with the given processes: pid -> (parent, program, arguments)."""
    root = tmp / "proc"
    for pid, (ppid, exe, argv) in procs.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        (d / "stat").write_text(f"{pid} ({os.path.basename(exe)} x) S {ppid} 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 {1000 + pid} 0 0\n")
        (d / "exe").symlink_to(exe)
        (d / "cwd").symlink_to("/")
    return str(root)


def test_tools_are_no_games() -> None:
    assert steam.is_tool("1493710", "Proton Experimental")
    assert steam.is_tool("999", "Proton 11.0")
    assert steam.is_tool("999", "Steam Linux Runtime 5.0 (whatever)")
    assert steam.is_tool("228980", "")
    assert not steam.is_tool("4915450", "Grim Reach Idle")
    assert not steam.is_tool("1", "Proton Pulse Plus")


def test_processes_and_running_apps(tmp_path: Path) -> None:
    proc = fake_proc(
        tmp_path,
        {
            10: (1, "/usr/bin/bash", ["/bin/bash", "/home/u/.local/share/Steam/steam.sh"]),
            11: (10, "/home/u/.local/share/Steam/ubuntu12_32/steam", ["steam", "-silent"]),
            12: (11, "/home/u/.local/share/Steam/ubuntu12_64/steamwebhelper", ["steamwebhelper"]),
            20: (11, "/home/u/.local/share/Steam/ubuntu12_32/reaper", ["/home/u/.local/share/Steam/ubuntu12_32/reaper", "SteamLaunch", "AppId=440", "--", "/x/hl2.sh"]),
            21: (20, "/games/common/Team Fortress 2/hl2_linux", ["/games/common/Team Fortress 2/hl2_linux", "-game", "tf"]),
            22: (21, "/usr/bin/wine64-preloader", ["wine64-preloader", "Z:\\games\\common\\Other Game\\game.exe"]),
        },
    )
    assert steam.client_pids(proc) == [11]
    assert steam.client_running(proc)
    assert steam.running_apps(proc) == {"440": 20}
    assert steam.running_app_id(proc) == 440
    assert steam.children_of(20, proc) == [21, 22]
    assert [p.pid for p in steam.folder_processes("/games/common/Team Fortress 2", proc)] == [21]
    # A Windows game under Proton: the program is Wine, the game is its argument
    assert [p.pid for p in steam.folder_processes("/games/common/Other Game", proc)] == [22]
    assert steam.folder_processes("/games/common/Team", proc) == []
    assert steam.client_io(proc) is None
    (Path(proc) / "11" / "io").write_text("rchar: 5\nwchar: 9\nread_bytes: 4096\nwrite_bytes: 8192\n")
    assert steam.client_io(proc) == (11, 8192, 4096)
    # A second process of the client (as on Bazzite): its bytes count too
    second = Path(proc) / "13"
    second.mkdir()
    (second / "cmdline").write_bytes(b"steam\0")
    (second / "exe").symlink_to("/home/u/.local/share/Steam/steamrt64/steam")
    (second / "io").write_text("read_bytes: 4\nwrite_bytes: 8\n")
    assert steam.client_io(proc) == (11, 8200, 4100)


def test_libraries(fake_steam: FakeSteam, ctx: context.Context) -> None:
    fake_steam.add_game("440", "Team Fortress 2")
    fake_steam.add_game("570", "Dota 2", library=fake_steam.second)
    fake_steam.write_folders({0: ["440"], 1: ["570"]})
    libs = steam.read_libraries(ctx.steam_root, ctx.drives)
    assert [(lib.path, lib.letter, lib.ready, lib.index, lib.app_ids) for lib in libs] == [
        (str(fake_steam.root), "C:", True, 0, ["440"]),
        (str(fake_steam.second), "D:", True, 1, ["570"]),
    ]
    assert steam.find_game(libs, "570").library is libs[1]
    assert steam.find_game(libs, "1").manifest is None
    assert steam.drive_library(libs, "D:") is libs[1]
    assert steam.drive_library(libs, "E:") is None
    # No star read: the main folder counts, and says so
    default = steam.default_library(ctx.steam_root, libs)
    assert default.library is libs[0] and default.from_star and default.index == 0
    (fake_steam.root / "userdata" / "42" / "config" / "localconfig.vdf").write_text('"UserLocalConfigStore"\n{\n\t"LastInstallFolderIndex"\t\t"1"\n}\n')
    assert steam.default_library(ctx.steam_root, libs).library is libs[1]
    # The second drive is unplugged: Steam still lists the library and its game
    fake_steam.mounts.pop()
    os.rename(fake_steam.second, str(fake_steam.second) + ".away")
    ctx.drives.refresh()
    libs = steam.read_libraries(ctx.steam_root, ctx.drives)
    assert (libs[1].drive_ready, libs[1].ready, libs[1].letter) == (False, False, "D:")
    assert steam.find_game(libs, "570").offline_library is libs[1]


def test_libraries_unreadable_while_steam_writes(fake_steam: FakeSteam, ctx: context.Context) -> None:
    (fake_steam.root / "steamapps" / "libraryfolders.vdf").write_text('"libraryfolders"\n{\n\t"0"\n\t{\n')
    try:
        steam.read_libraries(ctx.steam_root, ctx.drives, tries=2, pause=0)
    except OSError as err:
        assert "not readable" in str(err)
    else:
        raise AssertionError("an incomplete libraryfolders.vdf must not give a list")


def test_shared_install_dir(fake_steam: FakeSteam) -> None:
    fake_steam.add_game("10", "Game", "Shared")
    fake_steam.add_game("11", "Game Editor", "Shared")
    fake_steam.add_game("12", "Other", "Other")
    apps = str(fake_steam.root / "steamapps")
    assert steam.shared_install_dir(apps, "10", "Shared") == ("11", "Game Editor", "")
    assert steam.shared_install_dir(apps, "12", "Other") is None
    (fake_steam.root / "steamapps" / "appmanifest_13.acf").write_text('"AppState"\n{\n')
    unclear = steam.shared_install_dir(apps, "12", "Other", tries=1)
    assert unclear is not None and unclear[0] == "13" and "installdir" in unclear[2]


def test_manifests_gone() -> None:
    known = {"/a": ["1", "2"], "/b": ["3"], "/c": ["4"]}
    # /a lost a game, /b cannot be read right now (kept), /c is no longer listed (gone)
    gone, remember = agent.manifests_gone(known, {"/a": ["1"]}, ["/a", "/b"])
    assert sorted(gone) == ["2", "4"]
    assert remember == {"/a": ["1"], "/b": ["3"]}
    assert agent.manifests_gone(None, {"/a": ["1"]}, ["/a"]) == ([], {"/a": ["1"]})


def test_command_patterns() -> None:
    assert agent._INSTALL.fullmatch("install:3f9a0c1e:440@e,570").groups() == ("3f9a0c1e", "440@e,570")
    assert agent._INSTALL.fullmatch("install:440,570,").groups() == (None, "440,570")
    for bad in ("install:", "install:440@ee", "install:440@/tmp", "install:44 0", "install:x:y:440"):
        assert not agent._INSTALL.fullmatch(bad)
    assert agent._MOVE.fullmatch("move:440@e").groups() == ("440", "e")
    assert not agent._MOVE.fullmatch("move:440@/home")
    assert agent._RUN.fullmatch("run:my_backup:a=1;b").groups() == ("my_backup", "a=1;b")
    assert not agent._RUN.fullmatch("run:my backup")
    assert not agent._RUN.fullmatch("run:x:$(reboot)")
    assert not agent._LAUNCH.fullmatch("launch:440 --evil")


def test_agent_state(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path) -> None:
    fake_steam.add_game("440", "Team Fortress 2")
    fake_steam.add_game("570", "Dota 2", library=fake_steam.second, flags=steam.FULLY_INSTALLED | steam.UPDATE_REQUIRED | steam.DOWNLOADING)
    fake_steam.add_game("730", "Counter-Strike 2", library=fake_steam.second, flags=steam.UPDATE_REQUIRED | steam.UPDATE_STARTED)
    # Steam writes to downloading/<appid> of a game it only shows as queued
    (fake_steam.second / "steamapps" / "downloading" / "730").mkdir(parents=True)
    (fake_steam.second / "steamapps" / "downloading" / "730" / "chunk").write_text("x")
    a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
    scan = a._scan()
    assert scan["downloading"] == ["570", "730"]
    assert scan["ids_by_lib"] == {str(fake_steam.root): ["440"], str(fake_steam.second): ["570", "730"]}
    state = a._state(scan)
    assert [d["drive"] for d in state["drives"]] == ["C:", "D:"]
    assert state["drives"][0]["default"] is True and state["drives"][1]["default"] is False
    assert state["drives"][1]["library"] == str(fake_steam.second)
    assert state["steam_downloading"] == "ON" and state["game_running"] == "OFF" and state["game_appid"] == 0
    assert state["free_gb"] == max(d["free_gb"] for d in state["drives"])
    # Only drives with a library count for it (PROTOCOL.md), not an empty disk that is offered
    empty = {**state["drives"][0], "drive": "E:", "free_gb": state["free_gb"] + 500, "library": None, "default": False}
    assert a._state({**scan, "drives": [*scan["drives"], empty]})["free_gb"] == state["free_gb"]
    assert state["space_reserve"] == {"share": 0.1, "min_gb": 5}
    assert set(state) == {"steam_running", "steam_downloading", "downloading_appids", "steam_moving", "game_running", "game_appid", "free_gb", "drives", "space_reserve", "busy"}
    json.dumps(state)


def test_plugins(tmp_path: Path) -> None:
    file = tmp_path / "plugins.ini"
    file.write_text(
        "[command:my_backup]\nrun = /bin/backup.sh --quick 'two words'\n"
        "[command:bad-name]\nrun = /bin/true\n"
        "[command:empty]\n"
        "[busy:my_backup]\nprocesses = rsync, restic\nafter_sec = 60\n"
        "[busy:nothing]\n"
        "[other]\nx = 1\n"
    )
    lines: list[str] = []
    found = plugins.load(file, Names(""), lines.append)
    assert found.commands == {"my_backup": ["/bin/backup.sh", "--quick", "two words"]}
    assert found.busy == {"my_backup": (["rsync", "restic"], 60)}
    # A mistake keeps its entity: all names in the file are declared
    assert len(found.declared) == 5 and len(lines) == 4
    proc = fake_proc(tmp_path, {5: (1, "/usr/bin/rsync", ["rsync", "-a"])})
    busy = plugins.BusyState()
    assert busy.collect(found, proc) == {"my_backup": "ON"}
    assert busy.collect(found, str(tmp_path / "empty")) == {"my_backup": "ON"}  # after_sec
    assert plugins.BusyState().collect(found, str(tmp_path / "empty")) == {"my_backup": "OFF"}
    file.write_text("not an ini file")
    assert plugins.load(file, Names(""), lines.append).readable is False


def test_network_rate(tmp_path: Path) -> None:
    route = tmp_path / "route"
    route.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
        "wlan0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        "wlan0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
    )
    stats = tmp_path / "net" / "wlan0" / "statistics"
    stats.mkdir(parents=True)
    (stats / "rx_bytes").write_text("1000\n")
    (stats / "tx_bytes").write_text("500\n")
    assert telemetry.default_interface(str(route)) == "wlan0"
    rate = telemetry.NetworkRate(str(route), str(tmp_path / "net"))
    assert rate.measure() is None and rate.adapter == "wlan0"
    route.write_text("Iface\tDestination\n")
    assert rate.measure() is None and rate.adapter is None and rate.problem


def test_report(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    staged = '\t"StagedDepots"\n\t{\n\t\t"4401"\n\t\t{\n\t\t\t"manifest"\t\t"999"\n\t\t}\n\t}\n'
    fake_steam.add_game("440", "Team Fortress 2", extra=staged, size=3 * 1024**3)
    fake_steam.add_game("570", "dota 2", library=fake_steam.second)
    fake_steam.add_game("1493710", "Proton Experimental", "Proton - Experimental")
    fake_steam.add_game("4183110", "Steam Linux Runtime 4.0", "SteamLinuxRuntime_4")
    fake_steam.write_folders({0: ["440", "1493710"], 1: ["570"]})
    (fake_steam.root / "userdata" / "42" / "config" / "localconfig.vdf").write_text(
        # As Steam writes it: the apps four blocks down, an app with a block of its own before the
        # value, and an app ID that shows up elsewhere in the file with another number
        '"UserLocalConfigStore"\n{\n\t"friends"\n\t{\n\t\t"570"\n\t\t{\n\t\t\t"LastPlayed"\t\t"1760000000"\n\t\t}\n\t}\n'
        '\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n'
        '\t\t\t\t\t"440"\n\t\t\t\t\t{\n\t\t\t\t\t\t"cloud"\n\t\t\t\t\t\t{\n\t\t\t\t\t\t\t"last_sync_state"\t\t"synchronized"\n\t\t\t\t\t\t}\n'
        '\t\t\t\t\t\t"LastPlayed"\t\t"1750000000"\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n'
    )
    log = Log(tmp_path / "report.log")
    assert report.run(ctx, log) == 0
    by_topic = {topic: (body, retain) for _kind, topic, body, retain in sent}
    # The depots go out before the library, and only the installed ones (not the staged update)
    assert [t for _k, t, _b, _r in sent] == ["steam/depots", "steam/library", "steam/history"]
    assert by_topic["steam/depots"] == ({"440": {"4401": "111"}, "570": {"5701": "111"}}, True)
    library = by_topic["steam/library"][0]
    assert library["count"] == 2
    assert [(g["appid"], g["drive"], g["size_mb"]) for g in library["games"]] == [("570", "D:", 1024), ("440", "C:", 3072)]
    assert library["games"][1]["last_played"] == datetime.fromtimestamp(1750000000).strftime("%Y-%m-%d") and library["games"][0]["last_played"] == ""
    history = by_topic["steam/history"][0]
    assert history["total"] == 2 and {e["kind"] for e in history["entries"]} == {"updated"}

    # An update Steam made by itself, an install by a Steam Engine job, and a game on a drive that
    # is not there right now
    sent.clear()
    fake_steam.add_game("440", "Team Fortress 2", build="101")
    fake_steam.add_game("620", "Portal 2")
    Log(ctx.file("install.log"))("OK: appid=620 installed/updated by the Steam client.")
    fake_steam.mounts.pop()
    os.rename(fake_steam.second, str(fake_steam.second) + ".away")
    ctx.drives.refresh()
    assert report.run(ctx, log) == 0
    by_topic = {topic: body for _kind, topic, body, _retain in sent}
    games = {g["appid"]: g for g in by_topic["steam/library"]["games"]}
    assert games["570"]["unavailable"] is True and games["570"]["drive"] == "D:"
    assert "unavailable" not in games["440"]
    new = {(e["appid"], e["kind"], e["source"], e["old_build"], e["new_build"]) for e in by_topic["steam/history"]["entries"][:2]}
    assert new == {("440", "updated", "steam", "100", "101"), ("620", "installed", "ha", "", "100")}
    # ... and it is not reported as removed
    assert all(e["kind"] != "removed" for e in by_topic["steam/history"]["entries"])


def test_report_interrupted_job(ctx: context.Context, sent: list, tmp_path: Path) -> None:
    # install.lock of a job that no longer runs: reported as aborted, with its job ID
    ctx.install_lock.write_text("999999\n440,570\n3f9a0c1e\n")
    report.check_interrupted_job(ctx, Log(tmp_path / "report.log"))
    assert sent == [("job-check", "steam/job", {"state": "aborted", "job": "3f9a0c1e", "reason": "The job was interrupted (PC off or job stopped). Start it again."}, True)]
    assert not ctx.install_lock.exists()
    # An end state the job could not send goes out instead
    sent.clear()
    ctx.install_lock.write_text("999999\n440\n\n")
    ctx.install_final.write_text('{"state": "done", "ok": ["440"]}')
    report.check_interrupted_job(ctx, Log(tmp_path / "report.log"))
    assert sent == [("job-check", "steam/job", {"state": "done", "ok": ["440"]}, True)]
    assert not ctx.install_final.exists()
    # While a job holds the job lock nothing is reported
    sent.clear()
    ctx.install_lock.write_text("999999\n440\n\n")
    lock = ctx.job_lock()
    assert lock.acquire(0)
    report.check_interrupted_job(ctx, Log(tmp_path / "report.log"))
    lock.release()
    assert sent == [] and ctx.install_lock.exists()


def test_close_games_with_real_processes(ctx: context.Context, tmp_path: Path, monkeypatch) -> None:
    """close_games ends what runs below Steam's launcher, by force when asked in vain, and nothing
    else. With real processes: a made-up "reaper" with a polite and a stubborn child."""
    import signal
    import subprocess
    import sys
    import time

    # The interpreter by its real path: under another name (exec -a) Python does not know its own
    # ... and not through the link of a virtual environment, with PYTHONHOME: started under another
    # name, an interpreter that finds its library from the path it was called by does not start
    python = os.path.realpath(sys.executable)
    game = (
        "import signal, subprocess, time\n"
        "subprocess.Popen(['sleep', '300'])\n"
        f"subprocess.Popen([{python!r}, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)'])\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(300)\n"
    )
    launcher = subprocess.Popen(["bash", "-c", 'exec -a /fake/ubuntu12_32/reaper "$0" -c "$1" SteamLaunch AppId=987654321 -- game', python, game], start_new_session=True, env={**os.environ, "PYTHONHOME": sys.base_prefix})
    bystander = subprocess.Popen(["sleep", "300"])
    try:
        deadline = time.time() + 5
        while time.time() < deadline and len(steam.children_of(launcher.pid)) < 2:
            time.sleep(0.05)
        time.sleep(0.3)  # the stubborn child has set its signal handler
        assert REAL_RUNNING_APPS().get("987654321") == launcher.pid
        # The real /proc, but only the made-up launcher: a game that really runs on this machine
        # is never touched
        monkeypatch.setattr(steam, "running_apps", lambda proc="/proc": {app: pid for app, pid in REAL_RUNNING_APPS(proc).items() if pid == launcher.pid})
        monkeypatch.setattr(agent, "CLOSE_GAMES_WAIT_SEC", 1)
        a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
        a._start_close_games()
        assert a._close_games is not None and len(a._close_games[0]) == 2
        end = time.time() + 10
        while a._close_games and time.time() < end:
            a._step_close_games()
            time.sleep(0.1)
        assert a._close_games is None
        children = [pid for pid in steam.children_of(launcher.pid) if (Path("/proc") / str(pid) / "cmdline").read_bytes()]
        assert children == []
        log = (tmp_path / "agent.log").read_text()
        assert "asking to close" in log and "stopped by force" in log
        # The launcher itself and a process that is no game are left alone
        assert launcher.poll() is None and bystander.poll() is None
        assert a._state_due is not None
    finally:
        for p in (launcher, bystander):
            try:
                os.killpg(p.pid, signal.SIGKILL) if p is launcher else p.kill()
            except OSError:
                pass
            p.wait()


def test_the_wait_between_rounds_holds_while_the_broker_is_away(ctx: context.Context, tmp_path: Path) -> None:
    """A connection that dropped right after it came leaves "send again" set: the wait must not end
    at once for it, round after round, until the broker is back."""
    import threading
    import time

    class Conn:
        connected = threading.Event()

    a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
    a._conn = Conn()  # type: ignore[assignment]
    a._resend.set()
    began = time.monotonic()
    a._wait_commands(1.2)
    assert time.monotonic() - began >= 1.0
    Conn.connected.set()
    began = time.monotonic()
    a._wait_commands(5)
    assert time.monotonic() - began < 1.0


def test_input_after_an_own_steam_call_is_not_reported(ctx: context.Context, tmp_path: Path, monkeypatch) -> None:
    """A client start by a job makes the desktop see input; Home Assistant must not take that for
    somebody at the PC."""
    import time

    calls = tmp_path / "own_steam_calls.txt"
    client = steam.Client(["true"], calls_file=calls)
    monkeypatch.setattr(steam, "launch_detached", lambda argv: None)
    monkeypatch.setattr(steam, "client_running", lambda proc="/proc": False)
    now = time.time()
    client.start()
    client.open_url("steam://validate/440")
    client.open_url("steam://rungameid/440", own=False)
    noted = steam.own_call_times(calls)
    assert len(noted) == 2 and all(abs(t - now) < 5 for t in noted)
    assert steam.caused_by_own_call(now + 3, noted) and steam.caused_by_own_call(now - 1, noted)
    assert not steam.caused_by_own_call(now + 60, noted) and not steam.caused_by_own_call(now - 30, noted)
    assert steam.own_call_times(tmp_path / "missing") == []

    class Source:
        name = "test"
        value = now - 600.0

        def last_input(self) -> float:
            return self.value

    ctx.client.calls_file = calls  # type: ignore[attr-defined]
    a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
    a._idle = Source()  # type: ignore[assignment]
    before = a._telemetry()["last_input"]
    Source.value = now + 3  # Steam's start shows up as input
    assert a._telemetry()["last_input"] == before
    assert "came with an own Steam call" in (tmp_path / "agent.log").read_text()
    Source.value = now + 120  # somebody really sits down later
    assert a._telemetry()["last_input"] != before


def test_report_gets_over_a_damaged_state_file_and_odd_values(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """Neither a history_state.json that is no list of games nor a manifest with a time no date can
    hold stops the library from going out, this time and every time after it."""
    fake_steam.add_game("440", "Team Fortress 2")
    odd = fake_steam.add_game("570", "dota 2", build="12ab")
    odd.write_text(odd.read_text().replace('"1700000000"', '"99999999999999999999"'))
    log = Log(tmp_path / "report.log")
    assert report.run(ctx, log) == 0
    games = {g["appid"]: g for g in sent[-2][2]["games"]}
    assert games["570"]["buildid"] == "" and games["570"]["last_played"] == "" and games["440"]["buildid"] == "100"
    for damaged in ("[1, 2]", "{ cut off"):
        ctx.file("history_state.json").write_text(damaged)
        before = len((ctx.file("history.jsonl").read_text()).splitlines())
        sent.clear()
        assert report.run(ctx, log) == 0
        assert [t for _k, t, _b, _r in sent][:2] == ["steam/depots", "steam/library"]
        # Started anew from what is installed now: no entries made up, and the file is good again
        assert len(ctx.file("history.jsonl").read_text().splitlines()) == before
        assert json.loads(ctx.file("history_state.json").read_text()) == {"440": {"buildid": "100", "name": "Team Fortress 2"}}
    assert "started anew" in (tmp_path / "report.log").read_text()
