"""A connected stream keeps the PC on (stream.py): auto off of a woken PC, the idle push of a PC
started by hand, pc_shutdown_when_idle and the PC switch (also the idle push's button) wait for it
and for GRACE after it ended, and the logic decides again as soon as GRACE is over. The agent's
sensor or a stream entity of the user's own count; the sensor is optional (no hint under Repairs
while it is missing) and is followed when it appears later or is renamed, without a reload. The
stream events fire only on real changes. Without a stream nothing changes."""

from __future__ import annotations

import pytest

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.steam_engine.agent_entities import resolve_agent_entities
from custom_components.steam_engine.const import (
    ACTION_PC_SHUTDOWN,
    CONF_AFTER_DOWNLOAD_MINUTES,
    CONF_AFTER_GAME_MINUTES,
    CONF_MIN_AFTER_WAKE_MINUTES,
    CONF_QUIET_MINUTES,
    CONF_STREAM_ENTITY,
    DOMAIN,
    ENTITY_AUTO_OFF_ENABLED,
    ENTITY_PC,
    ENTITY_PLUGIN_BUSY,
    ENTITY_WOKEN_BY_AUTOMATION,
    SAFE_SENSOR_ENTITY_ID,
    SECTION_AUTO_OFF,
    SECTION_IDLE_PROMPT,
    SECTION_STREAMING,
)
from custom_components.steam_engine.pc import AGENT_ENTITIES, UNNAMED
from custom_components.steam_engine.push import TAG_PC_IDLE, TAG_PC_LOCK
from custom_components.steam_engine.steam_events import EVENT_STREAM_CONNECTED, EVENT_STREAM_DISCONNECTED
from custom_components.steam_engine.stream import GRACE

from .test_jobs_power import (  # noqa: F401 (setup_entry is a fixture)
    NOTIFY,
    PHONE,
    SHUTDOWN,
    Setup,
    _idle_push,
    _pc_on,
    _settle,
    setup_entry,
)

# The agent's sensor (default entity ID) and a stream entity of the user's own
STREAMING = "binary_sensor.steam_pc_streaming"
OWN_STREAM = "input_boolean.remote_play"
# Auto off right when the PC is safe
AUTO_OFF_NOW = {SECTION_AUTO_OFF: {CONF_QUIET_MINUTES: 0, CONF_MIN_AFTER_WAKE_MINUTES: 0}}
GRACE_S = GRACE.total_seconds()


async def _woken(hass: HomeAssistant) -> None:
    """Auto off on and the PC woken by an automation."""
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ENTITY_AUTO_OFF_ENABLED}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ENTITY_WOKEN_BY_AUTOMATION}, blocking=True)
    await _settle(hass)


def _busy(hass: HomeAssistant) -> tuple[str, list[str], bool]:
    state = hass.states.get(ENTITY_PLUGIN_BUSY)
    return state.state, state.attributes["busy_by"], state.attributes["stream"]


async def test_without_a_stream_nothing_changes(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No streaming sensor and no stream entity: a woken idle PC shuts down as before."""
    _pc_on(hass)
    await setup_entry(AUTO_OFF_NOW)
    presses = async_mock_service(hass, "button", "press")
    await _woken(hass)
    assert len(presses) == 1
    assert presses[0].data[ATTR_ENTITY_ID] in (SHUTDOWN, [SHUTDOWN])
    assert _busy(hass) == ("off", [], False)


async def test_the_sensor_is_optional(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Every agent entity there but the streaming sensor: no hint under Repairs."""
    assert "streaming" not in AGENT_ENTITIES
    registry = er.async_get(hass)
    for field in AGENT_ENTITIES:
        unique_id, default_entity_id = UNNAMED.agent_entity(field)
        registry.async_get_or_create(default_entity_id.split(".", 1)[0], "mqtt", unique_id)
    assert resolve_agent_entities(hass)[1]
    await setup_entry()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "agent_missing") is None


