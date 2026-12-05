"""Steam Engine: keeps the Steam games of a Windows PC up to date and switches the PC on and off.

The integration talks to a small agent on the PC over MQTT (see PROTOCOL.md). Its parts:
presence.py (whether the PC is on), pc_power.py (wake, auto off, idle prompt, reminder, the PC
switch), steam_progress.py (download state, Steam busy), plugin_busy.py (plugins that keep the PC
busy), stream.py (a connected stream keeps the PC on), stream_tv.py (the TVs a stream starts
on), steam_updates.py (update check), steam_jobs.py (install, uninstall and move jobs with a
queue, automatic updates), steam_launch.py (game starts and streams), steam_move.py (what a move to another drive reports), active_hours.py (the time of day for automatic work), steam_owned.py
(owned games and new purchases), steam_images.py (the games' image URLs from the Steam store),
steam_notify.py (pushes), steam_events.py (events for automations), game_choice.py with select.py, button.py
and switch.py (pick a game to install, uninstall, start or update automatically) and issues.py
(hints under Repairs). parts.py has what they share. All settings are on one options page;
steam_account.py checks the Steam key and account there, with the Steam Web API requests of
steam_api.py. websocket.py answers the dashboard card (game_size.py: the install size of a game
that is not installed), which the integration serves itself from frontend/ (see
_async_register_card).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import timedelta
import hashlib
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .active_hours import ActiveHours
from .agent_entities import (
    AgentEntities,
    async_reload_on_rename,
    async_reload_when_agent_appears,
    resolve_agent_entities,
)
from .agent_silence import AgentSilence
from .const import CONF_REACHABLE_ENTITY, DOMAIN, SECTION_PC, STORAGE_VERSION, merged_options
from .device import steam_engine_device
from .game_choice import GameChoice
from .game_size import async_remove_store as async_remove_game_sizes
from .issues import SteamEngineIssues, delete_all
from .own_entities import OwnEntities
from .part_state import PartState, async_remove_part_state
from .parts import Part, start_task
from .pc import ATTR_PC, UNNAMED, PcNames, entry_pc_names, pick_entry
from .pc_power import PcPower
from .plugin_busy import PluginBusy
from .presence import PcPresence
from .space import drive_id, drives_of
from .steam_images import SteamImages, async_remove_store as async_remove_images
from .steam_jobs import SteamJobs, parse_appids
from .steam_launch import SteamLaunch
from .steam_move import SteamMove
from .steam_events import SteamEvents
from .steam_notify import SteamNotify
from .steam_owned import SteamOwned
from .steam_progress import SteamProgress
from .steam_updates import SteamUpdates
from .stream import PcStream
from .stream_tv import TARGET_PC, StreamTvs, remove_stream_entities
from .websocket import async_register_websocket

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]

# The dashboard card: one JavaScript module, served at this URL and loaded on every dashboard
CARD_URL = f"/{DOMAIN}/steam-engine-card.js"
CARD_PATH = Path(__file__).parent / "frontend" / "steam-engine-card.js"

SERVICE_PC_WAKE = "pc_wake"
SERVICE_PC_SHUTDOWN_WHEN_IDLE = "pc_shutdown_when_idle"
SERVICE_CHECK_UPDATES = "check_updates"
SERVICE_CHECK_OWNED = "check_owned"
SERVICE_INSTALL = "install"
SERVICE_UNINSTALL = "uninstall"
SERVICE_MOVE = "move"
SERVICE_SET_AUTO_UPDATE = "set_auto_update"
SERVICE_SET_MUTED = "set_muted"
SERVICE_LAUNCH = "launch"
SERVICE_REFRESH = "refresh"
SERVICE_STREAM_START = "stream_start"
SERVICE_STREAM_STOP = "stream_stop"

# Every action takes "pc": only with several PCs, which one (_loaded_entry)
PC_FIELD = {vol.Optional(ATTR_PC): cv.string}
PC_WAKE_SCHEMA = vol.Schema(
    {
        **PC_FIELD,
        vol.Optional("wait_for_entity"): cv.entity_id,
        vol.Optional("wait_for_state"): cv.string,
        vol.Optional("timeout_minutes", default=6): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
    }
)
NO_FIELDS_SCHEMA = vol.Schema(PC_FIELD)
# The drive for a first install: its letter, with or without the colon ("E", "e:"), sent in lower case;
# empty means none (Steam's default library). A drive of a Linux PC is given by the place it is
# mounted at ("/mnt/games"): that stays as it is here, _drive_of() makes the drive's letter of it
DRIVE_MSG = "drive must be a drive letter, or for a Linux PC the place the drive is mounted at"
DRIVE = vol.All(
    cv.string,
    str.strip,
    vol.Match(r"^(?:[A-Za-z]:?|/.*)?$", msg=DRIVE_MSG),
    lambda v: (v if v.startswith("/") else v[:1].lower()) or None,
)
# install takes several games (a comma separated text or a list), the others exactly one
INSTALL_SCHEMA = vol.Schema(
    {**PC_FIELD, vol.Required("appid"): vol.Any(cv.string, [vol.Coerce(str)]), vol.Optional("drive"): DRIVE}
)
ONE_APPID = vol.All(cv.string, vol.Match(r"^\s*[0-9]+\s*$", msg="appid must be one app ID"))
ONE_APPID_SCHEMA = vol.Schema({**PC_FIELD, vol.Required("appid"): ONE_APPID})
# move: one game and the drive to move it to (a letter, with or without the colon, sent in lower case;
# for a Linux PC the place the drive is mounted at, see DRIVE)
MOVE_SCHEMA = vol.Schema(
    {
        **PC_FIELD,
        vol.Required("appid"): ONE_APPID,
        vol.Required("drive"): vol.All(
            cv.string,
            str.strip,
            vol.Match(r"^(?:[A-Za-z]:?|/.*)$", msg=DRIVE_MSG),
            lambda v: v if v.startswith("/") else v[:1].lower(),
        ),
    }
)
# launch: without target (or "pc") the game starts on the PC, with a TV of the settings page in a
# stream to that TV
LAUNCH_SCHEMA = vol.Schema({**PC_FIELD, vol.Required("appid"): ONE_APPID, vol.Optional("target"): cv.string})
STREAM_START_SCHEMA = vol.Schema(
    {**PC_FIELD, vol.Optional("media_player"): cv.entity_id, vol.Optional("appid"): ONE_APPID}
)
STREAM_STOP_SCHEMA = vol.Schema({**PC_FIELD, vol.Optional("media_player"): cv.entity_id})
AUTO_UPDATE_SCHEMA = vol.Schema({**PC_FIELD, vol.Required("appid"): ONE_APPID, vol.Optional("enabled"): cv.boolean})
PC_SHUTDOWN_SCHEMA = vol.Schema(
    {
        **PC_FIELD,
        vol.Optional("max_wait_hours", default=6): vol.All(vol.Coerce(int), vol.Range(min=1, max=24)),
    }
)


@dataclass
class SteamEngineData:
    agent: AgentEntities
    presence: PcPresence
    power: PcPower
    progress: SteamProgress
    plugin_busy: PluginBusy
    stream: PcStream
    updates: SteamUpdates
    jobs: SteamJobs
    launch: SteamLaunch
    owned: SteamOwned
    device: DeviceInfo
    choice: GameChoice
    images: SteamImages
    move: SteamMove
    tvs: StreamTvs
    names: PcNames = UNNAMED


type SteamEngineConfigEntry = ConfigEntry[SteamEngineData]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_register_websocket(hass)
    _register_services(hass)
    await _async_register_card(hass)
    return True


async def _async_register_card(hass: HomeAssistant) -> None:
    """Serve the dashboard card and load it on every dashboard, so it needs no entry under Resources
    (works in storage and YAML dashboards). Once per Home Assistant run: async_setup is not called
    again when the entry reloads, and a second static path for the same URL would fail. The URL
    carries the version and a hash of the file, so browsers and the app fetch the card anew whenever
    it changed (also a new card in the same version), without clearing their cache. It is served
    without Home Assistant's long-term cache headers (31 days)."""
    integration = await async_get_integration(hass, DOMAIN)
    await hass.http.async_register_static_paths([StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)])
    add_extra_js_url(hass, f"{CARD_URL}?v={integration.version}-{await hass.async_add_executor_job(card_hash)}")


