"""Buttons that install, uninstall or start the game picked in the matching select (select.py),
and with TVs for streaming (stream_tv.py) the buttons that start and stop a stream.

They start the same jobs as the actions steam_engine.install, steam_engine.uninstall,
steam_engine.launch (always on the PC), steam_engine.stream_start (to the TV chosen in stream_on)
and steam_engine.stream_stop, without waiting for the PC to wake (up to 6 min), and clear the pick.
The job belongs to the config entry: a reload cancels it, and its errors are logged
(parts.start_task).
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    DOMAIN,
    ENTITY_INSTALL_GAME,
    ENTITY_LAUNCH_GAME,
    ENTITY_STREAM_START,
    ENTITY_STREAM_STOP,
    ENTITY_UNINSTALL_GAME,
    KEY_INSTALL_GAME,
    KEY_LAUNCH_GAME,
    KEY_STREAM_START,
    KEY_STREAM_STOP,
    KEY_UNINSTALL_GAME,
)
from .entity import SteamEngineEntity
from .game_choice import PICK_INSTALL, PICK_INSTALLED
from .parts import start_task
from .steam_jobs import SteamJobs

Action = Callable[[SteamJobs, str], Coroutine[Any, Any, Any]]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    buttons: list[ButtonEntity] = [
        GameButton(
            entry, KEY_INSTALL_GAME, PICK_INSTALL, ENTITY_INSTALL_GAME, "mdi:download",
            lambda jobs, appid: jobs.async_install([appid]),
        ),
        GameButton(
            entry, KEY_UNINSTALL_GAME, PICK_INSTALLED, ENTITY_UNINSTALL_GAME, "mdi:trash-can-outline",
            lambda jobs, appid: jobs.async_uninstall(appid),
        ),
        LaunchButton(entry),
    ]
    if entry.runtime_data.tvs.tvs:
        buttons += [StreamStartButton(entry), StreamStopButton(entry)]
    async_add_entities(buttons)


class GameButton(SteamEngineEntity, ButtonEntity):
    """install_game: installs the game picked in game_to_install; uninstall_game: uninstalls the
    game picked in installed_game."""

    def __init__(self, entry: ConfigEntry, key: str, pick: str, entity_id: str, icon: str, action: Action) -> None:
        super().__init__(entry, key, entity_id)
        self._entry = entry
        self._choice = entry.runtime_data.choice
        self._jobs = entry.runtime_data.jobs
        self._key = key
        self._pick = pick
        self._action = action
        self._attr_icon = icon

    def _check(self) -> None:
        """Raise when the job cannot start. Said here, as the job runs in the background and its
        answer would be lost."""

    async def async_press(self) -> None:
        appid = self._choice.get(self._pick)
        if appid is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_game_picked")
        self._check()
        self._choice.set(self._pick, None)
        start_task(self.hass, self._entry, self._action(self._jobs, appid), self._key)


class LaunchButton(GameButton):
    """launch_game: starts the game picked in installed_game; not while a game runs or a game is
    being moved."""

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(
            entry, KEY_LAUNCH_GAME, PICK_INSTALLED, ENTITY_LAUNCH_GAME, "mdi:play",
            lambda _jobs, appid: entry.runtime_data.launch.async_launch(appid),
        )
        self._launch = entry.runtime_data.launch

    def _check(self) -> None:
        reason = self._launch.blocked()
        if reason:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=reason)


class StreamStartButton(SteamEngineEntity, ButtonEntity):
    """stream_start: starts a stream to the TV chosen in stream_on (waking the PC); not while a game
    is being moved."""

    _attr_icon = "mdi:television-play"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, KEY_STREAM_START, ENTITY_STREAM_START)
        self._entry = entry
        self._launch = entry.runtime_data.launch

    async def async_press(self) -> None:
        reason = self._launch.blocked(game=False)
        if reason:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=reason)
        start_task(self.hass, self._entry, self._launch.async_stream_start(), KEY_STREAM_START)


class StreamStopButton(SteamEngineEntity, ButtonEntity):
    """stream_stop: the stop action, else turns off the TV of the last stream start; then what the
    option stop_mode says (steam_launch.py async_stream_stop)."""

    _attr_icon = "mdi:television-off"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, KEY_STREAM_STOP, ENTITY_STREAM_STOP)
        self._launch = entry.runtime_data.launch

    async def async_press(self) -> None:
        await self._launch.async_stream_stop()
