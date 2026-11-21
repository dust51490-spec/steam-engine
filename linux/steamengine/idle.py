"""The time of the last keyboard or mouse input, which Home Assistant needs to tell an idle PC from
one somebody sits at (it never shuts a PC down that had input a moment ago).

Linux has no single place to ask, so there is one source per kind of desktop:

- wayland: the protocol ext-idle-notify-v1 (Hyprland, Sway and other wlroots compositors, KDE
  Plasma 6, COSMIC, niri), spoken directly over the compositor's socket, without a library. The
  compositor tells when there was no input for a few seconds and when input came back.
- gnome:   GNOME (Mutter) says how long there was no input, over D-Bus (asked with gdbus).
- x11:     the X screen saver extension (libXss), for sessions on X11.
- none:    the last input is unknown. Home Assistant then never counts the PC as idle, so it is not
           shut down by itself: the safe side, but no automatic shutdown.

"auto" takes the first one that works in this session.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import socket
import struct
import subprocess
import threading
import time
from typing import Callable


class IdleSource:
    """Where the last input comes from. last_input(): seconds since the epoch, None when unknown."""

    name = "none"

    def last_input(self) -> float | None:
        return None

    def close(self) -> None:
        pass


# --- Wayland: ext-idle-notify-v1 ------------------------------------------------------------------


class WaylandUnsupported(Exception):
    """This session has no Wayland compositor, or one without ext-idle-notify-v1."""


def wayland_socket_path() -> str | None:
    """The compositor's socket: WAYLAND_DISPLAY, else the only wayland-* socket of this user (a
    systemd service may not have the variable)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    display = os.environ.get("WAYLAND_DISPLAY")
    if display:
        return display if os.path.isabs(display) else os.path.join(runtime, display)
    try:
        found = sorted(n for n in os.listdir(runtime) if re.fullmatch(r"wayland-\d+", n))
    except OSError:
        return None
    return os.path.join(runtime, found[0]) if found else None


def _wl_string(text: str) -> bytes:
    data = text.encode("utf-8") + b"\0"
    return struct.pack("<I", len(data)) + data + b"\0" * (-len(data) % 4)


def _wl_message(obj: int, opcode: int, args: bytes = b"") -> bytes:
    return struct.pack("<II", obj, ((8 + len(args)) << 16) | opcode) + args


