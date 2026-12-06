"""Plugins: commands of your own that Home Assistant can start, and "busy" sensors that keep the PC
from being shut down while a program of yours runs.

A local file, ~/.config/steam-engine/plugins.ini (see linux/plugins.example.ini):

    [command:my_backup]
    run = /home/me/bin/backup.sh --quick

    [busy:my_backup]
    processes = rsync, restic
    after_sec = 60

A command becomes a button in Home Assistant that sends 'run:<name>'; only commands from this file
are ever started, never anything that comes over MQTT. A busy entry becomes a sensor that is on
while one of the processes runs (and after_sec longer); give it the label "PC busy" in Home
Assistant. Names: A-Z, a-z, 0-9 and _.
"""

from __future__ import annotations

import configparser
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import discovery, steam
from .config import Names

_NAME = re.compile(r"[A-Za-z0-9_]+")


@dataclass
class Plugins:
    commands: dict[str, list[str]] = field(default_factory=dict)  # name -> program and arguments
    busy: dict[str, tuple[list[str], int]] = field(default_factory=dict)  # name -> processes, after_sec
    # The file was read (or is not there); only then entities of removed plugins are cleared
    readable: bool = True
    # The discovery topics of all names in the file, also of entries left out for a mistake (a typo
    # must not delete an entity together with its label "PC busy")
    declared: list[str] = field(default_factory=list)


def load(path: Path, names: Names, log: Callable[[str], None]) -> Plugins:
    result = Plugins()
    if not path.exists():
        return result
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as f:
            parser.read_file(f)
    except (OSError, configparser.Error, UnicodeDecodeError) as err:
        log(f"Warning: plugin file not readable, no plugins: {err}")
        result.readable = False
        return result
    for section in parser.sections():
        kind, sep, name = section.partition(":")
        kind = kind.strip().lower()
        name = name.strip()
        if not sep or kind not in ("command", "busy"):
            log(f"Warning: plugins.ini: section [{section}] is neither [command:<name>] nor [busy:<name>], left out.")
            continue
        result.declared.append(discovery.plugin_topic(names, kind, name))
        # The name goes into topics, entity IDs and templates: no '-', ' ' or other characters
        if not _NAME.fullmatch(name):
            log(f"Warning: plugins.ini: {kind} name '{name}' may only contain A-Z, a-z, 0-9 and _, left out.")
            continue
        if kind == "command":
            try:
                argv = shlex.split(parser.get(section, "run", fallback=""))
            except ValueError as err:
                log(f"Warning: plugins.ini: command '{name}': run cannot be read ({err}), left out.")
                continue
            if not argv:
                log(f"Warning: plugins.ini: command '{name}' needs run = <program>, left out.")
                continue
            result.commands[name] = argv
            continue
        procs = [p.strip() for p in parser.get(section, "processes", fallback="").split(",") if p.strip()]
        if not procs:
            log(f"Warning: plugins.ini: busy entry '{name}' has no processes, left out.")
            continue
        after_text = parser.get(section, "after_sec", fallback="0").strip()
        if not after_text.isdigit():
            log(f"Warning: plugins.ini: after_sec of busy entry '{name}' is no number, 0 used.")
        result.busy[name] = (procs, int(after_text) if after_text.isdigit() else 0)
    return result


class BusyState:
    """Per busy entry ON while one of its processes runs, and after_sec longer."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}

    def collect(self, plugins: Plugins, proc: str = "/proc") -> dict[str, str]:
        if not plugins.busy:
            return {}
        running = set()
        for p in steam.processes(proc):
            running.add(p.name)
            if p.argv:
                running.add(p.argv[0].rpartition("/")[2])
        now = time.monotonic()
        out: dict[str, str] = {}
        for name in sorted(plugins.busy):
            procs, after = plugins.busy[name]
            if any(p in running for p in procs):
                self._seen[name] = now
            on = name in self._seen and now - self._seen[name] < max(after, 1)
            out[name.lower()] = "ON" if on else "OFF"
        return out
