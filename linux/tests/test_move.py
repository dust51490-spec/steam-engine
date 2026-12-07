"""A new library on a drive without one, and moving a game to another drive."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeSteam, manifest_text
from steamengine import context, drives, move, newlib, steam, vdf
from steamengine.drives import Mount
from steamengine.util import GB, Log


def loaded_line(fake: FakeSteam, steamapps: Path, count: int = 1) -> None:
    fake.log(f'Loaded {count} apps from install folder "{steamapps}\\appmanifest_*.acf".')


def empty_drive(fake: FakeSteam, ctx: context.Context, tmp_path: Path, name: str = "stick") -> Path:
    steam.read_libraries(ctx.steam_root, ctx.drives)  # the letters C: and D: first
    folder = tmp_path / "mnt" / name
    folder.mkdir()
    fake.mounts.append(Mount(str(folder), "ext4", f"/dev/{name}", "rw,nosuid,nodev,relatime"))
    ctx.drives.refresh()
    assert ctx.drives.letter_of_path(str(folder)) == "E:"  # as the agent gives it in its drives list
    return folder


def make_move(ctx: context.Context, tmp_path: Path, app_id: str, drive: str) -> move._Run:
    job = move._Run(ctx, Log(tmp_path / "move.log"), app_id, drive)
    job.sleep = lambda seconds: None
    return job


def move_messages(sent: list) -> list[dict[str, Any]]:
    return [body for _kind, topic, body, _retain in sent if topic == "steam/move"]


# --- drives ---------------------------------------------------------------------------------------


def test_mount_problem() -> None:
    def yes(path: str, mode: int) -> bool:
        return True

    good = Mount("/run/media/me/Lexar", "ext4", "/dev/sda1", "rw,nosuid,nodev,relatime")
    assert drives.mount_problem(good, yes) == ""
    assert "read-only" in drives.mount_problem(Mount("/mnt/a", "ext4", "/dev/sda1", "ro,relatime"), yes)
    assert "noexec" in drives.mount_problem(Mount("/mnt/a", "ext4", "/dev/sda1", "rw,noexec"), yes)
    assert "file system vfat" in drives.mount_problem(Mount("/mnt/a", "vfat", "/dev/sda1", "rw"), yes)
    assert "not a disk" in drives.mount_problem(Mount("/mnt/a", "nfs4", "server:/games", "rw"), yes)
    for system in ("/", "/boot", "/boot/efi", "/var/home", "/var/lib/docker"):
        assert "part of the system" in drives.mount_problem(Mount(system, "ext4", "/dev/sda1", "rw"), yes), system
    assert "cannot be written" in drives.mount_problem(good, lambda path, mode: False)


def test_drives_without_a_library(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path) -> None:
    stick = empty_drive(fake_steam, ctx, tmp_path)
    libs = steam.read_libraries(ctx.steam_root, ctx.drives)
    taken = {k for k in (ctx.drives.key_of_letter(lib.letter) for lib in libs) if k}
    assert list(ctx.drives.new_library_mounts(taken)) == ["/dev/stick"]
    mount = ctx.drives.new_library_mount("E:", taken)
    assert mount is not None and drives.new_library_path(mount) == str(stick / "SteamLibrary")
    # An old library there, or a folder with something in it: not offered
    (stick / "SteamLibrary").mkdir()
    assert ctx.drives.new_library_mounts(taken)
    (stick / "SteamLibrary" / "libraryfolder.vdf").write_text("x")
    assert not ctx.drives.new_library_mounts(taken)


# --- new library ----------------------------------------------------------------------------------


def test_new_library_is_written_and_taken_back(fake_steam: FakeSteam, tmp_path: Path) -> None:
    root = str(fake_steam.root)
    target = tmp_path / "mnt" / "stick"
    target.mkdir(parents=True)
    path = str(target / "SteamLibrary")
    before = (fake_steam.root / "config" / "libraryfolders.vdf").read_text()
    with pytest.raises(newlib.LibraryError) as refused:
        newlib.create(root, path, lambda: True)
    assert refused.value.code == "drive_not_suitable"

    lib = newlib.create(root, path, lambda: False)
    assert lib.index == 2 and lib.old_paths == sorted([root, str(fake_steam.second)])
    for file in newlib.config_files(root):
        blocks = vdf.library_blocks(Path(file).read_text())
        assert blocks is not None and [b["path"] for b in blocks] == [root, str(fake_steam.second), path]
        assert blocks[2]["contentid"] == lib.content_id and blocks[2]["index"] == 2
    assert (target / "SteamLibrary" / "steamapps").is_dir()
    assert lib.content_id in (target / "SteamLibrary" / "libraryfolder.vdf").read_text()
    assert newlib.listed(root, path) and newlib.lost_libraries(root, lib.old_paths) == []
    # A second one at the same place is refused, nothing changes
    with pytest.raises(newlib.LibraryError) as again:
        newlib.create(root, path, lambda: False)
    assert again.value.code == "drive_not_suitable"

    assert newlib.restore_config(lib) and newlib.remove_folder(lib)
    assert (fake_steam.root / "config" / "libraryfolders.vdf").read_text() == before
    assert (fake_steam.root / "steamapps" / "libraryfolders.vdf").read_text() == before
    assert not (target / "SteamLibrary").exists()


def test_new_library_keeps_files_steam_put_there(fake_steam: FakeSteam, tmp_path: Path) -> None:
    target = tmp_path / "stick"
    target.mkdir()
    lib = newlib.create(str(fake_steam.root), str(target / "SteamLibrary"), lambda: False)
    (target / "SteamLibrary" / "steamapps" / "common").mkdir()
    (target / "SteamLibrary" / "steamapps" / "appmanifest_1.acf").write_text("x")
    assert not newlib.remove_folder(lib)
    assert (target / "SteamLibrary" / "steamapps" / "appmanifest_1.acf").exists()
    assert not (target / "SteamLibrary" / "steamapps" / "common").exists()
    assert not (target / "SteamLibrary" / "libraryfolder.vdf").exists()


def test_loaded_line_as_steam_on_linux_writes_it(fake_steam: FakeSteam, tmp_path: Path) -> None:
    log = fake_steam.root / "logs" / "content_log.txt"
    apps = tmp_path / "mnt" / "stick" / "SteamLibrary" / "steamapps"
    loaded_line(fake_steam, fake_steam.root / "steamapps", 30)
    assert not newlib.wait_loaded(str(log), str(apps), 0, 2, sleep=lambda s: None)
    loaded_line(fake_steam, apps, 0)
    assert newlib.wait_loaded(str(log), str(apps), 0, 2, sleep=lambda s: None)


# --- copying --------------------------------------------------------------------------------------


def test_mirror_copies_links_and_removes_what_is_gone(tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "game").write_text("program")
    os.chmod(src / "bin" / "game", 0o755)
    (src / "data.pak").write_bytes(b"x" * 5000)
    os.symlink("bin/game", src / "start")
    os.symlink("/usr/lib/libc.so", src / "outside.so")
    dst = tmp_path / "dst"
    (dst / "old").mkdir(parents=True)
    (dst / "old" / "file").write_text("gone")
    copied: list[int] = []
    move.mirror(str(src), str(dst), copied.append, lambda: None)
    assert sum(copied) == 5007
    assert os.readlink(dst / "start") == "bin/game" and os.readlink(dst / "outside.so") == "/usr/lib/libc.so"
    assert os.access(dst / "bin" / "game", os.X_OK) and not (dst / "old").exists()
    assert move.tree_stats(str(src)) == move.tree_stats(str(dst)) == (2, 5007, 2)
    # Again: nothing is copied anew, only what changed
    (src / "data.pak").write_bytes(b"y" * 6000)
    written: list[str] = []
    real_open = open

    def spy(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "w" in mode:
            written.append(os.path.basename(file))
        return real_open(file, mode, *args, **kwargs)

    import builtins

    builtins.open = spy  # type: ignore[assignment]
    try:
        move.mirror(str(src), str(dst), lambda n: None, lambda: None)
    finally:
        builtins.open = real_open
    assert written == ["data.pak"] and (dst / "data.pak").read_bytes() == b"y" * 6000
    # A link into the folder by its full path would point to the deleted source later
    os.symlink(str(src / "bin"), src / "self")
    with pytest.raises(move.CopyError):
        move.mirror(str(src), str(dst), lambda n: None, lambda: None)


# --- the move -------------------------------------------------------------------------------------


def add_game(fake: FakeSteam, app_id: str = "440", name: str = "Team Fortress 2") -> Path:
    manifest = fake.add_game(app_id, name, size=10)
    apps = fake.root / "steamapps"
    (apps / "common" / name / "sub").mkdir()
    (apps / "common" / name / "sub" / "data").write_bytes(b"d" * 3000)
    os.symlink("sub/data", apps / "common" / name / "link")
    (apps / "workshop" / "content" / app_id / "1").mkdir(parents=True)
    (apps / "workshop" / "content" / app_id / "1" / "mod").write_text("mod")
    (apps / "workshop" / f"appworkshop_{app_id}.acf").write_text('"AppWorkshop"\n{\n\t"SizeOnDisk"\t\t"3"\n}\n')
    (apps / "compatdata" / app_id / "pfx").mkdir(parents=True)
    (apps / "compatdata" / app_id / "pfx" / "save").write_text("save")
    (apps / "shadercache" / app_id).mkdir(parents=True)
    (apps / "shadercache" / app_id / "cache").write_text("c")
    return manifest


def test_move_to_a_library(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    manifest = add_game(fake_steam)
    text = manifest.read_text()
    target = fake_steam.second / "steamapps"
    ctx.client.on_start = lambda: loaded_line(fake_steam, target)  # type: ignore[attr-defined]
    steam.read_libraries(ctx.steam_root, ctx.drives)
    assert make_move(ctx, tmp_path, "440", "d").run() == 0
    assert (target / "appmanifest_440.acf").read_text() == text and not manifest.exists()
    game = target / "common" / "Team Fortress 2"
    assert (game / "sub" / "data").read_bytes() == b"d" * 3000 and os.readlink(game / "link") == "sub/data"
    assert (target / "workshop" / "content" / "440" / "1" / "mod").read_text() == "mod"
    assert (target / "workshop" / "appworkshop_440.acf").exists()
    assert (target / "compatdata" / "440" / "pfx" / "save").read_text() == "save"
    source = fake_steam.root / "steamapps"
    for gone in ("common/Team Fortress 2", "workshop/content/440", "workshop/appworkshop_440.acf", "compatdata/440", "shadercache/440"):
        assert not (source / gone).exists(), gone
    assert not [p for p in target.rglob(".se-move-*")] and not move.journals(ctx.state)
    assert ctx.client.calls == ["stop", "start"] and ctx.client.running()  # type: ignore[attr-defined]
    messages = move_messages(sent)
    assert [m["phase"] for m in messages[:-1] if m["state"] == "running"][0] == "copy"
    assert {"sync", "switch", "verify", "cleanup"} <= {m.get("phase") for m in messages}
    end = messages[-1]
    assert sent[-1][3] is True  # retained
    assert end["state"] == "ok" and end["appid"] == "440" and end["name"] == "Team Fortress 2"
    assert end["reason_code"] is None and end["reason"] is None  # both there, as move.ps1 sends them
    assert (end["from"], end["drive"], end["library"], end["new_library"], end["warning"]) == ("C:", "D:", str(fake_steam.second), False, None)
    # The sizes with one decimal, as move.ps1
    assert all(m["copied_gb"] == round(m["copied_gb"], 1) and m["total_gb"] == round(m["total_gb"], 1) for m in messages if m["state"] == "running")
    assert not ctx.file("move.lock").exists()
    assert all(m["started"] == end["started"] for m in messages)
    assert not ctx.file("move.lock").exists()


def test_move_to_a_drive_without_a_library(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    add_game(fake_steam)
    stick = empty_drive(fake_steam, ctx, tmp_path)
    target = stick / "SteamLibrary" / "steamapps"
    ctx.client.on_start = lambda: loaded_line(fake_steam, target)  # type: ignore[attr-defined]
    assert make_move(ctx, tmp_path, "440", "E:").run() == 0
    end = move_messages(sent)[-1]
    assert end["state"] == "ok" and end["new_library"] is True and end["library"] == str(stick / "SteamLibrary")
    assert (target / "appmanifest_440.acf").exists() and (target / "common" / "Team Fortress 2" / "game.bin").exists()
    assert (target / "compatdata" / "440" / "pfx" / "save").exists()
    assert sorted(os.listdir(stick)) == ["SteamLibrary"]
    assert newlib.listed(ctx.steam_root, str(stick / "SteamLibrary"))
    assert not (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()


def test_move_to_a_new_library_steam_cannot_read_afterwards(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """libraryfolders.vdf not readable after the start with the new library counts like libraries
    lost (as the install job has it): the move is taken back."""
    manifest = add_game(fake_steam)
    stick = empty_drive(fake_steam, ctx, tmp_path)
    before = (fake_steam.root / "config" / "libraryfolders.vdf").read_text()
    ctx.client.on_start = lambda: loaded_line(fake_steam, stick / "SteamLibrary" / "steamapps")  # type: ignore[attr-defined]
    monkeypatch.setattr(newlib, "lost_libraries", lambda steam_root, old_paths, tries=5, pause=1.0: None)
    assert make_move(ctx, tmp_path, "440", "e").run() == 1
    end = move_messages(sent)[-1]
    assert end["reason_code"] == "library_config_lost" and "cannot be read" in end["reason"]
    assert manifest.exists() and os.listdir(stick) == []
    assert (fake_steam.root / "config" / "libraryfolders.vdf").read_text() == before


def test_move_by_hand_names_the_drive_by_its_mount_point(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """Linux has no drive letters: a hand start gives the place the drive is mounted at, the log
    names it so, and the messages carry the drive's ID as Home Assistant expects it."""
    add_game(fake_steam)
    stick = empty_drive(fake_steam, ctx, tmp_path)
    target = stick / "SteamLibrary" / "steamapps"
    ctx.client.on_start = lambda: loaded_line(fake_steam, target)  # type: ignore[attr-defined]
    assert make_move(ctx, tmp_path, "440", str(stick)).run() == 0
    end = move_messages(sent)[-1]
    assert end["state"] == "ok" and end["drive"] == "E:"
    log = (tmp_path / "move.log").read_text()
    assert f"Move requested: appid=440 to {stick}" in log
    assert " E:" not in log and " C:" not in log
    # No drive is mounted there
    assert make_move(ctx, tmp_path, "440", str(tmp_path / "mnt")).run() == 1
    assert move_messages(sent)[-1]["reason_code"] == "invalid_request"