class _WaylandLink:
    """One connection to the compositor with an idle notification on it."""

    DISPLAY = 1
    REGISTRY = 2
    SEAT = 4
    NOTIFIER = 5
    NOTIFICATION = 6

    def __init__(self, path: str, timeout_ms: int) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self._buffer = b""
        try:
            self.sock.connect(path)
            self._setup(timeout_ms)
        except BaseException:
            self.sock.close()
            raise
        self.sock.settimeout(None)

    def _read(self) -> tuple[int, int, bytes]:
        """The next event: (object, opcode, arguments). Raises ConnectionError at the end."""
        while True:
            if len(self._buffer) >= 8:
                obj, word = struct.unpack_from("<II", self._buffer)
                size = word >> 16
                if size < 8:
                    raise ConnectionError("broken message from the compositor")
                if len(self._buffer) >= size:
                    args = self._buffer[8:size]
                    self._buffer = self._buffer[size:]
                    return obj, word & 0xFFFF, args
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("the compositor closed the connection")
            self._buffer += chunk

    def _sync(self, callback_id: int, on_event: Callable[[int, int, bytes], None]) -> None:
        """Asks the compositor to answer and handles every event up to that answer."""
        self.sock.sendall(_wl_message(self.DISPLAY, 0, struct.pack("<I", callback_id)))
        while True:
            obj, opcode, args = self._read()
            if obj == callback_id and opcode == 0:
                return
            self._check_error(obj, opcode, args)
            on_event(obj, opcode, args)

    @classmethod
    def _check_error(cls, obj: int, opcode: int, args: bytes) -> None:
        if obj == cls.DISPLAY and opcode == 0:
            # wl_display.error: object, code, message
            raise WaylandUnsupported("the compositor reported a protocol error")

    def _setup(self, timeout_ms: int) -> None:
        found: dict[str, tuple[int, int]] = {}

        def on_global(obj: int, opcode: int, args: bytes) -> None:
            if obj != self.REGISTRY or opcode != 0 or len(args) < 12:
                return
            name, length = struct.unpack_from("<II", args)
            interface = args[8 : 8 + length].rstrip(b"\0").decode("utf-8", errors="replace")
            version = struct.unpack_from("<I", args, 8 + length + (-length % 4))[0]
            if interface in ("wl_seat", "ext_idle_notifier_v1") and interface not in found:
                found[interface] = (name, version)

        # wl_display.get_registry, then every global the compositor has
        self.sock.sendall(_wl_message(self.DISPLAY, 1, struct.pack("<I", self.REGISTRY)))
        self._sync(3, on_global)
        if "ext_idle_notifier_v1" not in found:
            raise WaylandUnsupported("the compositor does not offer ext-idle-notify-v1")
        if "wl_seat" not in found:
            raise WaylandUnsupported("the compositor has no seat (no keyboard or mouse)")
        seat_name, _ = found["wl_seat"]
        notifier_name, notifier_version = found["ext_idle_notifier_v1"]
        version = min(notifier_version, 2)

        def bind(name: int, interface: str, ver: int, new_id: int) -> bytes:
            return _wl_message(self.REGISTRY, 0, struct.pack("<I", name) + _wl_string(interface) + struct.pack("<II", ver, new_id))

        # From version 2 on: get_input_idle_notification, which counts input only. The older
        # get_idle_notification also takes a playing video (an idle inhibitor) for activity.
        request = 2 if version >= 2 else 1
        self.sock.sendall(
            bind(seat_name, "wl_seat", 1, self.SEAT)
            + bind(notifier_name, "ext_idle_notifier_v1", version, self.NOTIFIER)
            + _wl_message(self.NOTIFIER, request, struct.pack("<III", self.NOTIFICATION, timeout_ms, self.SEAT))
        )
        self.input_only = version >= 2
        self._sync(7, lambda *_: None)

    def next_change(self) -> bool:
        """Waits for the next change: True = no input for the timeout (idled), False = input again."""
        while True:
            obj, opcode, args = self._read()
            self._check_error(obj, opcode, args)
            if obj == self.NOTIFICATION and opcode in (0, 1):
                return opcode == 0

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class WaylandIdle(IdleSource):
    """While there is input the last input is "now" (within the timeout); once the compositor
    reports no input for timeout_ms, it is that moment less the timeout."""

    name = "wayland"

    def __init__(self, log: Callable[[str], None], timeout_ms: int = 5000, path: str | None = None) -> None:
        path = path or wayland_socket_path()
        if not path or not os.path.exists(path):
            raise WaylandUnsupported("no Wayland compositor found (WAYLAND_DISPLAY)")
        self._path = path
        self._timeout = timeout_ms / 1000
        self._timeout_ms = timeout_ms
        self._log = log
        self._lock = threading.Lock()
        self._idle_since: float | None = None
        self._connected = False
        self._closed = False
        try:
            self._link: _WaylandLink | None = _WaylandLink(path, timeout_ms)
        except (OSError, struct.error) as err:
            raise WaylandUnsupported(f"no connection to the Wayland compositor: {err}") from None
        self.input_only = self._link.input_only
        self._connected = True
        self._thread = threading.Thread(target=self._run, name="wayland-idle", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._closed:
            link = self._link
            try:
                if link is None:
                    link = _WaylandLink(self._path, self._timeout_ms)
                    with self._lock:
                        self._link = link
                        self._idle_since = None
                        self._connected = True
                    self._log("Last input: connected to the Wayland compositor again.")
                idled = link.next_change()
                with self._lock:
                    self._idle_since = time.time() - self._timeout if idled else None
            except (OSError, struct.error, WaylandUnsupported) as err:
                # The compositor went away (logout, restart): unknown until it is back
                with self._lock:
                    was = self._connected
                    self._connected = False
                    self._link = None
                if link is not None:
                    link.close()
                if self._closed:
                    return
                if was:
                    self._log(f"Warning: last input unknown, connection to the Wayland compositor lost: {err}")
                time.sleep(15)

    def last_input(self) -> float | None:
        with self._lock:
            if not self._connected:
                return None
            return self._idle_since if self._idle_since is not None else time.time()

    def close(self) -> None:
        self._closed = True
        with self._lock:
            link, self._link = self._link, None
        if link is not None:
            link.close()


# --- GNOME: Mutter's idle monitor -----------------------------------------------------------------


class GnomeIdle(IdleSource):
    name = "gnome"
    _CALL = [
        "gdbus", "call", "--session", "--timeout", "5",
        "--dest", "org.gnome.Mutter.IdleMonitor",
        "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
        "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime",
    ]  # fmt: skip

    def __init__(self) -> None:
        if self._idle_ms() is None:
            raise WaylandUnsupported("GNOME's idle monitor does not answer")

    def _idle_ms(self) -> int | None:
        try:
            done = subprocess.run(self._CALL, capture_output=True, text=True, timeout=8, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"(\d+)", done.stdout) if done.returncode == 0 else None
        return int(m.group(1)) if m else None

    def last_input(self) -> float | None:
        idle = self._idle_ms()
        return None if idle is None else time.time() - idle / 1000


# --- X11: the screen saver extension --------------------------------------------------------------


class _XScreenSaverInfo(ctypes.Structure):
    _fields_ = [
        ("window", ctypes.c_ulong),
        ("state", ctypes.c_int),
        ("kind", ctypes.c_int),
        ("til_or_since", ctypes.c_ulong),
        ("idle", ctypes.c_ulong),
        ("event_mask", ctypes.c_ulong),
    ]


class X11Idle(IdleSource):
    name = "x11"

    def __init__(self) -> None:
        x11 = ctypes.util.find_library("X11")
        xss = ctypes.util.find_library("Xss")
        if not os.environ.get("DISPLAY") or not x11 or not xss:
            raise WaylandUnsupported("no X display, or libX11/libXss not installed")
        self._x11 = ctypes.CDLL(x11)
        self._xss = ctypes.CDLL(xss)
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XDefaultRootWindow.restype = ctypes.c_ulong
        self._x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self._xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_XScreenSaverInfo)
        self._xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XScreenSaverInfo)]
        self._display = self._x11.XOpenDisplay(None)
        if not self._display:
            raise WaylandUnsupported("the X display cannot be opened")
        self._info = self._xss.XScreenSaverAllocInfo()
        if self.last_input() is None:
            raise WaylandUnsupported("the X server has no screen saver extension")

    def last_input(self) -> float | None:
        root = self._x11.XDefaultRootWindow(self._display)
        if not self._xss.XScreenSaverQueryInfo(self._display, root, self._info):
            return None
        return time.time() - self._info.contents.idle / 1000


