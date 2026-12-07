"""The streaming host: the count from its log, where it is looked for, and what the agent sends.

The cases of count_clients are those of windows/tests/Stream.Tests.ps1, so both agents count alike.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from steamengine import stream

CONNECTED = "[2026-12-02 20:01:05.123]: Info: CLIENT CONNECTED"
DISCONNECTED = "[2026-12-02 20:31:05.123]: Info: CLIENT DISCONNECTED"
HOST_ID = "0A1B2C3D-1111-2222-3333-444455556666"


def session(n: int) -> str:
    return f"[2026-12-02 20:01:04.000]: Info: New streaming session started [active sessions: {n}]"


def test_count_clients() -> None:
    assert stream.count_clients(0, []) == 0
    assert stream.count_clients(0, [CONNECTED]) == 1
    assert stream.count_clients(1, [DISCONNECTED]) == 0
    assert stream.count_clients(0, [DISCONNECTED]) == 0
    assert stream.count_clients(-3, []) == 0
    assert stream.count_clients(0, [session(1), CONNECTED, session(2), CONNECTED]) == 2
    assert stream.count_clients(0, [session(1), CONNECTED, DISCONNECTED, session(1), CONNECTED]) == 1


def test_a_session_line_takes_back_a_client_that_never_disconnected() -> None:
    # The host stopped during a session: no DISCONNECTED line. The next session is the only one
    assert stream.count_clients(1, [session(1)]) == 0
    assert stream.count_clients(1, [session(1), CONNECTED]) == 1
    # It never raises the count
    assert stream.count_clients(0, [session(3)]) == 0
    assert stream.count_clients(1, [session(3)]) == 1


def test_only_whole_lines_of_the_host_count() -> None:
    lines = [
        "CLIENT CONNECTED",
        "[2026-12-02 20:01:05.123]: Info: CLIENT CONNECTED from 192.168.1.20",
        "[2026-12-02 20:01:05.123]: Info: name of the client: CLIENT CONNECTED x",
        "[2026-12-02 20:01:05.123]: Info: client connected",
        "[2026-12-02 20:01:05.123]: Debug: something [active sessions: x]",
    ]
    assert stream.count_clients(0, lines) == 0
    assert stream.count_clients(0, [CONNECTED + "\r", "[x]: Warning: CLIENT CONNECTED  "]) == 2


def test_conf_path(tmp_path: Path) -> None:
    folder = str(tmp_path)
    assert stream.conf_path(None, "log_path", folder, "sunshine.log") == os.path.join(folder, "sunshine.log")
    conf = '# log_path = /nowhere/x.log\nlog_path = logs/host.log \nfile_state = "/var/lib/host/state.json"\n'
    assert stream.conf_path(conf, "log_path", folder, "sunshine.log") == os.path.join(folder, "logs", "host.log")
    assert stream.conf_path(conf, "file_state", folder, "sunshine_state.json") == "/var/lib/host/state.json"
    assert stream.conf_path("log_path =\n", "log_path", folder, "sunshine.log") == os.path.join(folder, "sunshine.log")
    assert stream.conf_path("min_log_level = info\n", "log_path", folder, "sunshine.log") == os.path.join(folder, "sunshine.log")


def test_read_host_id(tmp_path: Path) -> None:
    state = tmp_path / "sunshine_state.json"
    assert stream.read_host_id(str(state)) == ""
    assert stream.read_host_id("") == ""
    state.write_text('{"root": {"uniqueid": "' + HOST_ID + '", "named_devices": [{"name": "TV", "uuid": "9"}]}}')
    assert stream.read_host_id(str(state)) == HOST_ID
    state.write_text('{"root": {"uniqueid": "not-an-id"}}')
    assert stream.read_host_id(str(state)) == ""


# --- where the host is looked for -----------------------------------------------------------------


def fake_proc(tmp: Path, processes: dict[int, tuple[str, list[str]]]) -> str:
    """A /proc with these processes: pid -> (exe, argv)."""
    proc = tmp / "proc"
    for pid, (exe, argv) in processes.items():
        folder = proc / str(pid)
        folder.mkdir(parents=True)
        (folder / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
        os.symlink(exe, folder / "exe")
    proc.mkdir(parents=True, exist_ok=True)
    return str(proc)


def host_folder(home: Path, name: str = ".config/sunshine", log: str = "") -> Path:
    folder = home / name
    folder.mkdir(parents=True)
    (folder / "sunshine.log").write_text(log)
    return folder


def systemctl(units: str, code: int = 0) -> Any:
    def run(argv: list[str], **_kw: Any) -> "subprocess.CompletedProcess[str]":
        assert argv[:3] == ["systemctl", "--user", "list-unit-files"]
        return subprocess.CompletedProcess(argv, code, units, "")

    return run


def test_service_kinds() -> None:
    units = (
        "app-dev.lizardbyte.app.Sunshine.service enabled  disabled\n"
        "sunshine.service                        alias    -\n"
        "pipewire.service                        enabled  enabled\n"
        "sunshine-helper.timer                   enabled  enabled\n"
    )
    assert stream.service_kinds(systemctl(units)) == ["sunshine"]
    # Apollo has no Linux version: a unit of that name is not a host
    assert stream.service_kinds(systemctl("apollo.service disabled enabled\nsunshine.service disabled enabled\n")) == ["sunshine"]
    assert stream.service_kinds(systemctl("sunshine.service masked enabled\nnotsunshine.service enabled -\n")) == []
    assert stream.service_kinds(systemctl("")) == []
    with pytest.raises(OSError):
        stream.service_kinds(systemctl("", code=1))


def test_host_by_service_also_when_it_does_not_run(tmp_path: Path) -> None:
    home = tmp_path / "home"
    folder = host_folder(home)
    host = stream.find_host(proc=fake_proc(tmp_path, {}), home=str(home), env={}, services=lambda: ["sunshine"])
    assert host == stream.Host("sunshine", str(folder / "sunshine.log"), str(folder / "sunshine_state.json"), "sunshine", "service")
    assert stream.find_host(proc=fake_proc(tmp_path, {}), home=str(home), env={}, services=lambda: []) is None


def test_host_by_process(tmp_path: Path) -> None:
    home = tmp_path / "home"
    folder = host_folder(home)
    proc = fake_proc(tmp_path, {7: ("/home/linuxbrew/.linuxbrew/opt/sunshine/bin/sunshine", ["sunshine"]), 8: ("/usr/bin/bash", ["bash", "sunshine"])})

    def no_services() -> list[str]:
        raise AssertionError("process_only must not list the services")

    host = stream.find_host(process_only=True, proc=proc, home=str(home), env={}, services=no_services)
    assert host is not None
    assert (host.kind, host.source, host.process, host.log_path) == ("sunshine", "process", "sunshine", str(folder / "sunshine.log"))
    # With a service of the same kind it counts as found by the service
    host = stream.find_host(proc=proc, home=str(home), env={}, services=lambda: ["sunshine"])
    assert host is not None and host.source == "service"


def test_host_folder(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # Nothing there yet: the usual place
    assert stream.make_host("sunshine", "service", home=str(home), env={}).log_path == str(home / ".config" / "sunshine" / "sunshine.log")
    # XDG_CONFIG_HOME, as the host takes it
    assert stream.make_host("sunshine", "service", home=str(home), env={"XDG_CONFIG_HOME": "/x/cfg"}).log_path == "/x/cfg/sunshine/sunshine.log"
    # The Flatpak's own folder, when its log is the one written last
    native = host_folder(home)
    flatpak = host_folder(home, ".var/app/dev.lizardbyte.app.Sunshine/config/sunshine")
    os.utime(native / "sunshine.log", (1000, 1000))
    os.utime(flatpak / "sunshine.log", (2000, 2000))
    assert stream.make_host("sunshine", "service", home=str(home), env={}).log_path == str(flatpak / "sunshine.log")
    # The configuration file the host was started with, and its log_path
    other = tmp_path / "other"
    other.mkdir()
    (other / "my.conf").write_text("log_path = host.log\n")
    host = stream.make_host("sunshine", "process", "sunshine", ("sunshine", str(other / "my.conf")), home=str(home), env={})
    assert host.log_path == str(other / "host.log") and host.state_path == str(other / "sunshine_state.json")


# --- following the log ----------------------------------------------------------------------------


def a_host(tmp_path: Path) -> tuple[stream.Host, Path]:
    log = tmp_path / "sunshine.log"
    return stream.Host("sunshine", str(log), str(tmp_path / "sunshine_state.json"), "sunshine", "service"), log


def test_watch_follows_the_log(tmp_path: Path) -> None:
    host, log = a_host(tmp_path)
    watch = stream.Watch(host)
    # No log: 0, and no change
    assert watch.update() is False and watch.clients == 0
    log.write_text("[1]: Info: started\n" + session(1) + "\n" + CONNECTED + "\n")
    assert watch.update() is True and watch.clients == 1
    assert watch.update() is False
    # A line still being written counts when it is whole
    with log.open("a") as f:
        f.write(DISCONNECTED[:20])
    assert watch.update() is False and watch.clients == 1
    with log.open("a") as f:
        f.write(DISCONNECTED[20:] + "\n")
    assert watch.update() is True and watch.clients == 0


def test_a_new_log_is_counted_anew(tmp_path: Path) -> None:
    host, log = a_host(tmp_path)
    log.write_text("[1]: Info: started\n" + CONNECTED + "\n" + CONNECTED + "\n")
    watch = stream.Watch(host)
    watch.update()
    assert watch.clients == 2
    # The host started again: the old log was renamed, the new one is longer than the old one was
    os.rename(log, tmp_path / "sunshine.log.1")
    log.write_text("[2]: Info: started again\n" + "[2]: Info: something else\n" * 20 + CONNECTED + "\n")
    assert watch.update() is True and watch.clients == 1
    # A shorter one too
    log.write_text("[3]: Info: x\n")
    assert watch.update() is True and watch.clients == 0
    log.unlink()
    assert watch.update() is False and watch.clients == 0


def test_only_the_end_of_a_long_log_is_read(tmp_path: Path) -> None:
    host, log = a_host(tmp_path)
    log.write_text("[1]: Info: started\n" + (CONNECTED + "\n") * 50 + "[1]: Info: filler\n" * 200 + CONNECTED + "\n")
    watch = stream.Watch(host)
    watch.update(tail_bytes=300)
    assert watch.clients == 1


def test_no_client_while_the_host_does_not_run(tmp_path: Path) -> None:
    host, log = a_host(tmp_path)
    log.write_text("[1]: Info: started\n" + CONNECTED + "\n")
    running = fake_proc(tmp_path / "a", {7: ("/usr/bin/sunshine", ["sunshine"])})
    watch = stream.Watch(host, proc=running)
    assert watch.update(check_process=True) is True and watch.clients == 1
    watch = stream.Watch(host, proc=fake_proc(tmp_path / "b", {}))
    assert watch.update(check_process=True) is False and watch.clients == 0


# --- the agent's side -----------------------------------------------------------------------------


class Finder:
    def __init__(self) -> None:
        self.host: stream.Host | None = None
        self.error: Exception | None = None
        self.calls: list[bool] = []

    def __call__(self, process_only: bool = False) -> stream.Host | None:
        self.calls.append(process_only)
        if self.error and not process_only:
            raise self.error
        return self.host


def test_streaming_search_and_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(stream.time, "monotonic", lambda: clock[0])
    host, log = a_host(tmp_path)
    notes: list[str] = []
    find = Finder()
    s = stream.Streaming(notes.append, find, proc=fake_proc(tmp_path, {7: ("/usr/bin/sunshine", ["sunshine"])}))
    # No host: searched, the entity is cleared, no fields
    assert s.search() is False
    assert (s.searched, s.discovery_due, s.state(), find.calls) == (True, True, {}, [False])
    s.discovery_due = False
    # Until the next full search only running processes are looked for
    clock[0] += 20
    assert s.search() is False and find.calls == [False, True] and s.discovery_due is False
    # A host appears
    log.write_text("[1]: Info: started\n" + CONNECTED + "\n")
    find.host = host
    clock[0] += 20
    assert s.search() is True
    assert s.discovery_due is True and s.state() == {"stream_clients": 1, "stream_host": "sunshine"}
    assert notes == ["Streaming host found: sunshine (service), 1 client(s) connected."]
    s.discovery_due = False
    # Known: nothing is searched until the next full search, which reads the ID again
    clock[0] += 20
    calls = len(find.calls)
    assert s.search() is False and len(find.calls) == calls
    (tmp_path / "sunshine_state.json").write_text('{"root": {"uniqueid": "' + HOST_ID + '"}}')
    clock[0] += stream.SEARCH_SEC
    assert s.search() is True and s.discovery_due is False
    assert s.state() == {"stream_clients": 1, "stream_host": "sunshine", "stream_host_id": HOST_ID}
    # Between the rounds: the log every POLL_SEC
    with log.open("a") as f:
        f.write(DISCONNECTED + "\n")
    assert s.poll() is True and s.state()["stream_clients"] == 0
    with log.open("a") as f:
        f.write(CONNECTED + "\n")
    assert s.poll() is False
    clock[0] += stream.POLL_SEC
    assert s.poll() is True and s.state()["stream_clients"] == 1
    # The service is gone
    find.host = None
    clock[0] += stream.SEARCH_SEC
    assert s.search() is True and s.discovery_due is True and s.state() == {}
    assert notes[-1] == "Streaming host sunshine no longer found."


def test_a_host_found_as_a_process_stays_known(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(stream.time, "monotonic", lambda: clock[0])
    host, log = a_host(tmp_path)
    log.write_text("[1]: Info: started\n" + CONNECTED + "\n")
    find = Finder()
    find.host = stream.Host("sunshine", host.log_path, host.state_path, "sunshine", "process")
    s = stream.Streaming(lambda _text: None, find, proc=fake_proc(tmp_path, {}))
    assert s.search() is True
    # Its process does not run (any more): no client, but the host stays
    assert s.state() == {"stream_clients": 0, "stream_host": "sunshine"}
    find.host = None
    clock[0] += stream.SEARCH_SEC
    assert s.search() is False and s.state() == {"stream_clients": 0, "stream_host": "sunshine"}


def test_nothing_is_cleared_while_no_search_has_worked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(stream.time, "monotonic", lambda: clock[0])
    find = Finder()
    find.error = OSError("no systemd")
    s = stream.Streaming(lambda _text: None, find)
    with pytest.raises(OSError):
        s.search()
    assert (s.searched, s.discovery_due) == (False, False)
    # The next rounds look for a running host only, and do not count as a search without one
    clock[0] += 20
    assert s.search() is False and find.calls == [False, True]
    assert (s.searched, s.discovery_due) == (False, False)


class Conn:
    def __init__(self) -> None:
        self.sent: dict[str, str] = {}

    def send(self, topic: str, payload: str, retain: bool = False) -> bool:
        self.sent[topic] = payload
        return True


def test_the_agent_announces_and_clears_the_entity(ctx: Any, tmp_path: Path) -> None:
    from steamengine import agent, discovery
    from steamengine.util import Log

    host, log = a_host(tmp_path)
    log.write_text("[1]: Info: started\n" + CONNECTED + "\n")
    find = Finder()
    a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
    a._stream = stream.Streaming(a.log, find, proc=fake_proc(tmp_path, {7: ("/usr/bin/sunshine", ["sunshine"])}))
    topic = discovery.stream_topic(a.names)
    announced = ctx.file("announced_plugins.txt")
    # An entity an earlier run announced is left alone until a search has worked
    announced.write_text(topic + "\n")
    conn = Conn()
    a._send_discovery(conn)  # type: ignore[arg-type]
    assert topic not in conn.sent and announced.read_text() == topic + "\n"
    # A host: announced, noted, and in the state
    find.host = host
    a._stream.search()
    assert a._stream.discovery_due
    a._send_discovery(conn)  # type: ignore[arg-type]
    assert not a._stream.discovery_due
    assert '"unique_id": "steam_pc_streaming"' in conn.sent[topic] and announced.read_text() == topic + "\n"
    state = a._state(a._scan())
    assert (state["stream_clients"], state["stream_host"]) == (1, "sunshine") and "stream_host_id" not in state
    # No host any more: cleared, and no fields
    find.host = None
    a._stream._next_search = 0.0
    a._stream.search()
    a._send_discovery(conn)  # type: ignore[arg-type]
    assert conn.sent[topic] == "" and announced.read_text() == ""
    assert "stream_clients" not in a._state(a._scan())
