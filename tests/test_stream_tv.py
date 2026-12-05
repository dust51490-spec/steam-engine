"""Streams to TVs (streaming switched on, TVs on the settings page): the stream entities exist only
then and go from the registry otherwise; stream_start switches the TV on next to the wake (with the
note for the lock script and the wake flag) and waits for the stream, a push when none comes or the
TV does not switch on; a stream connected already needs no wake; launch with a TV as target starts
the game once the stream is there, without a target as before; the target selects fall back to the
first option; stream_stop runs the stop action, else turns the TV off, and ends a start that still
waits; one start at a time; a running game does not stop the stream, only its own start.

The agent's entities and the TVs are plain states (their default entity IDs); the waits are made
short.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from typing import Any
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
)

from custom_components.steam_engine.const import (
    CONF_APP_SOURCE,
    CONF_LAUNCH_UNLOCKED,
    CONF_NOTIFY_SERVICE,
    CONF_START_ACTION,
    CONF_STOP_ACTION,
    CONF_STOP_MODE,
    CONF_STREAMING_ENABLED,
    CONF_TVS,
    CONF_WAKE_ENTITY,
    DOMAIN,
    ENTITY_PLAY_ON,
    ENTITY_STREAM_ON,
    ENTITY_STREAM_START,
    ENTITY_STREAM_STOP,
    ENTITY_WOKEN_BY_AUTOMATION,
    SECTION_NOTIFY,
    SECTION_PC,
    SECTION_STREAMING,
    STOP_CLOSE_GAME,
    STOP_SHUTDOWN,
    STOP_TV,
)
from custom_components.steam_engine.pc import UNNAMED

from .test_launch_note import (  # noqa: F401 (short_waits and setup_entry are fixtures)
    GAME_RUNNING,
    SHUTDOWN,
    WAKE,
    Recorder,
    Setup,
    _pc_off,
    _pc_on,
    setup_entry,
    short_waits,
)

STREAMING = "binary_sensor.steam_pc_streaming"
PHONE = "mobile_app_phone"
TV = "media_player.living_room"
TV2 = "media_player.bedroom"
START_SCRIPT = "script.tv_stream_start"
STOP_SCRIPT = "script.tv_stream_stop"
STREAM_ENTITIES = (ENTITY_STREAM_START, ENTITY_STREAM_STOP, ENTITY_STREAM_ON, ENTITY_PLAY_ON)


def _options(
    tvs: tuple[str, ...] = (TV,), enabled: bool = True, start: str = "", stop: str = "", source: str = ""
) -> dict[str, Any]:
    return {
        SECTION_PC: {CONF_WAKE_ENTITY: WAKE, CONF_LAUNCH_UNLOCKED: False},
        SECTION_NOTIFY: {CONF_NOTIFY_SERVICE: PHONE},
        SECTION_STREAMING: {
            CONF_STREAMING_ENABLED: enabled,
            CONF_TVS: list(tvs),
            CONF_APP_SOURCE: source,
            CONF_START_ACTION: start,
            CONF_STOP_ACTION: stop,
        },
    }


class TvRecorder(Recorder):
    """Also the TV actions and scripts. A TV switched on reports on (with the source list) unless
    tv_comes is False."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self.tv_comes = True
        self.scripts: list[dict[str, Any]] = []
        for service in ("turn_on", "turn_off", "select_source"):
            hass.services.async_register("media_player", service, self._tv)
        hass.services.async_register("script", "turn_on", self._script)

    async def _tv(self, call: ServiceCall) -> None:
        tv = call.data["entity_id"]
        self.events.append((call.service, tv))
        if call.service == "turn_on" and self.tv_comes:
            old = self.hass.states.get(tv)
            self.hass.states.async_set(tv, "on", old.attributes if old is not None else {})

    async def _script(self, call: ServiceCall) -> None:
        self.events.append(("script", call.data["entity_id"]))
        self.scripts.append(dict(call.data))

    def order(self) -> list[str]:
        result = []
        for kind, data in self.events:
            if kind == "mqtt":
                if data["topic"] == UNNAMED.launch_pending_topic:
                    result.append("note" if data["payload"] else "clear")
                elif str(data["payload"]).startswith("launch:"):
                    result.append(str(data["payload"]))
            elif kind == "wake":
                result.append("wake")
            else:
                result.append(f"{kind}:{data}")
        return result

    def pc_side(self) -> list[str]:
        """The order without the TV and the scripts (they run next to the wake)."""
        return [e for e in self.order() if e in ("note", "clear", "wake") or e.startswith("launch:")]