def card_hash() -> str:
    """The first 8 hex characters of the SHA-256 of the card file (in the executor: reads the file)."""
    return hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:8]


async def async_setup_entry(hass: HomeAssistant, entry: SteamEngineConfigEntry) -> bool:
    options = merged_options(dict(entry.options))
    names = entry_pc_names(entry.data)
    agent, agent_complete = resolve_agent_entities(hass, names)
    if not agent_complete:
        entry.async_on_unload(async_reload_when_agent_appears(hass, entry.entry_id, names))
    entry.async_on_unload(async_reload_on_rename(hass, entry.entry_id, names))
    own = OwnEntities(hass, entry.entry_id, names)
    # What the parts keep over a restart, loaded before any part is made (part_state.py)
    state = PartState(hass, names)
    await state.async_load()
    entry.async_on_unload(state.async_save)
    presence = PcPresence(hass, agent, options[SECTION_PC][CONF_REACHABLE_ENTITY] or "")
    silence = AgentSilence(hass, agent, presence)
    issues = SteamEngineIssues(hass, agent, silence, names)
    progress = SteamProgress(hass, agent, presence, state)
    plugin_busy = PluginBusy(hass, names)
    stream = PcStream(hass, options, names)
    power = PcPower(hass, options, agent, own, presence, progress, plugin_busy, stream, state, names)
    updates = SteamUpdates(hass, entry, options, agent, progress, state, names)
    hours = ActiveHours(hass, options)
    move = SteamMove(hass, entry, progress, names)
    tvs = StreamTvs(hass, options, state, names)
    if not tvs.tvs:
        remove_stream_entities(hass, entry.entry_id)
    jobs = SteamJobs(hass, entry, options, power, progress, updates, agent, hours, move, tvs, names)
    await jobs.async_load()
    launch = SteamLaunch(hass, entry, options, jobs)
    owned = SteamOwned(hass, entry, options, agent, own, jobs, state, names)
    images = SteamImages(hass, entry, agent, updates, owned, names)
    await images.async_load()
    notify = SteamNotify(hass, entry, options, presence, silence, progress, jobs, updates, owned, agent, names)
    events = SteamEvents(hass, agent, progress, jobs, owned, own, names)
    choice = GameChoice(hass)
    entry.runtime_data = SteamEngineData(
        agent,
        presence,
        power,
        progress,
        plugin_busy,
        stream,
        updates,
        jobs,
        launch,
        owned,
        steam_engine_device(hass, entry, names),
        choice,
        images,
        move,
        tvs,
        names,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # In this order: each part reads the ones before it
    parts: tuple[Part, ...] = (
        presence, silence, progress, plugin_busy, stream, power, updates, hours, move, jobs, launch, owned, images, notify, events, issues
    )

    # Start only when HA is running, so the watched entities have their states.
    @callback
    def _start(_hass: HomeAssistant) -> None:
        for part in parts:
            part.async_start()
        # Now that every part listens: the end of the job handed over, when it came while HA was down
        progress.async_found_end()

    entry.async_on_unload(async_at_started(hass, _start))
    for part in parts:
        entry.async_on_unload(part.async_stop)
    entry.async_on_unload(choice.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SteamEngineConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SteamEngineConfigEntry) -> None:
    names = entry_pc_names(entry.data)
    delete_all(hass, names)
    # A new entry starts with empty lists (no old job or queue that starts by itself)
    await Store(hass, STORAGE_VERSION, names.store_key).async_remove()
    await async_remove_images(hass, names)
    await async_remove_part_state(hass, names)
    # The game sizes are kept for all PCs together: removed with the last one (an ignored found PC
    # is none)
    if not [e for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False) if e.entry_id != entry.entry_id]:
        await async_remove_game_sizes(hass)


