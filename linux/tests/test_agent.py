"""The agent's commands and its choice of the last-input source."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from steamengine import agent, context, idle
from steamengine.util import Log


@pytest.fixture
def started(ctx: context.Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[agent.Agent, list[tuple[str, ...]], list[list[str]]]:
    """An agent whose jobs and programs are only noted."""
    jobs: list[tuple[str, ...]] = []
    programs: list[list[str]] = []
    monkeypatch.setattr(context, "start_job", lambda *args: jobs.append(args))
    a = agent.Agent(ctx, Log(tmp_path / "agent.log"))
    monkeypatch.setattr(a, "_run_detached", lambda argv, what: programs.append(argv))
    return a, jobs, programs


def test_commands_start_the_right_job(started: tuple[agent.Agent, list, list], ctx: context.Context, tmp_path: Path) -> None:
    a, jobs, programs = started
    for command in ("install:3f9a0c1e:440@d,570", "install:440", "uninstall:440", "move:440@d", "launch:440"):
        a._handle(command)
    assert jobs == [
        ("install", "--app-ids", "440@d,570", "--job-id", "3f9a0c1e"),
        ("install", "--app-ids", "440"),
        ("uninstall", "--app-id", "440"),
        ("move", "--app-id", "440", "--drive", "d"),
    ]
    # A game start is no call of a job: its input may count as somebody at the PC
    assert ctx.client.urls == ["steam://rungameid/440"]  # type: ignore[attr-defined]
    # What is no command starts nothing, whatever it holds
    for odd in ("install:", "install:440;rm -rf /", "uninstall:440,570", "move:440@/etc", "move:440", "launch:x", "run:", "format c:", ""):
        a._handle(odd)
    assert len(jobs) == 4 and programs == []
    assert "Unknown command ignored" in (tmp_path / "agent.log").read_text()


def test_run_starts_only_what_the_plugin_file_names(started: tuple[agent.Agent, list, list], tmp_path: Path) -> None:
    a, _jobs, programs = started
    a._plugins.commands = {"Backup": ["/usr/bin/backup", "--quiet"]}
    a._handle("run:backup")
    a._handle("run:backup:games")
    a._handle("run:other")
    a._handle("run:backup:$(reboot)")
    assert programs == [["/usr/bin/backup", "--quiet"], ["/usr/bin/backup", "--quiet", "games"]]
    assert "run:other is not in the plugin file" in (tmp_path / "agent.log").read_text()


def test_a_retained_command_is_ignored_and_a_failing_one_does_not_stop_the_agent(started: tuple[agent.Agent, list, list], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a, jobs, _programs = started
    a._on_message("uninstall:440", True)
    assert a._commands.empty()
    a._on_message("  UNINSTALL:440 \n", False)
    a._on_message("ping", False)

    def fail(*args: Any) -> None:
        raise OSError("no such program")

    monkeypatch.setattr(context, "start_job", fail)

    class Conn:
        connected = threading.Event()

    a._conn = Conn()  # type: ignore[assignment]
    a._wait_commands(1.5)
    log = (tmp_path / "agent.log").read_text()
    assert "Retained command ignored" in log and "Command 'uninstall:440' failed: no such program" in log
    # The command after the failing one was still taken
    assert "Command ping received" in log and jobs == []


def test_last_input_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first source that works, in the order of the session; none at all is said, not fatal."""
    notes: list[str] = []

    class Works(idle.IdleSource):
        pass

    class Unsupported(idle.WaylandIdle):
        def __init__(self, log: Any) -> None:
            raise idle.WaylandUnsupported("no ext-idle-notify-v1")

    def broken() -> idle.IdleSource:
        raise RuntimeError("no session bus")

    monkeypatch.setattr(idle, "WaylandIdle", Unsupported)
    monkeypatch.setattr(idle, "GnomeIdle", Works)
    monkeypatch.setattr(idle, "X11Idle", broken)
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    assert isinstance(idle.make_source("", notes.append), Works) and notes[-1] == "Last input: from gnome."
    # A source asked for by name is the only one tried
    assert type(idle.make_source("x11", notes.append)) is idle.IdleSource
    assert "the last input is unknown (x11: no session bus)" in notes[-1]
    # Under Wayland X11 is not tried by itself: it would only see X programs
    monkeypatch.setattr(idle, "GnomeIdle", broken)
    monkeypatch.setattr(idle, "X11Idle", Works)
    assert type(idle.make_source("", notes.append)) is idle.IdleSource
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    assert isinstance(idle.make_source("", notes.append), Works) and notes[-1] == "Last input: from x11."
    assert type(idle.make_source("none", notes.append)) is idle.IdleSource and "switched off" in notes[-1]