def _tvs(hass: HomeAssistant) -> None:
    hass.states.async_set(TV, "off", {"friendly_name": "Living room", "source_list": ["HDMI 1", "Moonlight"]})
    hass.states.async_set(TV2, "off", {"friendly_name": "Bedroom"})


async def _turns(count: int = 20) -> None:
    for _ in range(count):
        await asyncio.sleep(0.01)


# --- the entities ------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [_options(tvs=()), _options(enabled=False)])
async def test_no_entities_without_tvs_or_switch(hass: HomeAssistant, setup_entry: Setup, options: dict) -> None:
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    await setup_entry(options)
    for entity_id in STREAM_ENTITIES:
        assert hass.states.get(entity_id) is None


async def test_switched_off_removes_the_entities(hass: HomeAssistant, setup_entry: Setup) -> None:
    """With TVs the four entities are there; switched off, the reload removes them from the registry."""
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    entry = await setup_entry(_options())
    registry = er.async_get(hass)
    for entity_id in STREAM_ENTITIES:
        assert hass.states.get(entity_id) is not None
        assert registry.async_get(entity_id) is not None

    hass.config_entries.async_update_entry(entry, options={**entry.options, **_options(enabled=False)})
    await hass.async_block_till_done(wait_background_tasks=True)
    for entity_id in STREAM_ENTITIES:
        assert hass.states.get(entity_id) is None
        assert registry.async_get(entity_id) is None