async def test_stream_keeps_a_woken_pc_on_until_grace_ends(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1, "host": "sunshine"})
    await setup_entry(AUTO_OFF_NOW)
    presses = async_mock_service(hass, "button", "press")
    await _woken(hass)
    await _settle(hass, 120)
    assert presses == []
    assert hass.states.get(SAFE_SENSOR_ENTITY_ID).state == "off"
    assert _busy(hass) == ("on", ["Stream connected"], True)

    hass.states.async_set(STREAMING, "off", {"clients": 0, "host": "sunshine"})
    await _settle(hass, 60)
    assert presses == []
    assert _busy(hass) == ("on", ["Stream just ended"], True)

    # GRACE over: only the stream's timer turns the busy sensor off, and the PC shuts down at once
    await _settle(hass, GRACE_S)
    assert _busy(hass) == ("off", [], False)
    assert len(presses) == 1


async def test_own_stream_entity_keeps_the_pc_on(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Steam Link, Parsec and others: a stream entity of the user's own counts like the sensor."""
    _pc_on(hass)
    hass.states.async_set(OWN_STREAM, "on")
    await setup_entry({**AUTO_OFF_NOW, SECTION_STREAMING: {CONF_STREAM_ENTITY: OWN_STREAM}})
    presses = async_mock_service(hass, "button", "press")
    await _woken(hass)
    await _settle(hass, 120)
    assert presses == []
    assert _busy(hass) == ("on", ["Stream connected"], True)

    hass.states.async_set(OWN_STREAM, "off")
    await _settle(hass, 60)
    assert presses == []
    await _settle(hass, GRACE_S)
    assert len(presses) == 1


async def test_stream_holds_back_the_idle_push(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A PC started by hand and streamed to is not idle: the idle push comes after the stream."""
    pushes = async_mock_service(hass, "notify", PHONE)
    _pc_on(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await setup_entry({**NOTIFY, SECTION_IDLE_PROMPT: {CONF_AFTER_DOWNLOAD_MINUTES: 0, CONF_AFTER_GAME_MINUTES: 0}})
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ENTITY_AUTO_OFF_ENABLED}, blocking=True)
    await _settle(hass, 60)

    def idle_pushes() -> list:
        return [c for c in pushes if c.data.get("data", {}).get("tag") == TAG_PC_IDLE and c.data["data"].get("actions")]

    assert idle_pushes() == []
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _settle(hass, 60)
    assert idle_pushes() == []
    await _settle(hass, GRACE_S)
    assert len(idle_pushes()) == 1


async def test_shutdown_when_idle_waits_for_the_stream(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await setup_entry()
    presses = async_mock_service(hass, "button", "press")
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: ENTITY_WOKEN_BY_AUTOMATION}, blocking=True)
    # Without waiting for the answer, like the backup blueprint
    await hass.services.async_call(DOMAIN, "pc_shutdown_when_idle", {}, blocking=True)
    await _settle(hass, 3)
    assert presses == []

    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _settle(hass, 3)
    assert presses == []
    await _settle(hass, GRACE_S)
    assert len(presses) == 1


async def test_pc_switch_refuses_while_streaming(hass: HomeAssistant, setup_entry: Setup) -> None:
    pushes = async_mock_service(hass, "notify", PHONE)
    _pc_on(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await setup_entry(NOTIFY)
    presses = async_mock_service(hass, "button", "press")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: ENTITY_PC}, blocking=True)
    await _settle(hass)
    assert presses == []
    assert pushes[-1].data["data"]["tag"] == TAG_PC_LOCK
    assert "Stream connected" in pushes[-1].data["message"]


async def test_idle_push_button_refused_while_streaming(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The idle push was sent, then a stream connects: its shut down button no longer shuts down."""
    pushes, presses = await _idle_push(hass, setup_entry)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await _settle(hass)
    hass.bus.async_fire("mobile_app_notification_action", {"action": ACTION_PC_SHUTDOWN})
    await _settle(hass)
    assert presses == []
    assert pushes[-1].data["data"]["tag"] == TAG_PC_LOCK
    assert "Stream connected" in pushes[-1].data["message"]


async def test_stream_events(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Fired when a stream connects or the last one ends: not for the state at the start, not for a
    second client, not from or to unavailable, not while the other source still streams."""
    connected = async_capture_events(hass, EVENT_STREAM_CONNECTED)
    disconnected = async_capture_events(hass, EVENT_STREAM_DISCONNECTED)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await setup_entry({SECTION_STREAMING: {CONF_STREAM_ENTITY: OWN_STREAM}})
    await _settle(hass)
    assert (connected, disconnected) == ([], [])

    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _settle(hass)
    assert [e.data for e in disconnected] == [{"clients": 0, "pc": ""}]
    hass.states.async_set(STREAMING, "on", {"clients": 2})
    await _settle(hass)
    assert [e.data for e in connected] == [{"clients": 2, "pc": ""}]
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await _settle(hass)
    assert (len(connected), len(disconnected)) == (1, 1)

    # MQTT gone and back (or the sensor expired): no news
    hass.states.async_set(STREAMING, "unavailable")
    await _settle(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await _settle(hass)
    assert (len(connected), len(disconnected)) == (1, 1)

    # Both sources: the stream ends only when the last one is off
    hass.states.async_set(OWN_STREAM, "off")
    await _settle(hass)
    hass.states.async_set(OWN_STREAM, "on")
    await _settle(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _settle(hass)
    assert (len(connected), len(disconnected)) == (1, 1)
    hass.states.async_set(OWN_STREAM, "off")
    await _settle(hass)
    assert [e.data for e in disconnected][-1] == {"clients": 0, "pc": ""}
    assert (len(connected), len(disconnected)) == (1, 2)


async def test_stream_that_ends_unseen_is_announced_after_grace(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The PC went away during a stream (the sensor expired): the end is fired once GRACE is over;
    back within GRACE (MQTT reconnect, agent restart) fires nothing."""
    connected = async_capture_events(hass, EVENT_STREAM_CONNECTED)
    disconnected = async_capture_events(hass, EVENT_STREAM_DISCONNECTED)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await setup_entry()
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await _settle(hass)
    assert len(connected) == 1

    hass.states.async_set(STREAMING, "unavailable")
    await _settle(hass, 60)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await _settle(hass, GRACE_S)
    assert (len(connected), len(disconnected)) == (1, 0)

    hass.states.async_set(STREAMING, "unavailable")
    await _settle(hass, GRACE_S + 1)
    assert [e.data for e in disconnected] == [{"clients": 0, "pc": ""}]
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _settle(hass, GRACE_S + 1)
    assert (len(connected), len(disconnected)) == (1, 1)


async def test_sensor_that_comes_later_under_another_entity_id(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Created after the setup (the agent found Sunshine later) and renamed: followed without a reload."""
    _pc_on(hass)
    entry = await setup_entry()
    stream = entry.runtime_data.stream
    registry = er.async_get(hass)
    created = registry.async_get_or_create("binary_sensor", "mqtt", "steam_pc_streaming")
    assert created.entity_id != STREAMING
    await _settle(hass)
    hass.states.async_set(created.entity_id, "on", {"clients": 1})
    await _settle(hass)
    assert stream.active
    assert hass.states.get(ENTITY_PLUGIN_BUSY).state == "on"

    registry.async_update_entity(created.entity_id, new_entity_id="binary_sensor.tv_stream")
    await _settle(hass)
    hass.states.async_set("binary_sensor.tv_stream", "on", {"clients": 1})
    await _settle(hass)
    assert entry.runtime_data.stream is stream
    assert stream.sensor == "binary_sensor.tv_stream"
    assert stream.connected
