"""Whether the agent is silent while the PC is on, in one place for the hint under Repairs
(issues.py) and the push (steam_notify.py), each with a wait of its own.

Silent: the PC is on (presence.py) and the agent is offline (its last will), or online with its
state expired (it hangs). Not silent while Home Assistant's MQTT connection is down (agent_online
unavailable): then nothing is known about the agent. After a wake only the time since the PC came
on counts. No polling: each wait has a timer for the moment it would be over.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial

from homeassistant.const import STATE_ON
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .agent_entities import AgentEntities
from .parts import Part
from .presence import PcPresence
from .values import NOT_KNOWN


class _Wait:
    """One watcher: told on_change(True) once the agent has been silent for after, and
    on_change(False) once it reports again; first with the current value."""

    def __init__(self, after: timedelta, on_change: Callable[[bool], None]) -> None:
        self.after = after
        self.on_change = on_change
        self.silent: bool | None = None
        self.timer: CALLBACK_TYPE | None = None

    def cancel_timer(self) -> None:
        if self.timer is not None:
            self.timer()
            self.timer = None


class AgentSilence(Part):
    """since: since when the agent is silent while the PC is on, None otherwise."""

    def __init__(self, hass: HomeAssistant, agent: AgentEntities, presence: PcPresence) -> None:
        super().__init__(hass)
        self.agent = agent
        self.presence = presence
        self._waits: list[_Wait] = []

    @property
    def since(self) -> datetime | None:
        if not self.presence.on:
            return None
        online = self.hass.states.get(self.agent.agent_online)
        if online is None or online.state in NOT_KNOWN:
            return None
        if online.state == STATE_ON:
            running = self.hass.states.get(self.agent.steam_running)
            if running is None or running.state not in NOT_KNOWN:
                return None
            since = running.last_changed
        else:
            since = online.last_changed
        return max(self.presence.since, since)

    @callback
    def async_start(self) -> None:
        self._unsubs.append(self.presence.async_add_listener(self._on_change))
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [self.agent.agent_online, self.agent.steam_running], self._on_change
            )
        )
        self._unsubs.append(self._cancel_timers)

    @callback
    def async_watch(self, after: timedelta, on_change: Callable[[bool], None]) -> CALLBACK_TYPE:
        """Call on_change with the current value now, then whenever it changes (see _Wait)."""
        wait = _Wait(after, on_change)
        self._waits.append(wait)
        self._check(wait, dt_util.utcnow())

        @callback
        def remove() -> None:
            wait.cancel_timer()
            self._waits.remove(wait)

        return remove

    @callback
    def _cancel_timers(self) -> None:
        for wait in self._waits:
            wait.cancel_timer()

    @callback
    def _on_change(self, _event: Event | None = None) -> None:
        now = dt_util.utcnow()
        for wait in list(self._waits):
            self._check(wait, now)

    @callback
    def _check(self, wait: _Wait, now: datetime) -> None:
        """now: the time of the change, or the time the timer was set for."""
        wait.cancel_timer()
        since = self.since
        silent = False
        if since is not None:
            remaining = wait.after - (now - since)
            if remaining <= timedelta(0):
                silent = True
            else:
                wait.timer = async_call_later(self.hass, remaining, partial(self._timer_over, wait))
        if silent != wait.silent:
            wait.silent = silent
            wait.on_change(silent)

    @callback
    def _timer_over(self, wait: _Wait, now: datetime) -> None:
        wait.timer = None
        if wait in self._waits:
            self._check(wait, now)