async def test_selects_show_names_and_fall_back(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The options are the TVs' names (play_on: PC first); a stored TV no longer on the settings
    page falls back to the first option, a stored one that is still there is kept."""
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    mock_restore_cache(
        hass,
        [
            State(ENTITY_STREAM_ON, "Bedroom", {"target": TV2}),
            State(ENTITY_PLAY_ON, "Kitchen", {"target": "media_player.kitchen"}),
        ],
    )
    entry = await setup_entry(_options(tvs=(TV, TV2)))
    stream_on = hass.states.get(ENTITY_STREAM_ON)
    assert stream_on.attributes["options"] == ["Living room", "Bedroom"]
    assert stream_on.state == "Bedroom"
    assert stream_on.attributes["targets"] == [TV, TV2]
    assert stream_on.attributes["target"] == TV2
    assert stream_on.attributes["stream_connected"] is False
    assert entry.runtime_data.tvs.stream_on == TV2
    play_on = hass.states.get(ENTITY_PLAY_ON)
    assert play_on.attributes["options"] == ["PC", "Living room", "Bedroom"]
    assert play_on.state == "PC"
    assert play_on.attributes["target"] == "pc"

    await hass.services.async_call(
        "select", "select_option", {"entity_id": ENTITY_PLAY_ON, "option": "Living room"}, blocking=True
    )
    assert hass.states.get(ENTITY_PLAY_ON).attributes["target"] == TV


async def test_stream_on_falls_back_to_the_first_tv(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    mock_restore_cache(hass, [State(ENTITY_STREAM_ON, "Kitchen", {"target": "media_player.kitchen"})])
    entry = await setup_entry(_options(tvs=(TV, TV2)))
    assert hass.states.get(ENTITY_STREAM_ON).attributes["target"] == TV
    assert entry.runtime_data.tvs.stream_on == TV


# --- stream_start ------------------------------------------------------------------------------


async def test_stream_start_wakes_turns_the_tv_on_and_waits(hass: HomeAssistant, setup_entry: Setup) -> None:
    """Without a script: the TV is switched on next to the wake (with the note, whatever
    launch_unlocked says, and the wake flag), the source is picked, then it waits for the stream."""
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(source="Moonlight"))
    rec.events.clear()

    start = asyncio.create_task(entry.runtime_data.launch.async_stream_start())
    await _turns()
    assert rec.pc_side() == ["note", "wake"]
    assert f"turn_on:{TV}" in rec.order()
    assert f"select_source:{TV}" in rec.order()
    assert json.loads(rec.notes()[0]["payload"])["appid"] == "0"
    assert hass.states.get(ENTITY_WOKEN_BY_AUTOMATION).state == "on"
    assert not start.done()

    hass.states.async_set(STREAMING, "on", {"clients": 1})
    assert await start == {"connected": True}
    assert rec.pc_side() == ["note", "wake", "clear"]
    assert entry.runtime_data.tvs.last_target == TV


async def test_stream_start_runs_the_start_action(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The script gets the TV, the PC and the game, once PC and TV are ready."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(tvs=(TV, TV2), start=START_SCRIPT))
    rec.events.clear()
    launcher = entry.runtime_data.launch
    launcher.stream_timeout = timedelta(seconds=0.2)
    assert await launcher.async_stream_start(TV2) == {"connected": False, "reason": "stream_not_connected"}
    await hass.async_block_till_done()
    assert rec.order() == [f"turn_on:{TV2}", f"script:{START_SCRIPT}"]
    assert rec.scripts[0]["variables"] == {"media_player": TV2, "pc": "", "appid": "", "host_id": ""}


async def test_stream_start_runs_the_start_action_right_after_the_wake(
    hass: HomeAssistant, setup_entry: Setup
) -> None:
    """A woken PC gets no BOOT_PAUSE before the start action: it runs once the agent is there."""
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(start=START_SCRIPT))
    rec.events.clear()
    with patch("custom_components.steam_engine.pc_power.BOOT_PAUSE", 3600):
        start = asyncio.create_task(entry.runtime_data.launch.async_stream_start())
        await _turns()
        assert rec.pc_side() == ["note", "wake"]
        assert f"script:{START_SCRIPT}" in rec.order()
        hass.states.async_set(STREAMING, "on", {"clients": 1})
        assert await asyncio.wait_for(start, 5) == {"connected": True}


async def test_start_action_waits_for_the_host_id_after_the_wake(
    hass: HomeAssistant, setup_entry: Setup
) -> None:
    """A woken PC's agent reports its sensor (with host_id) only a few seconds after it is online:
    the start action waits for it instead of running without a host ID."""
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "unavailable")
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(start=START_SCRIPT))
    rec.events.clear()
    host_id = "6D5A841D-6D8D-870B-FC97-A5DE28A56DD7"
    start = asyncio.create_task(entry.runtime_data.launch.async_stream_start())
    await _turns()
    assert rec.pc_side() == ["note", "wake"]
    assert f"script:{START_SCRIPT}" not in rec.order()

    hass.states.async_set(STREAMING, "off", {"clients": 0, "host": "sunshine", "host_id": host_id})
    await _turns()
    assert rec.scripts[0]["variables"]["host_id"] == host_id
    hass.states.async_set(STREAMING, "on", {"clients": 1, "host": "sunshine", "host_id": host_id})
    assert await asyncio.wait_for(start, 5) == {"connected": True}


async def test_start_action_gets_the_host_id(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The script gets the streaming host's ID the agent reports (attribute host_id of Streaming)."""
    _pc_on(hass)
    _tvs(hass)
    host_id = "6D5A841D-6D8D-870B-FC97-A5DE28A56DD7"
    hass.states.async_set(STREAMING, "off", {"clients": 0, "host": "sunshine", "host_id": host_id})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(tvs=(TV,), start=START_SCRIPT))
    launcher = entry.runtime_data.launch
    launcher.stream_timeout = timedelta(seconds=0.2)
    await launcher.async_stream_start(TV)
    await hass.async_block_till_done()
    assert rec.scripts[0]["variables"]["host_id"] == host_id
    # A value that is no text counts as none
    hass.states.async_set(STREAMING, "off", {"clients": 0, "host": "sunshine", "host_id": None})
    assert entry.runtime_data.tvs.host_id() == ""