async def _async_options_updated(hass: HomeAssistant, entry: SteamEngineConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _loaded_entry(hass: HomeAssistant, pc: str | None = None) -> SteamEngineConfigEntry:
    """The loaded entry of the PC asked for (the action's field "pc"). Without one: the only PC,
    else the PC without a name, else an error; so automations of one PC keep working when a second
    PC comes. While that PC's entry is not loaded the action fails, it never goes to another PC
    (pick_entry). The services stay registered while an entry reloads."""
    entries: list[SteamEngineConfigEntry] = hass.config_entries.async_entries(DOMAIN, include_ignore=False)
    entry, problem = pick_entry(entries, pc)
    if problem == "not_loaded":
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key=problem)
    if entry is None:
        known = ", ".join(entry_pc_names(e.data).pc_name or "Steam PC" for e in entries)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=problem,
            translation_placeholders={"pc": pc or "", "pcs": known},
        )
    return entry


async def _respond_or_start(
    hass: HomeAssistant,
    entry: SteamEngineConfigEntry,
    call: ServiceCall,
    target: Coroutine[Any, Any, ServiceResponse],
    name: str,
) -> ServiceResponse:
    """With a response the caller waits for the result. Without, the job runs on its own (waking
    the PC can take minutes, and a plugin's own "PC busy" label would block its shutdown); a reload
    cancels it with a log line."""
    if call.return_response:
        return await target
    start_task(hass, entry, target, name)
    return None


