"""Selects that pick a game: one not installed (to install) and one installed (to uninstall or
start, and for its automatic updates); with TVs for streaming (stream_tv.py) also the TV a stream
starts on (stream_on) and where the card starts games (play_on: the PC or a TV).

The buttons in button.py start the job, switch.py switches the automatic updates. The options of
the game selects are the game names sorted by name; a name that two games share gets its app ID
added. The options of the target selects are the TVs' names in the order of the settings page
(play_on: "PC" first); the attribute targets holds the entity IDs in the same order ("pc" for the
PC), target the chosen one, and stream_on also stream_connected (stream.py) and stop_mode, for the card. They
keep their choice over restarts; a TV no longer on the settings page falls back to the first
option.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoreEntity

from . import protocol
from .agent_entities import AgentEntities, library_games
from .const import (
    ENTITY_GAME_TO_INSTALL,
    ENTITY_INSTALLED_GAME,
    ENTITY_PLAY_ON,
    ENTITY_STREAM_ON,
    KEY_PLAY_ON,
    KEY_STREAM_ON,
)
from .entity import SteamEngineEntity
from .game_choice import PICK_INSTALL, PICK_INSTALLED, GameChoice
from .steam_owned import SteamOwned
from .stream import PcStream
from .stream_tv import TARGET_PC, StreamTvs


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    data = entry.runtime_data
    selects: list[SelectEntity] = [
        GameToInstallSelect(entry, data.choice, data.owned),
        InstalledGameSelect(entry, data.choice, data.agent),
    ]
    if data.tvs.tvs:
        selects += [StreamOnSelect(entry, data.tvs, data.stream), PlayOnSelect(entry, data.tvs)]
    async_add_entities(selects)


class _GameSelect(SteamEngineEntity, SelectEntity):
    def __init__(self, entry: ConfigEntry, choice: GameChoice, key: str, entity_id: str, icon: str) -> None:
        super().__init__(entry, key, entity_id)
        self._choice = choice
        self._key = key
        self._attr_icon = icon
        self._attr_options = []
        self._attr_current_option = None
        self._appids: dict[str, str] = {}  # option -> app ID

    def _games(self) -> list[Any]:
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._choice.async_add_listener(self._refresh))
        self._refresh()

    @callback
    def _refresh(self) -> None:
        games = [g for g in self._games() if isinstance(g, dict) and protocol.valid_appid(str(g.get("appid") or ""))]
        games.sort(key=lambda g: str(g.get("name") or "").casefold())
        names = [str(g.get("name") or g["appid"]) for g in games]
        counts = Counter(names)
        self._appids = {}
        for g, name in zip(games, names):
            label = name if counts[name] == 1 else f"{name} ({g['appid']})"
            if label in self._appids:  # only if a name looks like "<other name> (<its app ID>)"
                label = f"{label} ({g['appid']})"
            self._appids[label] = str(g["appid"])
        picked = self._choice.get(self._key)
        if picked is not None and picked not in self._appids.values():
            # The game left the list (installed or uninstalled meanwhile): nothing picked
            self._choice.set(self._key, None)
            return  # the listener calls _refresh again
        self._attr_options = list(self._appids)
        self._attr_current_option = next((o for o, a in self._appids.items() if a == picked), None)
        self._write_if_changed((self._attr_options, self._attr_current_option))

    async def async_select_option(self, option: str) -> None:
        self._choice.set(self._key, self._appids[option])


class GameToInstallSelect(_GameSelect):
    """Owned games that are not installed (sensor not_installed)."""

    def __init__(self, entry: ConfigEntry, choice: GameChoice, owned: SteamOwned) -> None:
        super().__init__(entry, choice, PICK_INSTALL, ENTITY_GAME_TO_INSTALL, "mdi:tray-arrow-down")
        self._owned = owned

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._owned.async_add_listener(self._refresh))
        await super().async_added_to_hass()

    def _games(self) -> list[Any]:
        return list(self._owned.missing)


class InstalledGameSelect(_GameSelect):
    """Installed games (the agent's library sensor)."""

    def __init__(self, entry: ConfigEntry, choice: GameChoice, agent: AgentEntities) -> None:
        super().__init__(entry, choice, PICK_INSTALLED, ENTITY_INSTALLED_GAME, "mdi:gamepad-variant-outline")
        self._agent = agent

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_track_state_change_event(self.hass, [self._agent.library], self._on_library))
        await super().async_added_to_hass()

    @callback
    def _on_library(self, event: Event[EventStateChangedData]) -> None:
        self._refresh()

    def _games(self) -> list[Any]:
        # Games on a drive that is not there (unavailable) cannot be uninstalled now
        return [g for g in library_games(self.hass, self._agent) or [] if not g.get("unavailable")]


