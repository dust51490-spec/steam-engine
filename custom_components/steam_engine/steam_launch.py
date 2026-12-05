"""Game starts and streams: a game started on the PC (async_launch), a stream to a TV with or without a
game (async_stream_start, stream_tv.py), the end of a stream (async_stream_stop), and the note for
the lock script that lets a woken PC start a game without the lock at logon (launch_pending_topic).

It wakes the PC and pushes a failure through the jobs part (steam_jobs.py: agent_ready, push_failed,
try_publish), whose Steam jobs it never touches. A start is refused while a game runs or a game is
being moved (blocked: the same check for the actions, the buttons and again after a wait).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import protocol
from .agent_entities import async_send_agent_command
from .const import (
    CONF_LAUNCH_UNLOCKED,
    CONF_LAUNCH_WAITS,
    CONF_STREAMING_ENABLED,
    CONF_WAIT_MINUTES,
    LAUNCH_PENDING_VALID,
    SECTION_PC,
    SECTION_STREAMING,
    STOP_SHUTDOWN,
    STOP_TV,
    lock_wait,
)
from .parts import Part, start_task, wait_until
from .push import TAG_LAUNCH, TAG_STREAM
from .steam_jobs import SteamJobs
from .stream import REPORT_WAIT
from .stream_tv import TARGET_PC

_LOGGER = logging.getLogger(__name__)

# A clear of the launch note the broker did not take is sent again after this time
LAUNCH_NOTE_RETRY = timedelta(minutes=1)
# The app ID of the note for the lock script when a stream starts without a game
NO_GAME = "0"
# After "End stream" the PC is shut down once it is free (games closed, the stream's grace over);
# not later than this, so a game that does not close keeps it on (auto off decides then)
STREAM_STOP_WAIT = timedelta(minutes=10)


class SteamLaunch(Part):
    """Starts games and streams on the PC, waking it when needed."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, options: dict[str, dict], jobs: SteamJobs) -> None:
        super().__init__(hass)
        self._entry = entry
        self.jobs = jobs
        self.names = jobs.names
        self.power = jobs.power
        self.move = jobs.move
        self.tvs = jobs.tvs
        self.tx = jobs.tx
        # Start a game on a switched-off PC without the lock at logon (see async_launch)
        self.launch_unlocked = bool(options[SECTION_PC][CONF_LAUNCH_UNLOCKED])
        # How long the lock script looks for that note (sent to the PC in async_start)
        self.lock_wait = lock_wait(options[SECTION_PC])
        # How long a start waits for a stream; a start that has to wake the PC waits only with the
        # option launch_waits (stream_wait None: it starts at once)
        streaming = options[SECTION_STREAMING]
        self.stream_timeout = timedelta(minutes=int(streaming[CONF_WAIT_MINUTES]))
        self.stream_wait: timedelta | None = (
            self.stream_timeout if streaming[CONF_STREAMING_ENABLED] and streaming[CONF_LAUNCH_WAITS] else None
        )
        self.launch_wait = ""  # the game whose start waits for a stream right now (for the card)
        self._stream_starting = False  # a stream start runs (async_stream_start)
        self._note_timer: CALLBACK_TYPE | None = None
        self._note_until: datetime | None = None  # end of a note that may still be on the broker

    @callback
    def async_start(self) -> None:
        self._unsubs.append(self._cancel_note_timer)
        # A note for the lock script left by an earlier run (restart or reload during a game start,
        # or the option switched off since): nothing of this run set it
        start_task(self.hass, self._entry, self._clear_launch_note(at_start=True), "launch note")
        start_task(self.hass, self._entry, self._send_agent_config(), "agent config")

    def blocked(self, game: bool = True) -> str:
        """Why a start cannot go out now: game_running (only for a game) or moving (Steam is closed
        for a moment during a move); "" when it can."""
        if game and self.jobs.game_running():
            return "game_running"
        if self.move.active:
            return "moving"
        return ""

    async def _send_launch(self, appid: str, where: str) -> str:
        """Start a game, checked again first (a wait may have taken minutes); "" when it went out,
        else the reason."""
        reason = self.blocked()
        if reason:
            return reason
        if not await self.jobs.try_publish(f"launch:{appid}"):
            return "publish_failed"
        _LOGGER.info("Game %s started %s", appid, where)
        return ""

    async def async_launch(self, appid: str, target: str | None = None) -> dict[str, Any]:
        """Start a game on the PC (steam://rungameid through the agent), waking the PC first. Steam
        starts itself if it does not run yet. Not while a game runs.

        With the option "start games without the lock" a PC that has to be woken for it gets a note
        first (launch_pending_topic, retained): the lock script reads it at logon and leaves the lock
        out once. The note goes again once the command was sent, when the agent does not come, and
        after LAUNCH_PENDING_VALID at the latest. A PC that is on never gets it.

        With the option "game start waits for the stream" (streaming switched on) a start that has
        to wake the PC sends the command only once a stream is connected and SETTLE old (stream.py),
        within wait_minutes; without one in time nothing starts (stream_not_connected, a push). An
        unload during the wait ends it quietly (cancelled). Without any stream detection, with the PC
        already on, or with the target "pc" chosen (play on the PC itself), it starts as usual.

        With a TV as target (steam_engine.launch with target, the card) the game starts in a stream to
        that TV (async_stream_start). Without a target, or with "pc", no stream is started."""
        appid = str(appid).strip()
        if not protocol.valid_appid(appid):
            return {"sent": False, "reason": "invalid_appid"}
        reason = self.blocked()
        if reason:
            return {"sent": False, "reason": reason}
        if target and target != TARGET_PC:
            return await self.async_stream_start(target, appid)
        noted = woken = False

        async def before_wake() -> None:
            nonlocal noted, woken
            woken = True
            if self.launch_unlocked and not noted:
                noted = await self._set_launch_note(appid)

        try:
            if not await self.jobs.agent_ready(
                "launch_failed_title", TAG_LAUNCH, "mdi:gamepad-variant-outline", before_wake
            ):
                return {"sent": False, "reason": "agent_offline"}
            if woken and target != TARGET_PC and self.stream_wait is not None and self.power.stream.detects:
                settled = await self._wait_for_stream(appid, self.stream_wait)
                if self.power.stream.stopped:
                    # Unloaded during the wait (a reload): the stream is no longer seen, end quietly
                    return {"sent": False, "reason": "cancelled"}
                if not settled:
                    self.jobs.push_failed(
                        "launch_failed_title",
                        self.tx("stream_not_connected"),
                        TAG_LAUNCH,
                        "mdi:gamepad-variant-outline",
                    )
                    return {"sent": False, "reason": "stream_not_connected"}
            reason = await self._send_launch(appid, "on the PC")
            return {"sent": False, "reason": reason} if reason else {"sent": True}
        finally:
            if noted:
                await self._clear_launch_note()

    async def _wait_for_stream(
        self, appid: str, timeout: timedelta, cancelled: Callable[[], bool] = lambda: False
    ) -> bool:
        """Wait until a stream is connected, and settled for a game; the card shows the wait of a
        game (launch_wait). True at once after an unload (stream.stopped) or when cancelled."""
        stream = self.power.stream
        if not appid:
            return await wait_until(lambda: stream.stopped or cancelled() or stream.connected, timeout)
        self.launch_wait = appid
        self._notify_listeners()
        try:
            return await wait_until(lambda: stream.stopped or cancelled() or stream.settled(), timeout)
        finally:
            if self.launch_wait == appid:
                self.launch_wait = ""
                self._notify_listeners()

    async def async_stream_start(self, media_player: str | None = None, appid: str | None = None) -> dict[str, Any]:
        """Start a stream to a TV (the one asked for, else the one chosen in stream_on; none without
        TVs) and, with appid, the game in it. Answer: connected (a stream is connected), with appid
        sent (the game was started), and reason when something did not happen.

        A game goes into a stream that is connected already once that is SETTLE old. Otherwise the
        TV is switched on (stream_tv.py) while the PC is woken if it is off: with the note for the
        lock script whatever the option launch_unlocked says, as the stream was asked for and a locked
        PC cannot open Big Picture in it, and with the wake flag (pc_power.py). Once the agent and the
        TV are ready (a push when the TV does not come, the rest goes on) and the agent has reported its
        streaming host (stream.py, REPORT_WAIT) the start action runs, then
        it waits up to wait_minutes for the stream (a push when none comes) and starts the game;
        without a stream nothing starts. Without any stream detection it does not wait: a game
        starts at once (Steam Link and others show it in the stream), without one the answer is
        no_stream_detection. A move stops it (Steam is closed for a moment). While a game runs the
        stream still starts, without the game (game_running). One start at a time (stream_starting);
        a stop meanwhile (stream_tv.py) ends it quietly (cancelled)."""
        game = str(appid).strip() if appid is not None else ""
        stream = self.power.stream

        def answer(reason: str = "", sent: bool = False) -> dict[str, Any]:
            result: dict[str, Any] = {"connected": stream.connected}
            if appid is not None:
                result["sent"] = sent
            if reason:
                result["reason"] = reason
            return result

        if appid is not None and not protocol.valid_appid(game):
            return answer("invalid_appid")
        if self.blocked(game=False):
            return answer("moving")
        if self._stream_starting:
            return answer("stream_starting")
        # The stream starts anyway; the game that runs shows in it
        skipped = self.blocked() if game else ""  # game_running: moving was checked above
        if skipped:
            game = ""
        tv = media_player or self.tvs.stream_on
        stops = self.tvs.stops

        def stopped() -> bool:
            return self.tvs.stops != stops

        title, tag, icon = (
            ("launch_failed_title", TAG_LAUNCH, "mdi:gamepad-variant-outline")
            if game
            else ("stream_failed_title", TAG_STREAM, "mdi:television-off")
        )
        noted = False

        async def before_wake() -> None:
            nonlocal noted
            if not noted:
                noted = await self._set_launch_note(game or NO_GAME)

        tv_on: asyncio.Task[bool] | None = None
        self._stream_starting = True
        try:
            if not (game and stream.connected):
                if tv:
                    tv_on = asyncio.create_task(self.tvs.async_turn_on(tv))
                # No pause after the wake: the start action runs as soon as the agent is there
                if not stream.connected and not await self.jobs.agent_ready(title, tag, icon, before_wake, settle=False):
                    return answer("agent_offline")
                tv_ready = tv_on is None or await tv_on
                if stopped():
                    return answer("cancelled")
                if not tv_ready:
                    self.jobs.push_failed(
                        "stream_tv_title",
                        self.tx("stream_tv_unavailable", tv=self.tvs.name(tv)),
                        TAG_STREAM,
                        "mdi:television-off",
                    )
                if self.tvs.start_action:
                    # The streaming host's ID comes with the agent's first state, just after it is online
                    await wait_until(lambda: stream.reported() or stream.stopped or stopped(), REPORT_WAIT)
                    if stream.stopped or stopped():
                        return answer("cancelled")
                    await self.tvs.async_run(self.tvs.start_action, tv, game)
            if not stream.detects:
                if not game:
                    return answer(skipped or "no_stream_detection")
            else:
                connected = await self._wait_for_stream(game, self.stream_timeout, stopped)
                if stream.stopped or stopped():
                    return answer("cancelled")  # unloaded (a reload) or stopped during the wait
                if not connected:
                    self.jobs.push_failed(title, self.tx("stream_not_connected"), tag, icon)
                    return answer("stream_not_connected")
            if not game:
                _LOGGER.info("Stream connected (%s)", tv or "no TV")
                return answer(skipped)
            reason = await self._send_launch(game, f"in the stream ({tv or 'no TV'})")
            return answer(reason) if reason else answer(sent=True)
        finally:
            self._stream_starting = False
            if tv_on is not None and not tv_on.done():
                tv_on.cancel()
            if noted:
                await self._clear_launch_note()

    async def async_stream_stop(self, media_player: str | None = None) -> dict[str, Any]:
        """The button "End stream" and the action stream_stop: the stop action, else the TV off
        (stream_tv.py), then by the option stop_mode: close_game and shutdown close the running games,
        shutdown also shuts the PC down when an automation woke it (the wake flag, as auto off). That
        runs in the background through pc_power's shutdown when idle with all its checks (Steam,
        plugins, someone at the PC, the stream's grace) and ends without a shutdown when a stream
        connects again. A stream that ends by itself never comes here. Nothing stopped (no_tv): no game
        is closed and the PC stays on, the stream may still run. Answer: as stream_tv, plus closing
        (the games are being closed) and shutdown (the PC goes off once it is free)."""
        result = await self.tvs.async_stop_stream(media_player)
        mode = self.tvs.stop_mode
        if not result.get("stopped") or mode == STOP_TV or not self.power.presence.on:
            return result
        if self.jobs.game_running():
            try:
                await async_send_agent_command(self.hass, "close_games", self.names)
            except Exception:  # noqa: BLE001 - the PC stays on, as with mode tv
                _LOGGER.warning("Stream stop: could not send close_games", exc_info=True)
                return result
            result["closing"] = True
        if mode == STOP_SHUTDOWN and self.power.woken():
            start_task(self.hass, self._entry, self._shutdown_after_stream(dt_util.utcnow()), "stream stop")
            result["shutdown"] = True
        return result

    async def _shutdown_after_stream(self, since: datetime) -> None:
        stream = self.power.stream

        def reconnected() -> bool:
            # A stream that connected after the stop: someone plays on (connected_since None is from
            # before the start of the integration)
            return stream.connected and stream.connected_since is not None and stream.connected_since > since

        result = await self.power.async_shutdown_when_idle(STREAM_STOP_WAIT, reconnected)
        _LOGGER.info("Stream stop: %s", result)

    async def _send_agent_config(self) -> None:
        """The PC's settings from the options, retained on agent/config: the agent gets them at its
        next connect and keeps lock_wait for the lock script, which runs before the network is up."""
        payload = json.dumps({"lock_wait": self.lock_wait})
        try:
            await self.hass.services.async_call(
                "mqtt",
                "publish",
                {"topic": self.names.agent_config_topic, "payload": payload, "qos": 1, "retain": True},
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - the PC keeps the value it has (or 5 s)
            _LOGGER.warning("Could not send %s to %s", payload, self.names.agent_config_topic, exc_info=True)

    async def _publish_launch_note(self, payload: str) -> bool:
        try:
            await self.hass.services.async_call(
                "mqtt",
                "publish",
                {"topic": self.names.launch_pending_topic, "payload": payload, "qos": 1, "retain": True},
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - without the note the PC locks as usual
            _LOGGER.warning(
                "Could not send %s to %s", payload or "an empty note", self.names.launch_pending_topic, exc_info=True
            )
            return False
        return True

    async def _set_launch_note(self, appid: str) -> bool:
        """Leave the note for the lock script, valid for LAUNCH_PENDING_VALID; a timer clears it then."""
        until_time = dt_util.utcnow() + LAUNCH_PENDING_VALID
        until = until_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not await self._publish_launch_note(json.dumps({"appid": appid, "until": until})):
            return False
        self._note_until = until_time
        self._cancel_note_timer()
        self._note_timer = async_call_later(self.hass, LAUNCH_PENDING_VALID, self._on_note_timer)
        _LOGGER.info("Game %s: the PC is woken and not locked at logon (valid until %s)", appid, until)
        return True

    async def _clear_launch_note(self, at_start: bool = False) -> None:
        """Clear the note (empty retained message). At the start only when MQTT is set up: there is
        no note to clear otherwise, and a missing MQTT is not worth a warning there. A clear the
        broker did not take is tried again every LAUNCH_NOTE_RETRY while the note may still be valid
        (the lock script ignores it after its "until"; one an earlier run left is valid for
        LAUNCH_PENDING_VALID from now at the most)."""
        self._cancel_note_timer()
        if at_start:
            if not self.hass.services.has_service("mqtt", "publish"):
                return
            self._note_until = dt_util.utcnow() + LAUNCH_PENDING_VALID
        if await self._publish_launch_note(""):
            self._note_until = None
            return
        # Not when a new note was set meanwhile: it has its own timer
        if self._note_timer is None and self._note_until is not None and dt_util.utcnow() < self._note_until:
            self._note_timer = async_call_later(self.hass, LAUNCH_NOTE_RETRY, self._on_note_timer)

    @callback
    def _cancel_note_timer(self) -> None:
        if self._note_timer is not None:
            self._note_timer()
            self._note_timer = None

    @callback
    def _on_note_timer(self, _now: datetime) -> None:
        self._note_timer = None
        start_task(self.hass, self._entry, self._clear_launch_note(), "launch note")
