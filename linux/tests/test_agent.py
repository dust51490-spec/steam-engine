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
