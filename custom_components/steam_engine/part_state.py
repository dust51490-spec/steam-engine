"""What the logic parts keep over a restart of Home Assistant or a reload of the entry: one store
per PC (.storage, PcNames.state_store_key), loaded before any part is made, so each part takes its
values in its constructor, before it starts. The parts keep it themselves, not the entities that
show them: a disabled entity must not make a part forget. steam_jobs.py keeps its lists in a store
of its own, steam_images.py its image cache; an entity that only keeps its own value (a select, a
switch, the current game) restores it itself.

Each part names what it keeps with keep(key, kept) and calls changed() (as a listener of its own
or by itself); the store is written some seconds after a change, at once on unload, and by Home
Assistant's final write at its stop."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION
from .pc import UNNAMED, PcNames

# Changes within this many seconds go out in one write
SAVE_DELAY = 10


class PartState:
    def __init__(self, hass: HomeAssistant, names: PcNames = UNNAMED) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, names.state_store_key)
        self._loaded: dict[str, Any] = {}
        self._kept: dict[str, Callable[[], dict[str, Any]]] = {}
        self._last: dict[str, Any] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self._loaded = data if isinstance(data, dict) else {}
        self._last = dict(self._loaded)

    def take(self, key: str) -> dict[str, Any]:
        """What was kept for this part (empty when nothing was)."""
        value = self._loaded.get(key)
        return dict(value) if isinstance(value, dict) else {}

    def keep(self, key: str, kept: Callable[[], dict[str, Any]]) -> None:
        """kept() gives what the part keeps now (JSON values). The part calls changed() when that
        may have changed, or adds it as a listener of its own (Part.async_add_listener)."""
        self._kept[key] = kept

    @callback
    def changed(self) -> None:
        """Write once something kept differs from the last write (not on every listener call)."""
        data = self._collect()
        if data != self._last:
            self._last = data
            self._store.async_delay_save(lambda: self._last, SAVE_DELAY)

    async def async_save(self) -> None:
        """On unload: a reload loads the store again at once."""
        self._last = self._collect()
        await self._store.async_save(self._last)

    def _collect(self) -> dict[str, Any]:
        return {**self._last, **{key: kept() for key, kept in self._kept.items()}}


async def async_remove_part_state(hass: HomeAssistant, names: PcNames) -> None:
    """The entry is removed: a new one starts without old values."""
    await Store(hass, STORAGE_VERSION, names.state_store_key).async_remove()


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def parse_time(value: Any) -> datetime | None:
    return dt_util.parse_datetime(str(value)) if value else None
