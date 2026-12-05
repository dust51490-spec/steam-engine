"""A game start that wakes the PC waits for a stream (streaming switched on, option launch_waits):
the command goes out once a stream is connected and SETTLE old; a stream connected for longer lets it
start at once; without one within wait_minutes nothing starts (stream_not_connected and a push).
Without any stream detection, with the switch or the option off, or with the PC already on, the
start is the one of test_launch_note.py.

The agent's streaming sensor is a plain state (its default entity ID); the waits are made short.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.steam_engine.const import (
    CONF_LAUNCH_UNLOCKED,
    CONF_LAUNCH_WAITS,
    CONF_NOTIFY_SERVICE,
    CONF_STREAM_ENTITY,
    CONF_STREAMING_ENABLED,
    CONF_WAIT_MINUTES,
    CONF_WAKE_ENTITY,
    DEFAULT_OPTIONS,
    ENTITY_DOWNLOAD_PROGRESS,
    SECTION_NOTIFY,
    SECTION_PC,
    SECTION_STREAMING,
)
from custom_components.steam_engine.push import TAG_LAUNCH

from .test_launch_note import (  # noqa: F401 (short_waits and setup_entry are fixtures)
    GAME_RUNNING,
    WAKE,
    Recorder,
    Setup,
    _pc_off,
    _pc_on,
    setup_entry,
    short_waits,
)

STREAMING = "binary_sensor.steam_pc_streaming"
OWN_STREAM = "input_boolean.remote_play"
PHONE = "mobile_app_phone"


def _options(enabled: bool = True, waits: bool = True, unlocked: bool = False, entity: str = "") -> dict[str, Any]:
    return {
        SECTION_PC: {CONF_WAKE_ENTITY: WAKE, CONF_LAUNCH_UNLOCKED: unlocked},
        SECTION_NOTIFY: {CONF_NOTIFY_SERVICE: PHONE},
        SECTION_STREAMING: {CONF_STREAMING_ENABLED: enabled, CONF_LAUNCH_WAITS: waits, CONF_STREAM_ENTITY: entity},
    }


def _waiting(hass: HomeAssistant) -> str | None:
    return hass.states.get(ENTITY_DOWNLOAD_PROGRESS).attributes["launch_wait"]


async def _turns(count: int = 20) -> None:
    for _ in range(count):
        await asyncio.sleep(0.01)


def test_options_off_by_default() -> None:
    assert DEFAULT_OPTIONS[SECTION_STREAMING][CONF_LAUNCH_WAITS] is False
    assert DEFAULT_OPTIONS[SECTION_STREAMING][CONF_WAIT_MINUTES] == 5


async def test_waits_for_the_stream_then_launches(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The note goes out before the wake as before; the command only once the stream is SETTLE old."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options(unlocked=True))
    launcher = entry.runtime_data.launch
    assert launcher.stream_wait == timedelta(minutes=5)
    rec.events.clear()

    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(seconds=0.3)):
        launch = asyncio.create_task(launcher.async_launch("1234"))
        await _turns()
        assert rec.order() == ["note", "wake"]
        assert _waiting(hass) == "1234"

        hass.states.async_set(STREAMING, "on", {"clients": 1})
        await _turns(10)
        assert rec.order() == ["note", "wake"]  # connected, not settled yet

        assert await launch == {"sent": True}
    assert rec.order() == ["note", "wake", "launch:1234", "clear"]
    assert _waiting(hass) is None


async def test_launches_at_once_when_the_stream_is_settled(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A stream connected for longer than SETTLE (here: since the start) needs no wait."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = Recorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(hours=1)):
        assert await entry.runtime_data.launch.async_launch("1234") == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


async def test_no_stream_in_time(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Nothing starts, the push says why, and the note is cleared."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options(unlocked=True))
    pushes = async_mock_service(hass, "notify", PHONE)
    launcher = entry.runtime_data.launch
    launcher.stream_wait = timedelta(seconds=0.2)
    rec.events.clear()

    assert await launcher.async_launch("1234") == {"sent": False, "reason": "stream_not_connected"}
    assert rec.order() == ["note", "wake", "clear"]
    await hass.async_block_till_done()
    assert len(pushes) == 1
    assert pushes[0].data["title"] == "Steam: game not started"
    assert pushes[0].data["message"].startswith("No stream connected:")
    assert pushes[0].data["data"]["tag"] == TAG_LAUNCH
    assert _waiting(hass) is None


async def test_own_stream_entity_counts(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Without the agent's sensor the stream entity of the user's own is the detection."""
    _pc_off(hass)
    hass.states.async_set(OWN_STREAM, "off")
    rec = Recorder(hass)
    entry = await setup_entry(_options(entity=OWN_STREAM))
    rec.events.clear()
    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(0)):
        launch = asyncio.create_task(entry.runtime_data.launch.async_launch("1234"))
        await _turns()
        assert rec.order() == ["wake"]
        hass.states.async_set(OWN_STREAM, "on")
        assert await launch == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


async def test_game_started_meanwhile(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A game started during the wait (on the TV, by hand): the start is not sent on top of it."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(0)):
        launch = asyncio.create_task(entry.runtime_data.launch.async_launch("1234"))
        await _turns()
        hass.states.async_set(GAME_RUNNING, "on", {"appid": 99})
        hass.states.async_set(STREAMING, "on", {"clients": 1})
        assert await launch == {"sent": False, "reason": "game_running"}
    assert rec.order() == ["wake"]


async def test_without_detection_launches_as_today(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No streaming sensor and no stream entity: nothing to wait for."""
    _pc_off(hass)
    rec = Recorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234") == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


@pytest.mark.parametrize(("enabled", "waits"), [(False, True), (True, False)])
async def test_switch_or_option_off_is_unchanged(
    hass: HomeAssistant, setup_entry: Setup, enabled: bool, waits: bool
) -> None:
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options(enabled=enabled, waits=waits))
    assert entry.runtime_data.launch.stream_wait is None
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234") == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


async def test_target_pc_never_waits(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Play on: PC chosen (target pc): the woken PC starts the game without waiting for a stream."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options())
    assert entry.runtime_data.launch.stream_wait is not None
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234", "pc") == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


async def test_pc_on_is_unchanged(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A PC that is on starts the game at once, stream or not."""
    _pc_on(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234") == {"sent": True}
    assert rec.order() == ["launch:1234"]


async def test_reload_during_the_wait_ends_it_quietly(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The old PcStream no longer sees the stream after a reload: no wrong push, nothing started."""
    _pc_off(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = Recorder(hass)
    entry = await setup_entry(_options(unlocked=True))
    pushes = async_mock_service(hass, "notify", PHONE)
    rec.events.clear()

    launch = asyncio.create_task(entry.runtime_data.launch.async_launch("1234"))
    await _turns()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await launch == {"sent": False, "reason": "cancelled"}
    await hass.async_block_till_done()
    # The note goes in the old launch's finally and again at the new entry's start; nothing is started
    order = rec.order()
    assert order[:2] == ["note", "wake"]
    assert set(order[2:]) == {"clear"}
    assert not pushes