def test_move_steam_does_not_take_is_taken_back(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    manifest = add_game(fake_steam)
    text = manifest.read_text()
    stick = empty_drive(fake_steam, ctx, tmp_path)
    before = (fake_steam.root / "config" / "libraryfolders.vdf").read_text()
    # This client never loads the library
    assert make_move(ctx, tmp_path, "440", "e").run() == 1
    end = move_messages(sent)[-1]
    assert end["state"] == "error" and end["reason_code"] == "library_not_created" and "taken back" in end["reason"]
    assert "rollback" in {m.get("phase") for m in move_messages(sent)}
    assert manifest.read_text() == text
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "sub" / "data").exists()
    assert (fake_steam.root / "steamapps" / "compatdata" / "440" / "pfx" / "save").exists()
    assert os.listdir(stick) == [] and (fake_steam.root / "config" / "libraryfolders.vdf").read_text() == before
    assert not move.journals(ctx.state) and ctx.client.running()  # type: ignore[attr-defined]


def test_move_not_accepted_in_a_library(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    manifest = add_game(fake_steam)
    target = fake_steam.second / "steamapps"

    def start() -> None:
        loaded_line(fake_steam, target)
        if ctx.client.calls.count("start") > 1:  # type: ignore[attr-defined]
            return  # the start after the move was taken back
        # Steam starts an update of the game instead of showing it installed
        (target / "appmanifest_440.acf").write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2", flags=1026))

    ctx.client.on_start = start  # type: ignore[attr-defined]
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    end = move_messages(sent)[-1]
    assert end["reason_code"] == "not_accepted"
    assert manifest.exists() and not (target / "appmanifest_440.acf").exists()
    assert not (target / "common" / "Team Fortress 2").exists() and not (target / "compatdata" / "440").exists()
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()


@pytest.mark.parametrize(
    ("prepare", "drive", "code"),
    [
        ("none", "d", "not_installed"),
        ("game", "c", "same_drive"),
        ("game", "q", "drive_unavailable"),
        ("busy", "d", "steam_busy"),
        ("target", "d", "target_exists"),
        ("space", "d", "no_space"),
        ("running", "d", "game_running"),
        ("shared", "d", "shared_folder"),
        ("game", "1", "invalid_request"),
    ],
)
def test_move_refused(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepare: str, drive: str, code: str) -> None:
    if prepare != "none":
        manifest = add_game(fake_steam)
        if prepare == "busy":
            manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2", flags=1026))
        if prepare == "target":
            (fake_steam.second / "steamapps" / "compatdata" / "440").mkdir(parents=True)
        if prepare == "space":
            ctx.space_test.write_text("d=4\n")
        if prepare == "running":
            monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 570)
        if prepare == "shared":
            fake_steam.add_game("441", "Editor", "Team Fortress 2")
    steam.read_libraries(ctx.steam_root, ctx.drives)
    assert make_move(ctx, tmp_path, "440", drive).run() == 1
    end = move_messages(sent)[-1]
    assert end["state"] == "error" and end["reason_code"] == code
    assert sent[-1][3] is True
    if code == "no_space":
        assert end["target_free_gb"] == 4.0 and end["needed_gb"] >= 5
    if prepare != "none":
        assert (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()
        assert ctx.client.calls == []  # type: ignore[attr-defined]
        assert not list((fake_steam.second / "steamapps").rglob(".se-move-*"))


def test_move_stops_when_a_game_starts_during_the_copy(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_game(fake_steam)
    steam.read_libraries(ctx.steam_root, ctx.drives)
    calls = {"n": 0}

    def running(proc: str = "/proc") -> int:
        calls["n"] += 1
        return 730 if calls["n"] > 1 else 0

    monkeypatch.setattr(steam, "running_app_id", running)
    monkeypatch.setattr(move, "WATCH_EVERY_SEC", 0)
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    assert move_messages(sent)[-1]["reason_code"] == "game_running"
    assert not list((fake_steam.second / "steamapps").rglob(".se-move-*"))
    assert ctx.client.calls == []  # type: ignore[attr-defined]


def test_end_state_kept_when_the_broker_is_down(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from steamengine import mqtt

    sent_later: list[tuple[str, bool]] = []
    down = {"is": True}

    tries: list[bool] = []

    def publish(self: context.Context, kind: str, topic: str, payload: str, retain: bool = False) -> None:
        if down["is"]:
            tries.append(retain)
            raise mqtt.MqttError("no broker")
        sent_later.append((payload, retain))

    monkeypatch.setattr(context.Context, "publish", publish)
    job = make_move(ctx, tmp_path, "440", "d")
    pauses: list[float] = []
    sleep = job.sleep
    monkeypatch.setattr(job, "sleep", lambda seconds: (pauses.append(seconds), sleep(seconds))[1])
    assert job.run() == 1
    # The end is tried as long as an install's (and as move.ps1): at once, then after 5, 15 and 30 s
    assert tries.count(True) == 4 and pauses[-3:] == [5, 15, 30]
    kept = json.loads(ctx.file("move_final.json").read_text())
    assert kept["reason_code"] == "not_installed" and kept["late"] is True
    down["is"] = False
    move.send_pending_final(ctx, Log(tmp_path / "x.log"))
    assert json.loads(sent_later[0][0]) == kept and sent_later[0][1] is True
    assert not ctx.file("move_final.json").exists()


def test_a_move_that_waits_does_not_take_the_marker_of_the_one_that_runs(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """move.lock (steam_moving in the agent's state) belongs to the move that holds the job lock."""
    add_game(fake_steam)
    steam.read_libraries(ctx.steam_root, ctx.drives)
    lock = ctx.job_lock()
    assert lock.acquire(0)
    context.write_marker(ctx.file("move.lock"), ["570"])
    before = ctx.file("move.lock").read_text()
    monkeypatch.setattr(move, "JOB_LOCK_WAIT_SEC", 0)
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    lock.release()
    assert move_messages(sent)[-1]["reason_code"] == "job_running"
    assert ctx.file("move.lock").read_text() == before


@pytest.mark.parametrize("when", ["before_the_switch", "after_the_switch"])
def test_an_unexpected_error_takes_the_move_back(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    """Not only the ends the job knows: any error during the move leaves the game where it was."""
    manifest = add_game(fake_steam)
    text = manifest.read_text()
    target = fake_steam.second / "steamapps"
    steam.read_libraries(ctx.steam_root, ctx.drives)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    if when == "before_the_switch":
        monkeypatch.setattr(move._Run, "stop_client", boom)
    else:
        monkeypatch.setattr(newlib, "wait_loaded", boom)
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    end = move_messages(sent)[-1]
    assert end["state"] == "error" and end["reason_code"] == "unexpected_error" and "boom" in end["reason"] and "taken back" in end["reason"]
    assert manifest.read_text() == text
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "sub" / "data").exists()
    assert not (target / "appmanifest_440.acf").exists() and not (target / "common" / "Team Fortress 2").exists()
    assert not list(target.rglob(".se-move-*")) and not move.journals(ctx.state)
    assert ctx.client.running()  # type: ignore[attr-defined]


def test_a_staging_folder_that_is_a_link_is_not_filled(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    add_game(fake_steam)
    steam.read_libraries(ctx.steam_root, ctx.drives)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep").write_text("keep")
    (fake_steam.second / "steamapps" / "common").mkdir(parents=True, exist_ok=True)
    os.symlink(precious, fake_steam.second / "steamapps" / "common" / ".se-move-440")
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    assert move_messages(sent)[-1]["reason_code"] == "unexpected_folder"
    assert os.listdir(precious) == ["keep"] and ctx.client.calls == []  # type: ignore[attr-defined]


def test_progress_goes_on_while_folders_are_deleted(ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Home Assistant counts a move as ended after 5 minutes without a message."""
    import threading

    job = make_move(ctx, tmp_path, "440", "d")
    monkeypatch.setattr(move, "RUNNING_EVERY_SEC", 0)
    seen = threading.Event()
    running = job.running

    def note(phase: str = "", force: bool = False) -> None:
        running(phase, force)
        seen.set()

    monkeypatch.setattr(job, "running", note)
    assert job.meanwhile(lambda: seen.wait(10) and "done", "cleanup") == "done"
    assert [m["phase"] for m in move_messages(sent) if m["state"] == "running"] == ["cleanup"]
    with pytest.raises(OSError, match="gone"):
        job.meanwhile(lambda: (_ for _ in ()).throw(OSError("gone")))


# --- journals -------------------------------------------------------------------------------------


def cut_off_after_the_switch(fake: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drive: str = "d") -> Path:
    """A move that dies right after its switch (PC off): the journal is all that tells of it."""
    manifest = add_game(fake)

    died: list[int] = []

    def off(self: Any) -> None:
        # Only once: the job's own clean-up then frees its lock, as the end of the process would
        if not died:
            died.append(1)
            raise KeyboardInterrupt

    # Only these two stand-ins go again afterwards: the rest of the context's stays (no real broker,
    # no real /proc)
    with monkeypatch.context() as patch:
        patch.setattr(move._Run, "start_client", off)
        patch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: None)
        with pytest.raises(KeyboardInterrupt):
            make_move(ctx, tmp_path, "440", drive).run()
    ctx.client.is_running = True  # type: ignore[attr-defined]
    assert len(move.journals(ctx.state)) == 1 and not manifest.exists()
    assert move.switch_journal_of(ctx.state, "440") and not move.switch_journal_of(ctx.state, "441")
    return manifest


def test_journal_finishes_a_move_steam_took(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cut_off_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    messages: list[tuple[str, str, Any, bool]] = []
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: messages.append((kind, topic, json.loads(payload), retain)))
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 0)
    monkeypatch.setattr(steam, "folder_processes", lambda folder, proc="/proc": [])
    assert make_move(ctx, tmp_path, "", "", ).run(recover_only=True) == 0
    end = messages[-1][2]
    assert end["state"] == "ok" and end["appid"] == "440" and end["drive"] == "D:" and end["from"] == "C:"
    assert not (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state)


def test_journal_takes_back_a_move_without_its_game_folder(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    manifest = cut_off_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    # The copy is gone (another disk, a failed rename): the game is not in the target
    shutil.rmtree(fake_steam.second / "steamapps" / "common" / "Team Fortress 2")
    messages: list[Any] = []
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: messages.append(json.loads(payload)))
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 0)
    monkeypatch.setattr(steam, "folder_processes", lambda folder, proc="/proc": [])
    # A new move is answered with the taken-back one first, then goes on (and finds the game)
    assert make_move(ctx, tmp_path, "", "").run(recover_only=True) == 0
    assert messages[-1]["state"] == "error" and messages[-1]["reason_code"] == "interrupted"
    assert manifest.exists() and not (fake_steam.second / "steamapps" / "appmanifest_440.acf").exists()
    assert not (fake_steam.second / "steamapps" / "compatdata" / "440").exists()
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state)
    assert ctx.client.calls[-2:] == ["stop", "start"]  # type: ignore[attr-defined]


def test_uninstall_waits_for_a_journal(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from steamengine import uninstall

    cut_off_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    messages: list[Any] = []
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: messages.append(json.loads(payload)))
    assert uninstall.UninstallJob(ctx, Log(tmp_path / "u.log"), "440").run() == 1
    assert (messages[-1]["state"], messages[-1]["reason_code"]) == ("error", "job_running")
    assert (fake_steam.second / "steamapps" / "appmanifest_440.acf").exists()
    # A journal that cannot be read counts for the game its name says (as uninstall.ps1), not for another
    journal = move.journals(ctx.state)[0]
    journal.write_text("{ cut off")
    assert move.switch_journal_of(ctx.state, "440") == journal and move.switch_journal_of(ctx.state, "441") is None
    assert uninstall.UninstallJob(ctx, Log(tmp_path / "u.log"), "440").run() == 1
    assert messages[-1]["reason_code"] == "job_running"


def test_a_journal_with_an_odd_install_folder_deletes_nothing(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cut_off_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: None)
    journal = move.journals(ctx.state)[0]
    data = json.loads(journal.read_text())
    other = fake_steam.root / "steamapps" / "common" / "Other Game"
    other.mkdir()
    for odd in ("", "..", "../common"):
        journal.write_text(json.dumps({**data, "installdir": odd, "phase": "cleanup"}))
        assert make_move(ctx, tmp_path, "", "").run(recover_only=True) == 0
        assert other.exists() and (fake_steam.root / "steamapps" / "common").is_dir() and move.journals(ctx.state) == [journal]
    assert "not valid" in (tmp_path / "move.log").read_text()


def test_install_to_a_drive_without_a_library(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_jobs import Clock, make_job, tf2_info
    from steamengine import install

    clock = Clock()
    monkeypatch.setattr(install, "time", clock)
    monkeypatch.setattr(steam, "client_io", lambda proc="/proc": (77, 0, 0))
    stick = empty_drive(fake_steam, ctx, tmp_path)
    target = stick / "SteamLibrary" / "steamapps"
    manifest = target / "appmanifest_440.acf"
    ctx.client.on_start = lambda: loaded_line(fake_steam, target, 0)  # type: ignore[attr-defined]

    def finished() -> None:
        fake_steam.log("AppID 440 scheduler finished : removed from schedule (result No Error, state 0xc) ")
        manifest.write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2"))

    clock.steps = [finished]
    job = make_job(ctx, clock, "440@e", tmp_path, info=tf2_info())
    assert job.run() == 0
    assert sent[-1][2]["state"] == "done" and sent[-1][2]["ok"] == ["440"]
    assert manifest.exists() and newlib.listed(ctx.steam_root, str(stick / "SteamLibrary"))
    assert GB  # the space check ran against the drive, not the folder that was not there yet


def journal_after_the_switch(fake: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drive: str = "d") -> tuple[Path, dict[str, Any], list[dict[str, Any]]]:
    """The journal of a move cut off after its switch, and what recovery sends from here on."""
    cut_off_after_the_switch(fake, ctx, tmp_path, monkeypatch, drive)
    messages: list[dict[str, Any]] = []
    monkeypatch.setattr(context.Context, "publish", lambda self, kind, topic, payload, retain=False: messages.append(json.loads(payload)))
    journal = move.journals(ctx.state)[0]
    return journal, json.loads(journal.read_text()), messages


def recover(ctx: context.Context, tmp_path: Path) -> int:
    return make_move(ctx, tmp_path, "", "").run(recover_only=True)


def test_journal_in_phase_cleanup_deletes_only_the_old_folder(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut off while the source was deleted: the rest goes, nothing is sent (the move was reported)."""
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    journal.write_text(json.dumps({**data, "phase": "cleanup"}))
    source = fake_steam.root / "steamapps"
    assert (source / "common" / "Team Fortress 2").exists()
    assert recover(ctx, tmp_path) == 0
    for gone in ("common/Team Fortress 2", "workshop/content/440", "compatdata/440", "shadercache/440"):
        assert not (source / gone).exists(), gone
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert (fake_steam.second / "steamapps" / "appmanifest_440.acf").exists()
    assert not move.journals(ctx.state) and messages == []
    # Installed in the source again meanwhile: then nothing there is deleted
    journal.write_text(json.dumps({**data, "phase": "cleanup"}))
    add_game(fake_steam)
    assert recover(ctx, tmp_path) == 0
    assert (source / "common" / "Team Fortress 2" / "game.bin").exists() and not move.journals(ctx.state)


def test_journal_in_phase_undo_deletes_only_the_copy(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut off while a failed move was taken back: the copy goes, the game stays in the source."""
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    target = fake_steam.second / "steamapps"
    # The take-back had written the source's manifest back before it was cut off
    (fake_steam.root / "steamapps" / "appmanifest_440.acf").write_text(data["manifest"])
    journal.write_text(json.dumps({**data, "phase": "undo"}))
    assert recover(ctx, tmp_path) == 0
    assert not (target / "appmanifest_440.acf").exists() and not (target / "common" / "Team Fortress 2").exists()
    assert not (target / "compatdata" / "440").exists() and not (target / "workshop" / "content" / "440").exists()
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state) and messages == []


def test_journal_of_a_game_installed_in_the_target_since_deletes_nothing(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal, data, _messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    journal.write_text(json.dumps({**data, "phase": "undo"}))  # target manifest there, source's not
    assert recover(ctx, tmp_path) == 0
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state)


def test_journal_of_a_game_uninstalled_meanwhile(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither manifest is there: nothing is written back and no folder deleted; Home Assistant
    learns that the old folder is left."""
    _journal, _data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    (fake_steam.second / "steamapps" / "appmanifest_440.acf").unlink()
    assert recover(ctx, tmp_path) == 0
    end = messages[-1]
    assert (end["state"], end["reason_code"], end["warning"], end["appid"]) == ("error", "not_installed", "source_not_deleted", "440")
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2").exists()
    assert not move.journals(ctx.state)


def test_a_journal_that_cannot_be_dealt_with_stays(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    for text in ("{ cut off", "[]", json.dumps({**data, "phase": "elsewhere"}), json.dumps({k: v for k, v in data.items() if k != "parts"})):
        journal.write_text(text)
        assert recover(ctx, tmp_path) == 0
        assert move.journals(ctx.state) == [journal] and messages == []
    assert "not dealt with" in (tmp_path / "move.log").read_text()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()


def test_move_of_a_game_with_nothing_but_its_folder(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """A native game without workshop content and without a Proton folder."""
    manifest = fake_steam.add_game("440", "Team Fortress 2", size=10)
    target = fake_steam.second / "steamapps"
    ctx.client.on_start = lambda: loaded_line(fake_steam, target)  # type: ignore[attr-defined]
    steam.read_libraries(ctx.steam_root, ctx.drives)
    assert make_move(ctx, tmp_path, "440", "d").run() == 0
    assert move_messages(sent)[-1]["state"] == "ok" and not manifest.exists()
    assert (target / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not (target / "workshop").exists() and not (target / "compatdata").exists()
    assert not list(target.rglob(".se-move-*")) and not move.journals(ctx.state)


def client_that_stays(fake: FakeSteam, ctx: context.Context, flags_then: int) -> Path:
    """A move Steam does not accept at first (it starts an update of the game), and a client that
    does not exit when the move is to be taken back; flags_then: what the target manifest shows by
    then."""
    manifest = add_game(fake)
    target = fake.second / "steamapps"
    steam.read_libraries(ctx.steam_root, ctx.drives)

    def start() -> None:
        loaded_line(fake, target)
        (target / "appmanifest_440.acf").write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2", flags=1026))

    def stop(timeout: float = 90) -> bool:
        ctx.client.calls.append("stop")  # type: ignore[attr-defined]
        if ctx.client.calls.count("stop") == 1:  # type: ignore[attr-defined]
            ctx.client.is_running = False  # type: ignore[attr-defined]
            return True
        (target / "appmanifest_440.acf").write_text(manifest_text("440", "Team Fortress 2", "Team Fortress 2", flags=flags_then))
        return False

    ctx.client.on_start = start  # type: ignore[attr-defined]
    ctx.client.stop = stop  # type: ignore[method-assign]
    return manifest


def test_a_move_counts_when_steam_stays_open_and_shows_the_game(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """The take-back cannot close the client, and by then the game shows installed in the target:
    nothing is taken back, the source goes."""
    manifest = client_that_stays(fake_steam, ctx, flags_then=4)
    assert make_move(ctx, tmp_path, "440", "d").run() == 0
    end = move_messages(sent)[-1]
    assert end["state"] == "ok" and end["drive"] == "D:"
    assert not manifest.exists() and not (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state) and ctx.client.running()  # type: ignore[attr-defined]


def test_a_move_that_cannot_be_taken_back_keeps_both_and_its_journal(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """The client does not exit and Steam still works on the game: nothing is deleted on either
    side, and the journal stays for later."""
    manifest = client_that_stays(fake_steam, ctx, flags_then=1026)
    assert make_move(ctx, tmp_path, "440", "d").run() == 1
    end = move_messages(sent)[-1]
    assert end["reason_code"] == "rollback_failed" and "did not exit" in end["reason"]
    assert not manifest.exists()  # the switch stands
    assert (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert len(move.journals(ctx.state)) == 1 and move.switch_journal_of(ctx.state, "440")
    assert ctx.client.running()  # type: ignore[attr-defined]
    # Later (the agent's start, the next move): Steam has the game in the target, so the move is
    # finished from the journal and only then the old folder goes
    sent.clear()
    assert make_move(ctx, tmp_path, "", "").run(recover_only=True) == 0
    end = move_messages(sent)[-1]
    assert (end["state"], end["appid"], end["drive"]) == ("ok", "440", "D:")
    assert not (fake_steam.root / "steamapps" / "common" / "Team Fortress 2").exists()
    assert (fake_steam.second / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state)


# --- recovery when a drive is gone, or back at another place ----------------------------------------


def test_take_back_waits_for_a_target_drive_that_is_unplugged(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the drive its copy cannot be deleted: the journal stays, or Steam would show the
    game twice once the drive is back."""
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    source_manifest = fake_steam.root / "steamapps" / "appmanifest_440.acf"
    source_manifest.write_text(data["manifest"])  # a take-back cut off before it noted its phase
    plugged, away = tmp_path / "mnt" / "games", tmp_path / "mnt" / "games.away"
    os.rename(plugged, away)
    games = fake_steam.mounts.pop()
    assert recover(ctx, tmp_path) == 0
    assert messages[-1]["reason_code"] == "interrupted" and "the target drive is not there" in messages[-1]["reason"]
    kept = json.loads(journal.read_text())
    assert kept["phase"] == "undo" and (away / "SteamLibrary" / "steamapps" / "appmanifest_440.acf").exists()
    # Still away: nothing new is sent, the journal waits
    sent_so_far = len(messages)
    assert recover(ctx, tmp_path) == 0
    assert len(messages) == sent_so_far and move.journals(ctx.state) == [journal]
    # Back: only now the copy and its manifest go
    os.rename(away, plugged)
    fake_steam.mounts.append(games)
    assert recover(ctx, tmp_path) == 0
    target = fake_steam.second / "steamapps"
    assert not (target / "appmanifest_440.acf").exists() and not (target / "common" / "Team Fortress 2").exists()
    assert source_manifest.exists() and (fake_steam.root / "steamapps" / "common" / "Team Fortress 2" / "game.bin").exists()
    assert not move.journals(ctx.state)


def test_journal_follows_a_drive_to_where_it_is_mounted_now(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A USB disk that comes back at another place (.../games1): the journal finds it by its ID
    instead of waiting for the old place for ever. Steam does not list the library there, so the
    move is taken back, with the copy deleted where the drive is now."""
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch)
    assert data["target_mount"] == str(tmp_path / "mnt" / "games") and data["source_mount"] == "/"
    old, new = tmp_path / "mnt" / "games", tmp_path / "mnt" / "games1"
    os.rename(old, new)
    fake_steam.mounts[-1] = Mount(str(new), "ext4", "/dev/games")
    assert recover(ctx, tmp_path) == 0
    assert messages[-1]["reason_code"] == "interrupted"
    assert "the journal follows it" in (tmp_path / "move.log").read_text()
    assert not (new / "SteamLibrary" / "steamapps" / "appmanifest_440.acf").exists()
    assert not (new / "SteamLibrary" / "steamapps" / "common" / "Team Fortress 2").exists()
    assert (fake_steam.root / "steamapps" / "appmanifest_440.acf").read_text() == data["manifest"]
    assert not move.journals(ctx.state) and not old.exists()


def test_take_back_from_a_journal_puts_the_library_list_back(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A move to a new library cut off after its switch, and Steam has since lost the libraries
    it had (it resets its list when it cannot read it): both libraryfolders.vdf come back from
    their backups, as when a running move is taken back."""
    stick = empty_drive(fake_steam, ctx, tmp_path)
    before = (fake_steam.root / "config" / "libraryfolders.vdf").read_text()
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch, drive="e")
    assert data["new_library"] and newlib.listed(ctx.steam_root, str(stick / "SteamLibrary"))
    fake_steam.write_folders(paths=[str(fake_steam.root)])  # Steam's reset list
    assert recover(ctx, tmp_path) == 0
    assert messages[-1]["reason_code"] == "interrupted"
    assert (fake_steam.root / "config" / "libraryfolders.vdf").read_text() == before
    assert (fake_steam.root / "steamapps" / "libraryfolders.vdf").read_text() == before
    assert os.listdir(stick) == [] and not move.journals(ctx.state)
    assert not os.path.exists(newlib.restore_pending_file(ctx.steam_root))
    assert (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()


def test_another_drive_where_the_new_library_was_is_left_alone(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stick with the new library is unplugged and another disk is mounted in its place, with
    a library and the same game at the same paths: nothing on it is this move's. The folder of the
    new library goes with the copy once the stick is back."""
    stick = empty_drive(fake_steam, ctx, tmp_path)
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch, drive="e")
    fake_steam.write_folders()  # Steam's list without the new library, the old ones are there
    away = tmp_path / "mnt" / "stick.away"
    os.rename(stick, away)
    ours = fake_steam.mounts.pop()
    other = stick / "SteamLibrary"
    (other / "steamapps" / "common" / "Team Fortress 2").mkdir(parents=True)
    (other / "steamapps" / "common" / "Team Fortress 2" / "game.bin").write_text("the other disk's")
    (other / "steamapps" / "appmanifest_440.acf").write_text(data["manifest"])
    (other / "libraryfolder.vdf").write_text("the other disk's")
    fake_steam.mounts.append(Mount(str(stick), "ext4", "/dev/other", "rw,nosuid,nodev,relatime"))
    ctx.drives.refresh()
    for _run in range(2):  # the take-back, then the journal in phase undo
        assert recover(ctx, tmp_path) == 0
        assert (other / "libraryfolder.vdf").read_text() == "the other disk's"
        assert (other / "steamapps" / "appmanifest_440.acf").exists()
        assert (other / "steamapps" / "common" / "Team Fortress 2" / "game.bin").read_text() == "the other disk's"
        assert json.loads(journal.read_text())["phase"] == "undo"
    assert "the target drive is not there" in messages[-1]["reason"] and len(messages) == 1
    assert (away / "SteamLibrary" / "libraryfolder.vdf").exists()
    # The stick is back at its place
    fake_steam.mounts.pop()
    os.rename(stick, tmp_path / "mnt" / "other")
    os.rename(away, stick)
    fake_steam.mounts.append(ours)
    ctx.drives.refresh()
    assert recover(ctx, tmp_path) == 0
    assert os.listdir(stick) == [] and not move.journals(ctx.state)
    assert (fake_steam.root / "steamapps" / "appmanifest_440.acf").exists()


def test_library_list_that_cannot_be_put_back_is_left_for_the_user(fake_steam: FakeSteam, ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty_drive(fake_steam, ctx, tmp_path)
    journal, data, messages = journal_after_the_switch(fake_steam, ctx, tmp_path, monkeypatch, drive="e")
    fake_steam.write_folders(paths=[str(fake_steam.root)])
    monkeypatch.setattr(newlib, "restore_config", lambda lib: False)
    assert recover(ctx, tmp_path) == 0
    assert "libraryfolders.vdf not restored" in messages[-1]["reason"]
    assert os.path.exists(newlib.restore_pending_file(ctx.steam_root)) and move.journals(ctx.state) == [journal]


def test_staging_left_on_the_root_of_a_drive_that_has_a_library_now(fake_steam: FakeSteam, ctx: context.Context, sent: list, tmp_path: Path) -> None:
    """A move cut off during its copy to a drive without a library leaves its copy on the drive's
    root; an install may make the library there before the next move looks."""
    add_game(fake_steam)
    drive = tmp_path / "mnt" / "games"
    for name in (".se-move-999", ".se-move-999-compatdata"):
        (drive / name / "sub").mkdir(parents=True)
        (drive / name / "sub" / "file").write_text("x")
    (drive / ".se-move-notes").mkdir()  # not a name a move gives
    (drive / "precious").mkdir()
    (drive / "precious" / "keep").write_text("keep")
    os.symlink(drive / "precious", drive / ".se-move-5")  # a link is never followed nor removed
    ctx.client.on_start = lambda: loaded_line(fake_steam, fake_steam.second / "steamapps")  # type: ignore[attr-defined]
    steam.read_libraries(ctx.steam_root, ctx.drives)
    assert make_move(ctx, tmp_path, "440", "d").run() == 0
    assert sorted(os.listdir(drive)) == [".se-move-5", ".se-move-notes", "SteamLibrary", "precious"]
    assert (drive / "precious" / "keep").read_text() == "keep"


# --- links -------------------------------------------------------------------------------------------


def test_links_name_the_same_place_after_the_move(tmp_path: Path) -> None:
    apps = tmp_path / "lib" / "steamapps"
    game, prefix, other = apps / "common" / "Game", apps / "compatdata" / "440", apps / "common" / "Proton 9"
    for folder in (game / "bin", prefix / "pfx", other / "files"):
        folder.mkdir(parents=True)
    moving = (str(game), str(prefix))

    def after(link: Path, to: str, root: Path = game) -> str:
        return move.link_after_move(str(link), to, str(root), moving)

    # Inside its own folder, or into a folder that moves along: as it is
    assert after(game / "bin" / "link", "../data") == "../data"
    assert after(game / "saves", "../../compatdata/440/pfx") == "../../compatdata/440/pfx"
    # A full path to a place that stays where it is: as it is
    assert after(prefix / "pfx" / "z", "/", prefix) == "/"
    assert after(game / "tool", str(other / "files")) == str(other / "files")
    # A relative link out of what moves would name another place from the new library: its full path
    assert after(prefix / "pfx" / "dll", "../../../common/Proton 9/files", prefix) == str(other / "files")
    assert after(game / "up", "../..") == str(apps)
    # A full path into a folder that moves would name the deleted source
    for to in (str(game / "bin"), str(prefix / "pfx"), str(game)):
        with pytest.raises(move.CopyError):
            after(game / "bad", to)
    # A link on the way is followed where it stands: ".." after it goes up from where it led, not
    # from where it lies. Such a link leads to the same place from the copy (the link on the way is
    # copied too), so it stays as it is ...
    shared = tmp_path / "opt" / "shared" / "subdir"
    shared.mkdir(parents=True)
    (tmp_path / "opt" / "config").mkdir()
    os.symlink(shared, game / "external")
    assert after(game / "bin" / "link", "../external/../../config") == "../external/../../config"
    assert os.path.realpath(game / "bin" / "../external/../../config") == str(tmp_path / "opt" / "config")
    # ... also when the link on the way is a relative one that is itself written anew
    os.symlink("../Proton 9", game / "tool_dir")
    assert after(game / "tool_dir", "../Proton 9") == str(other)
    assert after(game / "bin" / "dll", "../tool_dir/files") == "../tool_dir/files"
    # A way that leads back into what moves through a link by its full path cannot be kept
    os.symlink(game / "bin", shared / "back")
    with pytest.raises(move.CopyError):
        after(game / "bad", str(shared / "back" / "x"))
    # ... and the copy is made with it
    os.symlink("../../../common/Proton 9/files", prefix / "pfx" / "dll")
    os.symlink("../pfx", prefix / "pfx" / "self")
    copy = tmp_path / "elsewhere" / ".se-move-440-compatdata"
    for _twice in range(2):  # the second pass (Steam closed) finds the links right and leaves them
        move.mirror(str(prefix), str(copy), lambda n: None, lambda: None, moving=moving)
        assert os.readlink(copy / "pfx" / "dll") == str(other / "files") and os.readlink(copy / "pfx" / "self") == "../pfx"
    assert move.tree_stats(str(prefix)) == move.tree_stats(str(copy))
