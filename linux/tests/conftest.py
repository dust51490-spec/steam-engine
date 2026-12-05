"""Fixtures of the Linux PC side: a made-up Steam folder and a context that sends nothing."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from steamengine import context, mqtt, steam  # noqa: E402
from steamengine.config import Credentials, Names, Settings  # noqa: E402
from steamengine.drives import DriveMap, Mount  # noqa: E402


# The real function, for the one test that runs made-up processes (the context of the tests puts a
# stand-in in its place)
REAL_RUNNING_APPS = steam.running_apps


@pytest.fixture(autouse=True)
def no_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test reaches a real broker: one that sends without a stand-in fails here, loudly (the
    default settings name homeassistant.local, which is there on many a network)."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a test tried to reach the MQTT broker")

    monkeypatch.setattr(mqtt, "publish_many", refuse)
    monkeypatch.setattr(mqtt, "read_retained", refuse)


def manifest_text(app_id: str, name: str, install_dir: str, flags: int = 4, build: str = "100", size: int = 1024**3, extra: str = "") -> str:
    return (
        '"AppState"\n{\n'
        f'\t"appid"\t\t"{app_id}"\n\t"Universe"\t\t"1"\n\t"name"\t\t"{name}"\n\t"StateFlags"\t\t"{flags}"\n'
        f'\t"installdir"\t\t"{install_dir}"\n\t"LastUpdated"\t\t"1700000000"\n\t"SizeOnDisk"\t\t"{size}"\n'
        f'\t"buildid"\t\t"{build}"\n\t"LastOwner"\t\t"76561190000000000"\n'
        '\t"InstalledDepots"\n\t{\n\t\t"' + app_id + '1"\n\t\t{\n\t\t\t"manifest"\t\t"111"\n\t\t\t"size"\t\t"5"\n\t\t}\n\t}\n'
        + extra
        + "}\n"
    )


def library_folders(paths: list[str], apps: dict[int, list[str]] | None = None) -> str:
    out = ['"libraryfolders"', "{"]
    for index, path in enumerate(paths):
        out += [f'\t"{index}"', "\t{", f'\t\t"path"\t\t"{path}"', '\t\t"label"\t\t""', f'\t\t"contentid"\t\t"{1000 + index}"', '\t\t"apps"', "\t\t{"]
        out += [f'\t\t\t"{a}"\t\t"1"' for a in (apps or {}).get(index, [])]
        out += ["\t\t}", "\t}"]
    out.append("}")
    return "\n".join(out) + "\n"


class FakeSteam:
    """A Steam folder on disk with one more library on a "second drive"."""

    def __init__(self, tmp: Path) -> None:
        self.root = tmp / "home" / "Steam"
        self.second = tmp / "mnt" / "games" / "SteamLibrary"
        for lib in (self.root, self.second):
            (lib / "steamapps" / "common").mkdir(parents=True)
        (self.root / "config").mkdir()
        (self.root / "logs").mkdir()
        (self.root / "logs" / "content_log.txt").write_text("")
        # This client is always signed in
        (self.root / "logs" / "connection_log.txt").write_text("[2099-01-01 00:00:00] [Logged On, 4, 7] [U:1:1] RecvMsgClientLogOnResponse() : processing complete\n")
        (self.root / "userdata" / "42" / "config").mkdir(parents=True)
        (self.root / "userdata" / "42" / "config" / "localconfig.vdf").write_text('"UserLocalConfigStore"\n{\n}\n')
        self.mounts = [Mount("/", "ext4", "/dev/root"), Mount(str(tmp / "mnt" / "games"), "ext4", "/dev/games")]
        self.write_folders()

    def write_folders(self, apps: dict[int, list[str]] | None = None, paths: list[str] | None = None) -> None:
        text = library_folders(paths or [str(self.root), str(self.second)], apps)
        (self.root / "steamapps" / "libraryfolders.vdf").write_text(text)
        (self.root / "config" / "libraryfolders.vdf").write_text(text)

    def add_game(self, app_id: str, name: str, install_dir: str | None = None, library: Path | None = None, **kwargs: Any) -> Path:
        lib = library or self.root
        install_dir = install_dir or name
        folder = lib / "steamapps" / "common" / install_dir
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "game.bin").write_text("x")
        manifest = lib / "steamapps" / f"appmanifest_{app_id}.acf"
        manifest.write_text(manifest_text(app_id, name, install_dir, **kwargs))
        return manifest

    def log(self, line: str) -> None:
        with open(self.root / "logs" / "content_log.txt", "a") as f:
            f.write(f"[2026-11-05 13:38:40] {line}\n")


class FakeClient:
    def __init__(self) -> None:
        self.is_running = True
        self.urls: list[str] = []
        self.calls: list[str] = []
        self.command = ["steam"]
        self.wake_command: list[str] = []
        self.calls_file = None
        self.wakes = 0
        # What this client does with a steam:// command (None: nothing, like Big Picture mode)
        self.on_url: Any = None
        # What this client does right when it starts
        self.on_start: Any = None

    def running(self) -> bool:
        return self.is_running

    def wait_exit(self, timeout: float) -> bool:
        return not self.is_running

    def stop(self, timeout: float = 90) -> bool:
        self.calls.append("stop")
        self.is_running = False
        return True

    def start(self, wait_exit: float = 0) -> bool:
        if self.is_running:
            return False
        self.calls.append("start")
        self.is_running = True
        if self.on_start:
            self.on_start()
        return True

    def open_url(self, url: str, own: bool = True) -> None:
        self.urls.append(url)
        if self.on_url:
            self.on_url(url)

    def wake_display(self) -> None:
        self.wakes += 1


@pytest.fixture
def fake_steam(tmp_path: Path) -> FakeSteam:
    return FakeSteam(tmp_path)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any, bool]]:
    """What was published: (kind, topic, payload, retain); nothing goes to a broker."""
    messages: list[tuple[str, str, Any, bool]] = []

    def publish(self: context.Context, kind: str, topic: str, payload: str, retain: bool = False) -> None:
        import json

        try:
            body = json.loads(payload)
        except ValueError:
            body = payload
        messages.append((kind, topic, body, retain))

    monkeypatch.setattr(context.Context, "publish", publish)
    return messages


@pytest.fixture
def ctx(tmp_path: Path, fake_steam: FakeSteam, monkeypatch: pytest.MonkeyPatch) -> context.Context:
    monkeypatch.setattr(steam, "running_app_id", lambda proc="/proc": 0)
    monkeypatch.setattr(steam, "running_apps", lambda proc="/proc": {})
    monkeypatch.setattr(steam, "folder_processes", lambda folder, proc="/proc": [])
    state = tmp_path / "state"
    state.mkdir()
    client = FakeClient()
    # A client in desktop mode: it names the game in its log as soon as it gets steam://validate
    client.on_url = lambda url: fake_steam.log(f"Start validating appID {url.rsplit('/', 1)[1]} on BuildID 1") if "/validate/" in url else None
    return context.Context(
        settings=Settings(),
        names=Names(""),
        creds=Credentials("user", "secret"),
        steam_root=str(fake_steam.root),
        client=client,  # type: ignore[arg-type]
        drives=DriveMap(tmp_path / "drives.json", mounts=lambda: list(fake_steam.mounts), key=lambda m: m.source),
        state=state,
    )
