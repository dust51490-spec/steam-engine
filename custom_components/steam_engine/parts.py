"""Plumbing shared by the logic parts (pc_power.py, steam_jobs.py, ...): listeners, subscriptions
and timers that end on unload, MQTT subscriptions, jobs started without waiting, and waiting for a
condition."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time

_LOGGER = logging.getLogger(__name__)

POLL_SECONDS = 2  # wait_until looks again this often


class Timer:
    """One pending call of action, with the time it was due: start replaces a pending one, cancel
    ends it. Made with Part.timer, it ends with the part."""

    def __init__(self, hass: HomeAssistant, action: Callable[[datetime], None]) -> None:
        self.hass = hass
        self._action = action
        self._unsub: CALLBACK_TYPE | None = None

    @property
    def pending(self) -> bool:
        return self._unsub is not None

    @callback
    def start(self, when: float | timedelta | datetime) -> None:
        """In this long (seconds or timedelta) or at this time (datetime, UTC)."""
        self.cancel()
        if isinstance(when, datetime):
            self._unsub = async_track_point_in_utc_time(self.hass, self._fire, when)
        else:
            self._unsub = async_call_later(self.hass, when, self._fire)

    @callback
    def cancel(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _fire(self, now: datetime) -> None:
        self._unsub = None
        self._action(now)


class Part:
    """A logic part: the entities that show its state listen to it, and its subscriptions and timers
    end with async_stop (on unload); stopped says so afterwards, for jobs still running."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.stopped = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []
        self._timers: list[Timer] = []

    @callback
    def timer(self, action: Callable[[datetime], None]) -> Timer:
        """A timer for action that ends with the part (action must be a callback)."""
        timer = Timer(self.hass, action)
        self._timers.append(timer)
        return timer

    async def subscribe_mqtt(
        self, topic: str, on_message: Callable[[mqtt.ReceiveMessage], None], without: str
    ) -> bool:
        """Subscribe once Home Assistant's MQTT client is there, until the part stops. False when
        there is none (logged: "MQTT not available, " + without) or the part stopped meanwhile."""
        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            _LOGGER.warning("MQTT not available, %s", without)
            return False
        unsub = await mqtt.async_subscribe(self.hass, topic, on_message)
        if self.stopped:
            unsub()
            return False
        self._unsubs.append(unsub)
        return True

    @callback
    def async_start(self) -> None:
        """Subscribe; called once Home Assistant runs, so the watched entities have their states."""

    @callback
    def async_stop(self) -> None:
        self.stopped = True
        for timer in self._timers:
            timer.cancel()
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    @callback
    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()


async def _logged[T](target: Coroutine[Any, Any, T], name: str) -> T | None:
    """A job nobody waits for: say when a reload or unload stops it, and log its errors, which
    would otherwise go unseen."""
    try:
        return await target
    except asyncio.CancelledError:
        _LOGGER.warning("%s stopped: Steam Engine was reloaded or unloaded", name)
        raise
    except Exception:
        _LOGGER.exception("%s failed", name)
        return None


@callback
def start_task(
    hass: HomeAssistant, entry: ConfigEntry, target: Coroutine[Any, Any, Any], name: str, eager: bool = True
) -> asyncio.Task[Any]:
    """Start a job without waiting for it. It belongs to the config entry, so a reload or unload
    cancels it instead of leaving it running next to the new instance."""
    return entry.async_create_background_task(
        hass, _logged(target, f"Steam Engine {name}"), f"steam_engine {name}", eager_start=eager
    )


async def wait_until(
    check: Callable[[], bool],
    timeout: timedelta,
    while_waiting: Callable[[], Coroutine[Any, Any, None]] | None = None,
) -> bool:
    """Wait until check() is true, looking every 2 s; False when the timeout ends first.
    while_waiting runs before each pause."""
    try:
        async with asyncio.timeout(timeout.total_seconds()):
            while not check():
                if while_waiting is not None:
                    await while_waiting()
                await asyncio.sleep(POLL_SECONDS)
    except TimeoutError:
        return check()
    return True