async def _pc_wake(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    return await entry.runtime_data.power.async_wake(
        call.data.get("wait_for_entity"),
        call.data.get("wait_for_state"),
        timedelta(minutes=call.data["timeout_minutes"]),
    )


async def _pc_shutdown_when_idle(
    hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall
) -> ServiceResponse:
    target = entry.runtime_data.power.async_shutdown_when_idle(timedelta(hours=call.data["max_wait_hours"]))
    return await _respond_or_start(hass, entry, call, target, SERVICE_PC_SHUTDOWN_WHEN_IDLE)


async def _check_updates(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    return await _respond_or_start(hass, entry, call, entry.runtime_data.updates.async_check(), SERVICE_CHECK_UPDATES)


async def _check_owned(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    return await _respond_or_start(hass, entry, call, entry.runtime_data.owned.async_check(), SERVICE_CHECK_OWNED)


async def _refresh(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    """Everything fresh: the PC's library (if the agent is online), then updates and purchases."""

    async def refresh() -> dict[str, Any]:
        data = entry.runtime_data
        library = await data.updates.async_refresh_library()
        updates = await data.updates.async_check()
        owned = await data.owned.async_check()
        return {
            "library_refreshed": library,
            "games": updates["games"],
            "skipped": updates["skipped"],
            "new_purchases": [g for g in owned["games"] if g["appid"] in owned["new"]],
            "owned_skipped": owned["skipped"],
        }

    return await _respond_or_start(hass, entry, call, refresh(), SERVICE_REFRESH)


def _drive_of(hass: HomeAssistant, entry: SteamEngineConfigEntry, drive: str | None) -> str | None:
    """The drive of an action as the jobs take it, a lower-case letter. A Linux PC has no drive
    letters: its drive is given by the place it is mounted at ("/mnt/games") and looked up in the
    drives the PC reports (space.py)."""
    if not drive or not drive.startswith("/"):
        return drive
    found = drive_id(drive, drives_of(hass, entry_pc_names(entry.data)))
    if not found:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_drive", translation_placeholders={"drive": drive}
        )
    return found


async def _install(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    drive = _drive_of(hass, entry, call.data.get("drive"))
    target = entry.runtime_data.jobs.async_install(parse_appids(call.data["appid"]), drive=drive)
    return await _respond_or_start(hass, entry, call, target, SERVICE_INSTALL)


async def _uninstall(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    target = entry.runtime_data.jobs.async_uninstall(call.data["appid"])
    return await _respond_or_start(hass, entry, call, target, SERVICE_UNINSTALL)


async def _move(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    target = entry.runtime_data.jobs.async_move(call.data["appid"], _drive_of(hass, entry, call.data["drive"]) or "")
    return await _respond_or_start(hass, entry, call, target, SERVICE_MOVE)


def _check_launch(entry: SteamEngineConfigEntry, call: ServiceCall, game: bool = True) -> None:
    """Said here when nobody waits for the answer: the answer of a job running on its own would be lost."""
    reason = entry.runtime_data.launch.blocked(game)
    if reason and not call.return_response:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key=reason)


def _check_tv(entry: SteamEngineConfigEntry, tv: str | None) -> None:
    """Streaming must be switched on, and a TV asked for must be one of the settings page."""
    tvs = entry.runtime_data.tvs
    if not tvs.enabled:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="streaming_off")
    if tv and tv not in tvs.tvs:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="unknown_tv", translation_placeholders={"tv": tv}
        )


async def _launch(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    target = str(call.data.get("target") or TARGET_PC).strip().lower()
    if target != TARGET_PC:
        _check_tv(entry, target)
    _check_launch(entry, call)
    job = entry.runtime_data.launch.async_launch(call.data["appid"], target)
    return await _respond_or_start(hass, entry, call, job, SERVICE_LAUNCH)


async def _stream_start(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    _check_tv(entry, call.data.get("media_player"))
    _check_launch(entry, call, game=False)  # the stream starts while a game runs, without the game
    target = entry.runtime_data.launch.async_stream_start(call.data.get("media_player"), call.data.get("appid"))
    return await _respond_or_start(hass, entry, call, target, SERVICE_STREAM_START)


async def _stream_stop(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    _check_tv(entry, call.data.get("media_player"))
    result = await entry.runtime_data.launch.async_stream_stop(call.data.get("media_player"))
    return result if call.return_response else None


async def _set_auto_update(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    result = await entry.runtime_data.jobs.async_set_auto_update(call.data["appid"], call.data.get("enabled"))
    return result if call.return_response else None


async def _set_muted(hass: HomeAssistant, entry: SteamEngineConfigEntry, call: ServiceCall) -> ServiceResponse:
    result = await entry.runtime_data.jobs.async_set_muted(call.data["appid"], call.data.get("enabled"))
    return result if call.return_response else None


ServiceHandler = Callable[[HomeAssistant, SteamEngineConfigEntry, ServiceCall], Awaitable[ServiceResponse]]

SERVICES: tuple[tuple[str, ServiceHandler, vol.Schema], ...] = (
    (SERVICE_PC_WAKE, _pc_wake, PC_WAKE_SCHEMA),
    (SERVICE_PC_SHUTDOWN_WHEN_IDLE, _pc_shutdown_when_idle, PC_SHUTDOWN_SCHEMA),
    (SERVICE_CHECK_UPDATES, _check_updates, NO_FIELDS_SCHEMA),
    (SERVICE_CHECK_OWNED, _check_owned, NO_FIELDS_SCHEMA),
    (SERVICE_REFRESH, _refresh, NO_FIELDS_SCHEMA),
    (SERVICE_INSTALL, _install, INSTALL_SCHEMA),
    (SERVICE_UNINSTALL, _uninstall, ONE_APPID_SCHEMA),
    (SERVICE_MOVE, _move, MOVE_SCHEMA),
    (SERVICE_LAUNCH, _launch, LAUNCH_SCHEMA),
    (SERVICE_STREAM_START, _stream_start, STREAM_START_SCHEMA),
    (SERVICE_STREAM_STOP, _stream_stop, STREAM_STOP_SCHEMA),
    (SERVICE_SET_AUTO_UPDATE, _set_auto_update, AUTO_UPDATE_SCHEMA),
    (SERVICE_SET_MUTED, _set_muted, AUTO_UPDATE_SCHEMA),
)


@callback
def _register_services(hass: HomeAssistant) -> None:
    """Once in async_setup, so the services are there while the entry reloads; a call without a
    loaded entry fails with a clear message."""

    def bind(handler: ServiceHandler) -> Callable[[ServiceCall], Awaitable[ServiceResponse]]:
        async def call_handler(call: ServiceCall) -> ServiceResponse:
            return await handler(hass, _loaded_entry(hass, call.data.get(ATTR_PC)), call)

        return call_handler

    for name, handler, schema in SERVICES:
        hass.services.async_register(
            DOMAIN, name, bind(handler), schema=schema, supports_response=SupportsResponse.OPTIONAL
        )