async def test_stream_start_without_stream_in_time(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    pushes = async_mock_service(hass, "notify", PHONE)
    rec.events.clear()
    launcher = entry.runtime_data.launch
    launcher.stream_timeout = timedelta(seconds=0.2)

    assert await launcher.async_stream_start() == {"connected": False, "reason": "stream_not_connected"}
    assert rec.pc_side() == ["note", "wake", "clear"]
    await hass.async_block_till_done()
    assert len(pushes) == 1
    assert pushes[0].data["title"] == "Steam: stream not started"
    assert pushes[0].data["message"].startswith("No stream connected:")


async def test_tv_that_does_not_come(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A push names the TV; the PC part goes on and the stream still counts."""
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    rec.tv_comes = False
    entry = await setup_entry(_options())
    pushes = async_mock_service(hass, "notify", PHONE)
    rec.events.clear()

    with patch("custom_components.steam_engine.stream_tv.TV_WAIT", timedelta(seconds=0.1)):
        start = asyncio.create_task(entry.runtime_data.launch.async_stream_start())
        await _turns(30)
        await hass.async_block_till_done()
        assert len(pushes) == 1
        assert pushes[0].data["title"] == "Steam: TV not switched on"
        assert pushes[0].data["data"]["tag"] == "steam_engine_stream"
        assert pushes[0].data["message"].startswith("Living room did not switch on")
        hass.states.async_set(STREAMING, "on", {"clients": 1})
        assert await start == {"connected": True}


@pytest.mark.parametrize("comes", [False, True])
async def test_tv_in_standby_is_not_on(hass: HomeAssistant, setup_entry: Setup, comes: bool) -> None:
    """A TV that reports standby is still asleep: it counts only once it is on (no source before)."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(TV, "standby", {"friendly_name": "Living room", "source_list": ["Moonlight"]})
    rec = TvRecorder(hass)
    rec.tv_comes = False
    entry = await setup_entry(_options(source="Moonlight"))
    tvs = entry.runtime_data.tvs
    with patch("custom_components.steam_engine.stream_tv.TV_WAIT", timedelta(seconds=0.3)):
        turn_on = asyncio.create_task(tvs.async_turn_on(TV))
        await _turns(5)
        assert f"select_source:{TV}" not in rec.order()
        if comes:
            hass.states.async_set(TV, "on", {"friendly_name": "Living room", "source_list": ["Moonlight"]})
        assert await turn_on is comes
    assert (f"select_source:{TV}" in rec.order()) is comes


async def test_stream_connected_already_needs_no_wake(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_stream_start() == {"connected": True}
    assert rec.order() == [f"turn_on:{TV}"]


async def test_stream_start_while_a_game_runs(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The TV is switched on and the stream counts, the game is not started (design 5 E)."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(GAME_RUNNING, "on", {"appid": 99})
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_stream_start(appid="1234") == {
        "connected": True,
        "sent": False,
        "reason": "game_running",
    }
    assert rec.order() == [f"turn_on:{TV}"]
    # launch on a TV is refused as on the PC
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234", TV) == {"sent": False, "reason": "game_running"}
    assert rec.order() == []


async def test_one_stream_start_at_a_time(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    launcher = entry.runtime_data.launch
    first = asyncio.create_task(launcher.async_launch("1234", TV))
    await _turns()
    assert await launcher.async_launch("1234", TV) == {"connected": False, "sent": False, "reason": "stream_starting"}
    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(0)):
        hass.states.async_set(STREAMING, "on", {"clients": 1})
        assert await first == {"connected": True, "sent": True}
    assert rec.order().count("launch:1234") == 1


async def test_stop_ends_a_waiting_start(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No start action after the stop, no push, no game."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(start=START_SCRIPT))
    pushes = async_mock_service(hass, "notify", PHONE)
    rec.events.clear()
    start = asyncio.create_task(entry.runtime_data.launch.async_launch("1234", TV))
    await _turns()
    assert not start.done()
    await hass.services.async_call(DOMAIN, "stream_stop", {}, blocking=True)
    assert await start == {"connected": False, "sent": False, "reason": "cancelled"}
    await hass.async_block_till_done()
    assert "launch:1234" not in rec.order()
    assert rec.order()[-1] == f"turn_off:{TV}"
    assert pushes == []


async def test_no_stream_detection(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No streaming sensor and no stream entity: the TV is switched on, nothing to wait for."""
    _pc_off(hass)
    _tvs(hass)
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_stream_start() == {
        "connected": False,
        "reason": "no_stream_detection",
    }
    assert rec.pc_side() == ["note", "wake", "clear"]
    assert f"turn_on:{TV}" in rec.order()


# --- launch with a target ----------------------------------------------------------------------


async def test_launch_on_a_tv_waits_for_the_stream(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(tvs=(TV, TV2)))
    rec.events.clear()

    with patch("custom_components.steam_engine.stream.SETTLE", timedelta(0)):
        launch = asyncio.create_task(entry.runtime_data.launch.async_launch("1234", TV2))
        await _turns()
        assert rec.pc_side() == ["note", "wake"]
        assert json.loads(rec.notes()[0]["payload"])["appid"] == "1234"
        assert f"turn_on:{TV2}" in rec.order()
        hass.states.async_set(STREAMING, "on", {"clients": 1})
        assert await launch == {"connected": True, "sent": True}
    assert rec.pc_side() == ["note", "wake", "launch:1234", "clear"]


async def test_launch_into_a_settled_stream_at_once(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A stream connected since the start: no TV, no wake, the game goes into it."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234", TV) == {"connected": True, "sent": True}
    assert rec.order() == ["launch:1234"]


@pytest.mark.parametrize("target", [None, "pc"])
async def test_launch_without_a_tv_is_unchanged(
    hass: HomeAssistant, setup_entry: Setup, target: str | None
) -> None:
    _pc_off(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options())
    rec.events.clear()
    assert await entry.runtime_data.launch.async_launch("1234", target) == {"sent": True}
    assert rec.order() == ["wake", "launch:1234"]


async def test_launch_action_checks_the_target(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A TV that is not on the settings page, or streaming switched off: the action says so."""
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    entry = await setup_entry(_options())
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, "launch", {"appid": "1234", "target": TV2}, blocking=True, return_response=True
        )
    assert err.value.translation_key == "unknown_tv"

    hass.config_entries.async_update_entry(entry, options={**entry.options, **_options(enabled=False)})
    await hass.async_block_till_done(wait_background_tasks=True)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "stream_start", {}, blocking=True, return_response=True)
    assert err.value.translation_key == "streaming_off"


# --- stream_stop -------------------------------------------------------------------------------


async def test_stream_stop_turns_off_the_last_tv(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(tvs=(TV, TV2)))
    await entry.runtime_data.launch.async_stream_start(TV2)
    rec.events.clear()
    result = await hass.services.async_call(DOMAIN, "stream_stop", {}, blocking=True, return_response=True)
    assert result == {"stopped": True}
    await hass.async_block_till_done()
    assert rec.order() == [f"turn_off:{TV2}"]


async def test_stream_stop_without_a_start_turns_nothing_off(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No start since the restart: the TV of stream_on may show something else."""
    _pc_on(hass)
    _tvs(hass)
    rec = TvRecorder(hass)
    await setup_entry(_options())
    rec.events.clear()
    result = await hass.services.async_call(DOMAIN, "stream_stop", {}, blocking=True, return_response=True)
    assert result == {"stopped": False, "reason": "no_tv"}
    await hass.async_block_till_done()
    assert rec.order() == []


async def test_stream_stop_runs_the_stop_action(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    rec = TvRecorder(hass)
    await setup_entry(_options(stop=STOP_SCRIPT))
    rec.events.clear()
    await hass.services.async_call(DOMAIN, "stream_stop", {"media_player": TV}, blocking=True)
    await hass.async_block_till_done()
    assert rec.order() == [f"script:{STOP_SCRIPT}"]
    assert rec.scripts[0]["variables"] == {"media_player": TV, "pc": "", "appid": "", "host_id": ""}


async def test_switch_as_stop_action_is_turned_off(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    rec = TvRecorder(hass)
    await setup_entry(_options(stop="switch.tv_moonlight"))
    # After the setup: the switch platform of the integration registers the real services
    calls = {s: async_mock_service(hass, "switch", s) for s in ("turn_on", "turn_off")}
    rec.events.clear()
    await hass.services.async_call(DOMAIN, "stream_stop", {"media_player": TV}, blocking=True)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in calls["turn_off"]] == ["switch.tv_moonlight"]
    assert calls["turn_on"] == []


async def test_last_tv_kept_over_a_reload(hass: HomeAssistant, setup_entry: Setup) -> None:
    """An options change reloads the entry: End stream still knows the TV of the last start."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    rec = TvRecorder(hass)
    entry = await setup_entry(_options(tvs=(TV, TV2)))
    await entry.runtime_data.launch.async_stream_start(TV2)
    streaming = {**entry.options[SECTION_STREAMING], CONF_STOP_MODE: STOP_TV}
    hass.config_entries.async_update_entry(entry, options={**entry.options, SECTION_STREAMING: streaming})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.tvs.last_target == TV2
    rec.events.clear()
    result = await hass.services.async_call(DOMAIN, "stream_stop", {}, blocking=True, return_response=True)
    assert result == {"stopped": True}
    await hass.async_block_till_done()
    assert rec.order() == [f"turn_off:{TV2}"]


# --- what "End stream" does besides (stop_mode) -------------------------------------------------


def _stop_mode(mode: str) -> dict[str, Any]:
    options = _options()
    options[SECTION_STREAMING][CONF_STOP_MODE] = mode
    return options


def _close_games(rec: Recorder) -> int:
    return sum(1 for kind, data in rec.events if kind == "mqtt" and data["payload"] == "close_games")


def _playing(hass: HomeAssistant) -> None:
    """The PC is on, a stream connected, a game runs (before the setup, as at a reload)."""
    _pc_on(hass)
    _tvs(hass)
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    hass.states.async_set(GAME_RUNNING, "on", {"appid": 945360})


async def _woken(hass: HomeAssistant) -> None:
    await hass.services.async_call("switch", "turn_on", {"entity_id": ENTITY_WOKEN_BY_AUTOMATION}, blocking=True)


async def _stream_and_game_end(hass: HomeAssistant) -> None:
    """The games close, the client goes, the stream's grace (2 min) ends; the shut down waits on."""
    hass.states.async_set(GAME_RUNNING, "off", {"appid": 0})
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=3))
    await hass.async_block_till_done()
    await _turns(50)
    await hass.async_block_till_done()


def test_stop_mode_shuts_down_by_default() -> None:
    from custom_components.steam_engine.const import DEFAULT_OPTIONS

    assert DEFAULT_OPTIONS[SECTION_STREAMING][CONF_STOP_MODE] == STOP_SHUTDOWN


async def test_stop_mode_tv_leaves_game_and_pc(hass: HomeAssistant, setup_entry: Setup) -> None:
    _playing(hass)
    rec = TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_TV))
    await _woken(hass)
    presses = async_mock_service(hass, "button", "press")
    result = await hass.services.async_call(
        DOMAIN, "stream_stop", {"media_player": TV}, blocking=True, return_response=True
    )
    assert result == {"stopped": True}
    await _stream_and_game_end(hass)
    assert _close_games(rec) == 0
    assert presses == []


async def test_stop_mode_close_game(hass: HomeAssistant, setup_entry: Setup) -> None:
    """close_game: the games are closed, the PC stays on (auto off decides), also when woken."""
    _playing(hass)
    rec = TvRecorder(hass)
    entry = await setup_entry(_stop_mode(STOP_CLOSE_GAME))
    await _woken(hass)
    presses = async_mock_service(hass, "button", "press")
    result = await hass.services.async_call(
        DOMAIN, "stream_stop", {"media_player": TV}, blocking=True, return_response=True
    )
    assert result == {"stopped": True, "closing": True}
    assert _close_games(rec) == 1
    assert [d["topic"] for k, d in rec.events if k == "mqtt" and d["payload"] == "close_games"] == [
        entry.runtime_data.jobs.names.agent_command_topic
    ]
    await _stream_and_game_end(hass)
    assert presses == []


async def test_stop_mode_shutdown_when_woken(hass: HomeAssistant, setup_entry: Setup) -> None:
    """shutdown with the wake flag: games closed, then the PC shut down once free (stream grace over)."""
    _playing(hass)
    rec = TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_SHUTDOWN))
    await _woken(hass)
    presses = async_mock_service(hass, "button", "press")
    result = await hass.services.async_call(
        DOMAIN, "stream_stop", {"media_player": TV}, blocking=True, return_response=True
    )
    assert result == {"stopped": True, "closing": True, "shutdown": True}
    assert _close_games(rec) == 1
    await _turns()
    assert presses == []  # the game still runs
    await _stream_and_game_end(hass)
    assert [c.data["entity_id"] for c in presses] == [SHUTDOWN]


