"""TVs a stream can be started on (settings page, section Streaming: tvs, app_source, start_action,
stop_action) and what is chosen for them: the TV the button "Start stream" streams to (select
stream_on) and where the card starts a game (select play_on: "pc" or a TV).

Only generic actions and the user's own entities: no ADB, no app intents, nothing of a TV platform.
A TV is switched on with media_player.turn_on and counts as ready once it is neither off, in standby,
unknown nor unavailable (within TV_WAIT); the source app_source is picked only when the TV offers it in its
source list. The start action runs once the PC and the TV are ready, the stop action instead of
turning the TV off; they are triggered like the wake entity (WAKE_ACTIONS; a switch as stop action is
turned off), without waiting, and
only scripts get the variables media_player, pc, appid and host_id (the streaming host's ID the
agent reports, '' without one). The flows that wake the PC and wait for
the stream are in steam_launch.py (async_stream_start).

The stream entities exist only with streaming switched on and at least one TV; otherwise the setup
removes them from the entity registry by their unique IDs (remove_stream_entities).
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.const import STATE_OFF, STATE_STANDBY, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import (
    CONF_APP_SOURCE,
    CONF_START_ACTION,
    CONF_STOP_ACTION,
    CONF_STOP_MODE,
    CONF_STREAMING_ENABLED,
    CONF_TVS,
    DOMAIN,
    SECTION_STREAMING,
    STOP_MODES,
    STOP_SHUTDOWN,
    STREAM_ENTITY_KEYS,
    WAKE_ACTIONS,
    unique_id,
)
from .agent_entities import optional_agent_entity
from .part_state import PartState
from .parts import wait_until
from .pc import UNNAMED, PcNames

_LOGGER = logging.getLogger(__name__)

# The target of a game start on the PC itself (steam_engine.launch target, select play_on)
TARGET_PC = "pc"
# A TV that was switched on gets this long to report that it is on
TV_WAIT = timedelta(seconds=30)
NOT_ON = (STATE_OFF, STATE_STANDBY, STATE_UNKNOWN, STATE_UNAVAILABLE)


class StreamTvs:
    """The TVs of the settings page and what is chosen for them."""

    def __init__(self, hass: HomeAssistant, options: dict[str, dict], state: PartState, names: PcNames = UNNAMED) -> None:
        self.hass = hass
        self.names = names
        self._state = state
        # The TV switched on last, the one stream_stop turns off; kept over a restart or reload
        self._last_target = str(state.take("tvs").get("last_target") or "")
        state.keep("tvs", lambda: {"last_target": self._last_target})
        streaming = options[SECTION_STREAMING]
        self.enabled = bool(streaming[CONF_STREAMING_ENABLED])
        self.tvs: list[str] = [str(tv) for tv in streaming[CONF_TVS] or []] if self.enabled else []
        self.app_source = str(streaming[CONF_APP_SOURCE] or "").strip()
        self.start_action = str(streaming[CONF_START_ACTION] or "")
        self.stop_action = str(streaming[CONF_STOP_ACTION] or "")
        # What "End stream" does besides (steam_launch.py async_stream_stop)
        mode = str(streaming[CONF_STOP_MODE] or "")
        self.stop_mode = mode if mode in STOP_MODES else STOP_SHUTDOWN
        # The TV of the button "Start stream" and of stream_start without a TV (select stream_on)
        self.stream_on = self.tvs[0] if self.tvs else ""
        # Counts the stops: a stream start that is still waiting ends when it changes
        self.stops = 0

    @property
    def last_target(self) -> str:
        """The TV switched on last, the one stream_stop turns off."""
        return self._last_target

    @last_target.setter
    def last_target(self, tv: str) -> None:
        self._last_target = tv
        self._state.changed()

    def name(self, tv: str) -> str:
        state = self.hass.states.get(tv)
        return state.name if state is not None else tv

    def _ready(self, tv: str) -> bool:
        state = self.hass.states.get(tv)
        return state is not None and state.state not in NOT_ON

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        """Start an action without waiting for it (its errors are logged by Home Assistant)."""
        try:
            await self.hass.services.async_call(domain, service, data, blocking=False)
        except Exception:  # noqa: BLE001 - e.g. the domain not loaded: the stream goes on without it
            _LOGGER.warning("Could not call %s.%s for %s", domain, service, data.get("entity_id"), exc_info=True)

    async def async_turn_on(self, tv: str) -> bool:
        """Switch the TV on and wait up to TV_WAIT for it; then pick app_source if the TV offers it.
        False when the TV did not come."""
        self.last_target = tv
        await self._call("media_player", "turn_on", {"entity_id": tv})
        if not await wait_until(lambda: self._ready(tv), TV_WAIT):
            return False
        state = self.hass.states.get(tv)
        sources = state.attributes.get("source_list") if state is not None else None
        if self.app_source and isinstance(sources, list) and self.app_source in sources:
            await self._call("media_player", "select_source", {"entity_id": tv, "source": self.app_source})
        return True

    def host_id(self) -> str:
        """The ID of the streaming host on the PC (attribute host_id of the agent's sensor Streaming,
        e.g. Sunshine's uniqueid that Moonlight connects to); '' while the agent reports none."""
        state = self.hass.states.get(optional_agent_entity(self.hass, "streaming", self.names))
        value = state.attributes.get("host_id") if state is not None else None
        return value if isinstance(value, str) else ""

    async def async_run(self, entity: str, tv: str, appid: str = "", stop: bool = False) -> None:
        """Trigger the start or stop action; a script gets the variables media_player, pc, appid and
        host_id. A switch is turned on to start and off to stop."""
        domain = entity.split(".", 1)[0]
        service = "turn_off" if stop and domain == "switch" else WAKE_ACTIONS.get(domain)
        if service is None:
            return
        data: dict[str, Any] = {"entity_id": entity}
        if domain == "script":
            data["variables"] = {
                "media_player": tv,
                "pc": self.names.pc_name,
                "appid": appid,
                "host_id": self.host_id(),
            }
        await self._call(domain, service, data)

    async def async_stop_stream(self, tv: str | None = None) -> dict[str, Any]:
        """The stop action, else turn the TV off: the one asked for, else the one switched on last
        (none after a restart of Home Assistant: a stream started elsewhere may not be on that TV).
        Ends a stream start that is still waiting; never ends the game and never shuts the PC down."""
        self.stops += 1
        tv = tv or self.last_target
        if self.stop_action:
            await self.async_run(self.stop_action, tv, stop=True)
        elif tv:
            await self._call("media_player", "turn_off", {"entity_id": tv})
        else:
            return {"stopped": False, "reason": "no_tv"}
        _LOGGER.info("Stream stopped (%s)", self.stop_action or tv)
        return {"stopped": True}


@callback
def remove_stream_entities(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the stream entities (streaming switched off, or no TV): exactly their fixed unique IDs."""
    registry = er.async_get(hass)
    for key, domain in STREAM_ENTITY_KEYS.items():
        if entity_id := registry.async_get_entity_id(domain, DOMAIN, unique_id(entry_id, key)):
            registry.async_remove(entity_id)