# --- choice ---------------------------------------------------------------------------------------


def make_source(preference: str, log: Callable[[str], None]) -> IdleSource:
    """The source of the last input for this session (see the top of this file)."""
    makers: dict[str, Callable[[], IdleSource]] = {
        "wayland": lambda: WaylandIdle(log),
        "gnome": GnomeIdle,
        "x11": X11Idle,
    }
    if preference == "none":
        log("Last input: switched off (idle_backend = none); Home Assistant will not shut the PC down by itself.")
        return IdleSource()
    if preference in makers:
        order = [preference]
    else:
        # X11's idle time is only right in an X session (under Wayland it sees X programs only)
        order = ["wayland", "gnome"] + (["x11"] if os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland" else [])
    why: list[str] = []
    for name in order:
        try:
            source = makers[name]()
        except WaylandUnsupported as err:
            why.append(f"{name}: {err}")
            continue
        except Exception as err:  # noqa: BLE001 - a source that breaks must not stop the agent
            why.append(f"{name}: {err}")
            continue
        note = ""
        if isinstance(source, WaylandIdle) and not source.input_only:
            note = " (the compositor only has version 1 of it: a playing video counts as input too)"
        log(f"Last input: from {name}{note}.")
        return source
    log("Warning: the last input is unknown (" + "; ".join(why) + "). Home Assistant will not shut the PC down by itself.")
    return IdleSource()
