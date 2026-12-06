"""What the agent, the report and the jobs share: the settings of this PC, its files, the job lock
and the marker of a running install job."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import mqtt, steam
from .config import (
    Credentials,
    Names,
    Settings,
    computer_name,
    config_dir,
    load_credentials,
    load_settings,
    names_of,
    state_dir,
)
from .drives import DriveMap
from .util import FileLock, read_text


@dataclass
class Context:
    settings: Settings
    names: Names
    creds: Credentials
    steam_root: str
    client: steam.Client
    drives: DriveMap
    state: Path

    @classmethod
    def load(cls) -> "Context":
        """Raises ValueError when it is unknown which PC this is (see config.names_of)."""
        settings = load_settings()
        names = names_of(settings)
        root = steam.find_steam_root(settings)
        state = state_dir()
        state.mkdir(parents=True, exist_ok=True)
        return cls(
            settings=settings,
            names=names,
            creds=load_credentials(),
            steam_root=root,
            client=steam.Client(
                steam.steam_command(settings, root),
                wake_command=steam.display_wake_command(settings.wake_display),
                calls_file=state / "own_steam_calls.txt",
            ),
            drives=DriveMap(config_dir() / "drives.json"),
            state=state,
        )

    # --- files ------------------------------------------------------------------------------------

    def file(self, name: str) -> Path:
        return self.state / name

    @property
    def install_lock(self) -> Path:
        """Names the running install job; left behind, it tells the report that the job was
        interrupted."""
        return self.file("install.lock")

    @property
    def install_final(self) -> Path:
        """The end state of a job that could not be sent (MQTT down); the report sends it later."""
        return self.file("install_final.json")

    @property
    def space_test(self) -> Path:
        return self.file("space_test_free_gb.txt")

    @property
    def content_log(self) -> str:
        return os.path.join(self.steam_root, "logs", "content_log.txt")

    @property
    def connection_log(self) -> str:
        return os.path.join(self.steam_root, "logs", "connection_log.txt")

    # --- MQTT -------------------------------------------------------------------------------------

    def client_id(self, kind: str) -> str:
        return f"{computer_name().lower()}-steam-{kind}"

    def publish(self, kind: str, topic: str, payload: str, retain: bool = False) -> None:
        """One message with QoS 1, as the client <computer>-steam-<kind>. Raises mqtt.MqttError."""
        if not self.creds.usable:
            raise mqtt.MqttError(f"MQTT login not usable: {self.creds.problem}")
        mqtt.publish(self.settings.mqtt_host, self.settings.mqtt_port, self.creds, self.client_id(kind), topic, payload, retain=retain)

    # --- job lock ---------------------------------------------------------------------------------

    def job_lock(self) -> FileLock:
        """One Steam job at a time: the install and the uninstall job hold this lock while they
        work. The kernel frees it when the process ends, also when it is killed."""
        return FileLock(self.file("job.lock"))


# --- marker of an install job ---------------------------------------------------------------------


@dataclass
class Marker:
    """The install job named in install.lock: its PID, app IDs and job ID from Home Assistant, and
    whether that process still runs."""

    pid: int = 0
    app_ids: list[str] = field(default_factory=list)
    job: str = ""
    running: bool = False


def write_marker(path: Path, app_ids: list[str], job: str = "") -> None:
    path.write_text(f"{os.getpid()}\n{','.join(app_ids)}\n{job}\n", encoding="ascii")


def process_start(pid: int, proc: str = "/proc") -> float:
    """When a process started, as a time of the clock: from its start in ticks since the boot
    (/proc/<pid>/stat) and the boot time (/proc/stat). Not the time stamp of /proc/<pid>: the
    kernel makes that entry anew when it has dropped it, with the time of that moment, and a job
    that runs for an hour would look younger than its own marker. Raises OSError when not known."""
    try:
        fields = (Path(proc) / str(pid) / "stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
        boot = next(int(line.split()[1]) for line in (Path(proc) / "stat").read_text(encoding="ascii", errors="replace").splitlines() if line.startswith("btime "))
        return boot + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (StopIteration, IndexError, ValueError) as err:
        raise OSError(f"start time of process {pid} not readable: {err}") from None


def read_marker(path: Path, proc: str = "/proc") -> Marker:
    marker = Marker()
    text = read_text(path)
    if not text:
        return marker
    lines = text.splitlines()
    if lines and lines[0].strip().isdigit():
        marker.pid = int(lines[0].strip())
    if len(lines) > 1:
        marker.app_ids = [p.strip() for p in lines[1].split(",") if p.strip().isdigit()]
    if len(lines) > 2 and re.fullmatch(r"[a-z0-9]{1,16}", lines[2].strip()):
        marker.job = lines[2].strip()
    if marker.pid > 0:
        # A PID can be used again after a restart: the process must be one of ours and older than
        # the file
        try:
            cmdline = (Path(proc) / str(marker.pid) / "cmdline").read_bytes()
            started = process_start(marker.pid, proc)
            marker.running = b"steamengine" in cmdline and started <= path.stat().st_mtime + 2
        except OSError:
            marker.running = False
    return marker


# --- starting the jobs ----------------------------------------------------------------------------


def job_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "steamengine", *args]


def job_environment() -> dict[str, str]:
    """The environment of a job: this package must be found, wherever it was started from."""
    env = dict(os.environ)
    package_parent = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = package_parent + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def start_job(*args: str) -> subprocess.Popen[bytes]:
    """Starts a job as a process of its own (its own session: it goes on when the agent ends)."""
    return subprocess.Popen(  # noqa: S603
        job_command(*args),
        env=job_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
