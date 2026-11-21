"""Telemetry of the agent: the network rate at the adapter with the default route."""

from __future__ import annotations

import os
import time

from .util import read_text


def default_interface(route_file: str = "/proc/net/route") -> str | None:
    """The network interface of the default route with the lowest metric (IPv4), or None."""
    best: tuple[int, str] | None = None
    for line in (read_text(route_file) or "").splitlines()[1:]:
        fields = line.split()
        # Iface Destination Gateway Flags RefCnt Use Metric Mask ...
        if len(fields) < 8 or fields[1] != "00000000" or fields[7] != "00000000":
            continue
        try:
            flags = int(fields[3], 16)
            metric = int(fields[6])
        except ValueError:
            continue
        if not flags & 1:  # RTF_UP
            continue
        if best is None or metric < best[0]:
            best = (metric, fields[0])
    return best[1] if best else None


def interface_bytes(name: str, sys_net: str = "/sys/class/net") -> int | None:
    """Bytes received and sent by an interface since it came up, or None."""
    total = 0
    for part in ("rx_bytes", "tx_bytes"):
        text = (read_text(os.path.join(sys_net, name, "statistics", part)) or "").strip()
        if not text.isdigit():
            return None
        total += int(text)
    return total


class NetworkRate:
    """Bytes per second at the adapter with the default route (Wi-Fi or Ethernet, whatever the PC
    uses): None in the first round and while it cannot be measured."""

    def __init__(self, route_file: str = "/proc/net/route", sys_net: str = "/sys/class/net") -> None:
        self._route_file = route_file
        self._sys_net = sys_net
        self._last: tuple[str, int, float] | None = None
        self.adapter: str | None = None
        self.problem = ""

    def measure(self) -> int | None:
        name = default_interface(self._route_file)
        count = interface_bytes(name, self._sys_net) if name else None
        if name is None or count is None:
            self.problem = "no default route" if name is None else f"no statistics for the adapter '{name}'"
            self._last = None
            self.adapter = None
            return None
        self.problem = ""
        now = time.monotonic()
        rate: int | None = None
        if self._last and self._last[0] == name:
            elapsed = now - self._last[2]
            if elapsed > 0.5:
                rate = max(0, round((count - self._last[1]) / elapsed))
        self._last = (name, count, now)
        self.adapter = name
        return rate