# --- the Wayland idle client against a made-up compositor ------------------------------------------


class Compositor:
    """A compositor that speaks just enough Wayland: the registry with a seat and (in the version
    given, 0 for none) ext_idle_notifier_v1, and the two events of an idle notification."""

    def __init__(self, path: Path, notifier_version: int) -> None:
        import socket

        self.notifier_version = notifier_version
        self.requests: list[tuple[int, int, bytes]] = []
        self.conn: Any = None
        self.ready = threading.Event()
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(str(path))
        self.server.listen(1)
        threading.Thread(target=self._serve, daemon=True).start()

    @staticmethod
    def message(obj: int, opcode: int, args: bytes = b"") -> bytes:
        import struct

        return struct.pack("<II", obj, ((8 + len(args)) << 16) | opcode) + args

    def _global(self, name: int, interface: str, version: int) -> bytes:
        import struct

        return self.message(2, 0, struct.pack("<I", name) + idle._wl_string(interface) + struct.pack("<I", version))

    def _serve(self) -> None:
        import struct

        self.conn, _ = self.server.accept()
        buffer = b""
        while True:
            try:
                chunk = self.conn.recv(4096)
            except OSError:
                return
            if not chunk:
                return
            buffer += chunk
            while len(buffer) >= 8:
                obj, word = struct.unpack_from("<II", buffer)
                size = word >> 16
                if len(buffer) < size:
                    break
                args, buffer = buffer[8:size], buffer[size:]
                self.requests.append((obj, word & 0xFFFF, args))
                if obj == 1 and word & 0xFFFF == 0:  # wl_display.sync
                    callback = struct.unpack("<I", args)[0]
                    reply = b""
                    if callback == 3:
                        reply += self._global(10, "wl_compositor", 5) + self._global(11, "wl_seat", 8)
                        if self.notifier_version:
                            reply += self._global(12, "ext_idle_notifier_v1", self.notifier_version)
                    self.conn.sendall(reply + self.message(callback, 0, struct.pack("<I", 0)))
                    if callback == 7:
                        self.ready.set()

    def event(self, opcode: int) -> None:
        self.conn.sendall(self.message(6, opcode))  # the notification: 0 idled, 1 resumed

    def close(self) -> None:
        import socket

        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()


def until(check: Any, seconds: float = 3.0) -> bool:
    import time

    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_wayland_last_input(tmp_path: Path) -> None:
    import struct
    import time

    notes: list[str] = []
    compositor = Compositor(tmp_path / "wayland-0", notifier_version=2)
    source = idle.WaylandIdle(notes.append, timeout_ms=5000, path=str(tmp_path / "wayland-0"))
    try:
        assert compositor.ready.wait(3) and source.input_only
        # Asked for input only (request 2 of the notifier), with the timeout and the seat
        notifier = [r for r in compositor.requests if r[0] == idle._WaylandLink.NOTIFIER]
        assert [(opcode, struct.unpack("<III", args)) for _obj, opcode, args in notifier] == [(2, (6, 5000, 4))]
        # Input right now, as far as known
        assert abs(source.last_input() - time.time()) < 1  # type: ignore[operator]
        compositor.event(0)  # no input for the timeout
        assert until(lambda: time.time() - (source.last_input() or 0) >= 4.5)
        assert time.time() - source.last_input() < 8  # type: ignore[operator]
        compositor.event(1)  # input again
        assert until(lambda: time.time() - (source.last_input() or 0) < 1)
        # The compositor goes away (a logout): unknown, and said once
        compositor.close()
        assert until(lambda: source.last_input() is None)
        assert until(lambda: any("connection to the Wayland compositor lost" in note for note in notes))
    finally:
        source.close()


def test_wayland_compositors_that_cannot_tell(tmp_path: Path) -> None:
    # Version 1 of the protocol: the older request, where a playing video counts as input too
    old = Compositor(tmp_path / "old", notifier_version=1)
    source = idle.WaylandIdle(lambda note: None, path=str(tmp_path / "old"))
    try:
        assert old.ready.wait(3) and not source.input_only
        assert [opcode for obj, opcode, _args in old.requests if obj == idle._WaylandLink.NOTIFIER] == [1]
    finally:
        source.close()
    # No ext-idle-notify-v1 at all (GNOME): another source has to do it
    Compositor(tmp_path / "none", notifier_version=0)
    with pytest.raises(idle.WaylandUnsupported, match="does not offer ext-idle-notify-v1"):
        idle.WaylandIdle(lambda note: None, path=str(tmp_path / "none"))
    with pytest.raises(idle.WaylandUnsupported, match="no Wayland compositor"):
        idle.WaylandIdle(lambda note: None, path=str(tmp_path / "missing"))
