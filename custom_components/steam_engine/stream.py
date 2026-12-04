"""Whether a stream to the PC is connected (Sunshine, Apollo or a host of the user's own).

Two sources count: the agent's sensor "Streaming" (only on PCs where the agent found Sunshine or
Apollo, PROTOCOL.md) and the stream entity chosen on the settings page (a binary_sensor or
input_boolean that is on while a stream is connected, for Steam Link, Parsec and others). While a
stream is connected, and for GRACE after the last one ended, the PC is never shut down (pc_power.py);
this protection is always on. The agent's sensor may be created only after the setup (first agent
start after Sunshine was installed) and may get another entity ID: it is looked up again whenever the
entity registry changes, without a reload.

A game start that wakes the PC can wait for a stream (option launch_waits, steam_jobs.py): it starts
the game once a stream is connected and SETTLE old (settled).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .agent_entities import optional_agent_entity
from .const import CONF_STREAM_ENTITY, SECTION_STREAMING
from .parts import Part
from .pc import UNNAMED, PcNames
from .steam_events import EVENT_STREAM_CONNECTED, EVENT_STREAM_DISCONNECTED, fire
from .texts import Texts

# After the last stream ended the PC is still protected this long (the client reconnects, the user
# starts a game on the TV again). A safety margin, not a setting.
GRACE = timedelta(minutes=2)
# A fresh connection gets this long before a game is started into it (the host switches its display).
# A safety margin, not a setting.
SETTLE = timedelta(seconds=5)
# The agent's sensor comes with its first state, a few seconds after the agent is online: a stream
# start waits this long for it (its host_id is what Moonlight connects to). A safety margin.
REPORT_WAIT = timedelta(seconds=30)
NOT_KNOWN = (STATE_UNKNOWN, STATE_UNAVAILABLE)


class PcStream(Part):
    """Whether a stream is connected, and whether it keeps the PC on (connected, or within GRACE)."""

    def __init__(self, hass: HomeAssistant, options: dict[str, dict], names: PcNames = UNNAMED) -> None:
        super().__init__(hass)
        self.names = names
        self.tx = Texts(hass)
        self.entity: str = options[SECTION_STREAMING][CONF_STREAM_ENTITY] or ""
        self.sensor = ""  # the agent's sensor, looked up at the start
        self.connected = False
        self.clients = 0
        # When the current connection was seen; None while not connected, or connected since the start
        self.connected_since: datetime | None = None
        self._announced = False  # a connect was announced and its end not yet
        self._grace: CALLBACK_TYPE | None = None  # pending while the last stream ended less than GRACE ago
        self._unsub_states: CALLBACK_TYPE | None = None
        self.stopped = False  # unloaded: the state above no longer changes

    @property
    def active(self) -> bool:
        """A stream keeps the PC on: connected, or ended less than GRACE ago."""
        return self.connected or self._grace is not None

    @property
    def detects(self) -> bool:
        """A stream can be seen at all: the stream entity is set, or the agent's sensor exists (its
        entity ID is never empty, it may just not be there)."""
        return bool(self.entity) or self.hass.states.get(self.sensor) is not None

    def reported(self) -> bool:
        """The agent has reported its sensor (a known state, with host_id), or there is no such sensor
        (no Sunshine or Apollo on the PC)."""
        state = self.hass.states.get(self.sensor)
        return state is None or state.state not in NOT_KNOWN

    def settled(self) -> bool:
        """Connected, and the connection is at least SETTLE old (or older than the start)."""
        return self.connected and (
            self.connected_since is None or dt_util.utcnow() - self.connected_since >= SETTLE
        )

    def busy_by(self) -> list[str]:
        """Why the stream keeps the PC on, for busy_by and the push of a refused shutdown."""
        if self.connected:
            return [self.tx("busy_stream")]
        return [self.tx("busy_stream_ended")] if self._grace is not None else []

    @callback
    def async_start(self) -> None:
        self._unsubs.append(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry))
        self._track()
        # The state at the start is taken silently: no event and no grace for a restart or a reload
        self.clients = self._clients()
        self.connected = self.clients > 0
        self._announced = self.connected
        if self.connected:
            self._notify_listeners()  # the busy sensor was written before the start

    @callback
    def async_stop(self) -> None:
        self.stopped = True
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None
        self._cancel_grace()
        super().async_stop()

    def _track(self) -> bool:
        """Watch the agent's sensor under its current entity ID and the stream entity; True when the
        sensor's entity ID changed."""
        sensor = optional_agent_entity(self.hass, "streaming", self.names)
        if sensor == self.sensor and self._unsub_states is not None:
            return False
        if self._unsub_states is not None:
            self._unsub_states()
        self.sensor = sensor
        watched = [e for e in dict.fromkeys((sensor, self.entity)) if e]
        self._unsub_states = async_track_state_change_event(self.hass, watched, self._on_change)
        return True

    @callback
    def _on_registry(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        data = event.data
        if data["action"] == "update" and "entity_id" not in data["changes"]:
            return
        if self._track():
            self._update(live=False)

    def _clients(self) -> int:
        """Connected clients: the agent's count, 1 for the stream entity, 0 for unknown or unavailable."""
        state = self.hass.states.get(self.sensor)
        if state is not None and state.state == STATE_ON:
            try:
                return max(1, int(state.attributes.get("clients") or 1))
            except (TypeError, ValueError):
                return 1
        own = self.hass.states.get(self.entity) if self.entity else None
        return 1 if own is not None and own.state == STATE_ON else 0

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        old, new = event.data["old_state"], event.data["new_state"]
        # Only a change between known states is news: not an entity that appears (HA start, MQTT
        # discovery), goes or comes back from unavailable (MQTT connection, expire_after)
        live = old is not None and new is not None and old.state not in NOT_KNOWN and new.state not in NOT_KNOWN
        self._update(live)

    @callback
    def _update(self, live: bool) -> None:
        self.clients = self._clients()
        connected = self.clients > 0
        if connected == self.connected:
            return  # e.g. a second client: no news for the power logic
        self.connected = connected
        self.connected_since = dt_util.utcnow() if connected else None
        self._cancel_grace()
        if not connected:
            self._grace = async_call_later(self.hass, GRACE, self._on_grace_over)
        # A connect within GRACE after an announced one, or an end not seen live (the PC went away and
        # the sensor expired), is no news yet: that end is announced when GRACE is over
        if live and connected != self._announced:
            self._announce(connected)
        self._notify_listeners()

    @callback
    def _on_grace_over(self, _now: datetime) -> None:
        self._grace = None
        if self._announced:
            self._announce(False)
        self._notify_listeners()  # the power logic decides again right away

    def _announce(self, connected: bool) -> None:
        self._announced = connected
        event = EVENT_STREAM_CONNECTED if connected else EVENT_STREAM_DISCONNECTED
        fire(self.hass, event, {"clients": self.clients}, self.names)

    def _cancel_grace(self) -> None:
        if self._grace is not None:
            self._grace()
            self._grace = None