class _TargetSelect(SteamEngineEntity, SelectEntity, RestoreEntity):
    """A TV of the settings page (or the PC) as the target of a stream or a game."""

    def __init__(
        self, entry: ConfigEntry, key: str, entity_id: str, icon: str, tvs: StreamTvs, targets: list[str]
    ) -> None:
        super().__init__(entry, key, entity_id)
        self._tvs = tvs
        self._targets = targets  # entity IDs ("pc" for the PC), never empty
        self._attr_icon = icon
        self._target = targets[0]
        # Real labels need the TVs' states; the select platform reads options before the entity is added
        self._attr_options = list(targets)
        self._attr_current_option = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self._choose(str(last.attributes.get("target") or "") if last is not None else "")
        # The options are the TVs' names, which come with their states
        self.async_on_remove(async_track_state_change_event(self.hass, self._tvs.tvs, self._on_tv))
        self._refresh()

    def _choose(self, target: str) -> None:
        self._target = target if target in self._targets else self._targets[0]

    def _labels(self) -> list[str]:
        names = ["PC" if t == TARGET_PC else self._tvs.name(t) for t in self._targets]
        counts = Counter(names)
        return [name if counts[name] == 1 else f"{name} ({t})" for name, t in zip(names, self._targets)]

    def _attributes(self) -> dict[str, Any]:
        return {"targets": list(self._targets), "target": self._target}

    @callback
    def _on_tv(self, event: Event[EventStateChangedData]) -> None:
        self._refresh()

    @callback
    def _refresh(self) -> None:
        labels = self._labels()
        self._attr_options = labels
        self._attr_current_option = labels[self._targets.index(self._target)]
        self._attr_extra_state_attributes = self._attributes()
        self._write_if_changed((labels, self._attr_extra_state_attributes))

    async def async_select_option(self, option: str) -> None:
        self._choose(self._targets[self._labels().index(option)])
        self._refresh()


class StreamOnSelect(_TargetSelect):
    """The TV of the button "Start stream" and of stream_start without a TV."""

    def __init__(self, entry: ConfigEntry, tvs: StreamTvs, stream: PcStream) -> None:
        super().__init__(entry, KEY_STREAM_ON, ENTITY_STREAM_ON, "mdi:television-play", tvs, list(tvs.tvs))
        self._stream = stream

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._stream.async_add_listener(self._refresh))

    def _choose(self, target: str) -> None:
        super()._choose(target)
        self._tvs.stream_on = self._target

    def _attributes(self) -> dict[str, Any]:
        return {
            **super()._attributes(),
            "stream_connected": self._stream.connected,
            "stop_mode": self._tvs.stop_mode,  # what "End stream" does besides, for the card
        }


class PlayOnSelect(_TargetSelect):
    """Where the card starts a game: the PC, or a TV (in a stream). Automations and the button
    launch_game always start on the PC."""

    def __init__(self, entry: ConfigEntry, tvs: StreamTvs) -> None:
        super().__init__(entry, KEY_PLAY_ON, ENTITY_PLAY_ON, "mdi:gamepad-variant-outline", tvs, [TARGET_PC, *tvs.tvs])
