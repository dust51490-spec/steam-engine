"""Small helpers shared by the agent and the jobs: the log, times, files Steam writes meanwhile,
and the locks that keep two jobs or two reports from running at once."""

from __future__ import annotations

import fcntl
import os
import time
from datetime import datetime, timezone
from pathlib import Path

GB = 1024**3
MB = 1024**2


class Log:
    """A log file with the lines of the Windows side ("2026-10-31 12:34:56  text", local time).
    Past max_bytes the file becomes <name>.old (one old part is kept). Never raises."""

    def __init__(self, path: Path, max_bytes: int = MB, echo: bool = False) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.echo = echo
        self._problems: dict[str, str] = {}

    def __call__(self, message: str) -> None:
        line = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "  " + message
        if self.echo:
            print(line, flush=True)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                size = f.tell()
            if size > self.max_bytes:
                os.replace(self.path, self.path.with_name(self.path.name + ".old"))
        except OSError:
            pass

    def problem(self, key: str, message: str, fixed_text: str = "") -> None:
        """A problem that comes back every round is logged once, and again only when its text
        changes. An empty message ends it (fixed_text is logged then, if given)."""
        last = self._problems.get(key)
        if message:
            if message != last:
                self._problems[key] = message
                self(f"Warning: {message}")
        elif last:
            del self._problems[key]
            if fixed_text:
                self(fixed_text)


def utc_iso(when: datetime | float | None = None) -> str:
    """ISO 8601 in UTC with the offset written out, e.g. 2026-10-31T12:34:56+00:00."""
    if when is None:
        when = datetime.now(timezone.utc)
    elif isinstance(when, (int, float)):
        when = datetime.fromtimestamp(when, timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00"


def read_text(path: str | os.PathLike[str]) -> str | None:
    """A whole text file (UTF-8, a BOM is left out); None when it is missing or cannot be read."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_tail(path: str | os.PathLike[str], max_bytes: int = 65536) -> str | None:
    """The last max_bytes of a text file. A line cut off at the start is left out. None when the
    file is missing or cannot be read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            # One byte more before the cut: a line break there means the first line is whole
            count = min(max_bytes + 1, size)
            f.seek(size - count)
            data = f.read(count)
    except OSError:
        return None
    if count == size:
        return data.decode("utf-8", errors="replace")
    cut = data.find(b"\n")
    if cut < 0:
        return ""
    return data[cut + 1 :].decode("utf-8", errors="replace")


def read_new_lines(path: str | os.PathLike[str], offset: int) -> tuple[list[str], int]:
    """Complete lines appended to a log since offset (bytes), and the new offset: it only moves
    past the last complete line, so a line still being written comes whole with the next call. A log
    shorter than offset was started anew and is read from its beginning."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size < offset:
                offset = 0
            count = min(16 * MB, size - offset)
            if count <= 0:
                return [], offset
            f.seek(offset)
            data = f.read(count)
    except OSError:
        return [], offset
    last = data.rfind(b"\n")
    if last < 0:
        return [], offset
    text = data[: last + 1].decode("utf-8", errors="replace")
    return [line for line in text.replace("\r", "").split("\n") if line], offset + last + 1


def file_size(path: str | os.PathLike[str]) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def write_atomic(path: str | os.PathLike[str], data: bytes | str) -> None:
    """Writes through a temporary file next to the target: a failed write never leaves an empty or
    cut-off file. The file keeps the usual mode of a new file."""
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class FileLock:
    """A lock between processes (flock on a file). The kernel frees it when the process ends, also
    when it is killed, like the named mutex of the Windows side."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self, timeout: float = 0.0, step: float = 0.2) -> bool:
        """True when this process owns the lock now; False when another one holds it longer than
        timeout seconds."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(min(step, max(0.01, deadline - time.monotonic())))

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None
