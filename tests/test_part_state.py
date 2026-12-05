"""What the logic parts keep over a restart (part_state.py): written some seconds after a change and
at once on unload, read again before the parts start, without the entities that show them."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.steam_engine.const import (
    DOMAIN,
    LAST_ANSWER_SENSOR_ENTITY_ID,
    STORAGE_VERSION,
    UPDATES_SENSOR_ENTITY_ID,
    merged_options,
)
from custom_components.steam_engine.part_state import SAVE_DELAY, PartState
from custom_components.steam_engine.pc import UNNAMED

KEY = UNNAMED.state_store_key
LIBRARY = "sensor.steam_pc_library"
GAMES = [{"appid": "10", "name": "Beta", "buildid": "5"}]


def _stored(hass_storage: dict[str, Any], **parts: dict[str, Any]) -> None:
    hass_storage[KEY] = {"version": STORAGE_VERSION, "minor_version": 1, "key": KEY, "data": parts}


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    hass.states.async_set(LIBRARY, "1", {"games": GAMES})
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=merged_options({}))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_written_after_a_change_only(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    """A change is written after SAVE_DELAY; a call without a change writes nothing."""
    state = PartState(hass)
    await state.async_load()
    value = {"a": 1}
    state.keep("part", lambda: dict(value))
    state.changed()
    assert KEY not in hass_storage
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SAVE_DELAY + 1))
    await hass.async_block_till_done()
    assert hass_storage[KEY]["data"] == {"part": {"a": 1}}

    del hass_storage[KEY]
    state.changed()  # nothing changed
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2 * SAVE_DELAY + 2))
    await hass.async_block_till_done()
    assert KEY not in hass_storage

    value["a"] = 2
    await state.async_save()  # unload: at once
    assert hass_storage[KEY]["data"] == {"part": {"a": 2}}


async def test_taken_before_the_parts_start(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    """A key not kept by any part now stays; take gives what was kept, a copy."""
    _stored(hass_storage, part={"a": 1}, gone={"b": 2})
    state = PartState(hass)
    await state.async_load()
    assert state.take("part") == {"a": 1}
    assert state.take("missing") == {}
    state.take("part")["a"] = 9
    assert state.take("part") == {"a": 1}
    state.keep("part", lambda: {"a": 3})
    await state.async_save()
    assert hass_storage[KEY]["data"] == {"part": {"a": 3}, "gone": {"b": 2}}


async def test_update_result_kept_over_a_restart(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    """The outdated games and the last answer come back from the store, also while the updates
    sensor is disabled, and are written again on unload."""
    answer = dt_util.utcnow().replace(microsecond=0) - timedelta(hours=1)
    outdated = [{"appid": "10", "name": "Beta", "size_mb": 100}]
    _stored(hass_storage, updates={"outdated": outdated, "installed_builds": {"10": 5}, "last_answer": answer.isoformat()})
    entry = await _setup(hass)
    assert entry.runtime_data.updates.outdated == outdated
    assert entry.runtime_data.updates.installed_builds == {"10": 5}
    assert hass.states.get(UPDATES_SENSOR_ENTITY_ID).state == "1"
    assert dt_util.parse_datetime(hass.states.get(LAST_ANSWER_SENSOR_ENTITY_ID).state) == answer

    er.async_get(hass).async_update_entity(UPDATES_SENSOR_ENTITY_ID, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(UPDATES_SENSOR_ENTITY_ID) is None
    assert entry.runtime_data.updates.outdated == outdated
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[KEY]["data"]["updates"]["outdated"] == outdated


async def test_removed_with_the_entry(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    entry = await _setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert KEY in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert KEY not in hass_storage