async def test_stop_mode_shutdown_not_woken(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A PC switched on by hand (no wake flag) is not shut down; the game is still closed."""
    _playing(hass)
    rec = TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_SHUTDOWN))
    presses = async_mock_service(hass, "button", "press")
    result = await hass.services.async_call(
        DOMAIN, "stream_stop", {"media_player": TV}, blocking=True, return_response=True
    )
    assert result == {"stopped": True, "closing": True}
    await _stream_and_game_end(hass)
    assert _close_games(rec) == 1
    assert presses == []


async def test_stop_mode_shutdown_by_the_button(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The button "End stream" does the same as the action."""
    _playing(hass)
    rec = TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_SHUTDOWN))
    await _woken(hass)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": ENTITY_STREAM_ON, "option": "Living room"}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "stream_start", {}, blocking=True, return_response=True)
    await hass.services.async_call("button", "press", {"entity_id": ENTITY_STREAM_STOP}, blocking=True)
    assert _close_games(rec) == 1
    # Caught only now: the press above is the real button service
    presses = async_mock_service(hass, "button", "press")
    await _stream_and_game_end(hass)
    assert SHUTDOWN in [c.data["entity_id"] for c in presses]


async def test_stop_mode_shutdown_aborted_by_a_new_stream(hass: HomeAssistant, setup_entry: Setup) -> None:
    """A stream that connects again after the stop keeps the PC on."""
    _playing(hass)
    TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_SHUTDOWN))
    await _woken(hass)
    presses = async_mock_service(hass, "button", "press")
    await hass.services.async_call(DOMAIN, "stream_stop", {"media_player": TV}, blocking=True)
    hass.states.async_set(GAME_RUNNING, "off", {"appid": 0})
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await hass.async_block_till_done()
    hass.states.async_set(STREAMING, "on", {"clients": 1})
    await hass.async_block_till_done()
    await _turns(50)
    hass.states.async_set(STREAMING, "off", {"clients": 0})
    await _stream_and_game_end(hass)
    assert presses == []


async def test_stop_mode_without_a_tv_does_nothing(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No stop action and no TV known (after a restart): nothing stopped, so no game closed and no
    shut down either; the stream may still run."""
    _playing(hass)
    rec = TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_SHUTDOWN))
    await _woken(hass)
    presses = async_mock_service(hass, "button", "press")
    result = await hass.services.async_call(DOMAIN, "stream_stop", {}, blocking=True, return_response=True)
    assert result == {"stopped": False, "reason": "no_tv"}
    await _stream_and_game_end(hass)
    assert _close_games(rec) == 0
    assert presses == []


async def test_stream_on_tells_the_stop_mode(hass: HomeAssistant, setup_entry: Setup) -> None:
    _pc_on(hass)
    _tvs(hass)
    TvRecorder(hass)
    await setup_entry(_stop_mode(STOP_CLOSE_GAME))
    assert hass.states.get(ENTITY_STREAM_ON).attributes["stop_mode"] == STOP_CLOSE_GAME
