"""Hints under Settings > Repairs for problems the user has to fix. Each one goes away by itself
once its cause is gone.

- agent_missing: the agent's entities are not there (PC side not set up yet); the integration
  reloads by itself once the agent creates them
- api_key_invalid, profile_private: the owned games check (steam_owned.py) gets no games
- steam_not_logged_on: a game of a job failed because the Steam client did not sign in; gone after a
  game is installed or a job ends well
- agent_not_running: the PC is on, but the agent has been silent for AGENT_DOWN_AFTER (agent_silence.py)
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event

from . import protocol
from .const import DOMAIN
from .parts import Part
from .pc import UNNAMED, UNNAMED_PC, PcNames
from .push import several_pcs

if TYPE_CHECKING:
    from .agent_entities import AgentEntities
    from .agent_silence import AgentSilence

ISSUE_AGENT_MISSING = "agent_missing"
ISSUE_API_KEY = "api_key_invalid"
ISSUE_PRIVATE = "profile_private"
ISSUE_STEAM_LOGON = "steam_not_logged_on"
ISSUE_AGENT_DOWN = "agent_not_running"
ISSUES = (ISSUE_AGENT_MISSING, ISSUE_API_KEY, ISSUE_PRIVATE, ISSUE_STEAM_LOGON, ISSUE_AGENT_DOWN)

AGENT_DOWN_AFTER = timedelta(minutes=30)
JOB_OK = (protocol.DONE, protocol.INSTALLED)


@callback
def set_issue(
    hass: HomeAssistant,
    issue_id: str,
    active: bool,
    placeholders: dict[str, str] | None = None,
    names: PcNames = UNNAMED,
) -> None:
    """Show or remove a hint (issue_id: one of ISSUES, its translation key), one per PC. While
    there is more than one PC its title starts with the PC's name ({pc}), as push titles do."""
    if active:
        pc = f"{names.pc_name or UNNAMED_PC}: " if several_pcs(hass) else ""
        ir.async_create_issue(
            hass,
            DOMAIN,
            names.issue_id(issue_id),
            is_fixable=False,
            # The others are found again after a restart; a failed job is not
            is_persistent=issue_id == ISSUE_STEAM_LOGON,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue_id,
            translation_placeholders={**(placeholders or {}), "pc": pc},
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, names.issue_id(issue_id))


@callback
def delete_all(hass: HomeAssistant, names: PcNames = UNNAMED) -> None:
    for issue_id in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, names.issue_id(issue_id))


class SteamEngineIssues(Part):
    """Watches the job results and whether the agent runs while the PC is on."""

    def __init__(
        self, hass: HomeAssistant, agent: AgentEntities, silence: AgentSilence, names: PcNames = UNNAMED
    ) -> None:
        super().__init__(hass)
        self.names = names
        self.agent = agent
        self.silence = silence

    @callback
    def async_start(self) -> None:
        self._unsubs.append(async_track_state_change_event(self.hass, [self.agent.install_status], self._on_job))
        self._unsubs.append(self.silence.async_watch(AGENT_DOWN_AFTER, self._on_agent_silent))

    @callback
    def _on_agent_silent(self, silent: bool) -> None:
        minutes = str(int(AGENT_DOWN_AFTER.total_seconds() // 60))
        set_issue(self.hass, ISSUE_AGENT_DOWN, silent, {"minutes": minutes}, self.names)

    @callback
    def _on_job(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None:
            return
        if new.state in JOB_OK:
            set_issue(self.hass, ISSUE_STEAM_LOGON, False, names=self.names)
        elif new.state == protocol.ERROR and new.attributes.get("reason_code") == protocol.CODE_NOT_LOGGED_ON:
            set_issue(self.hass, ISSUE_STEAM_LOGON, True, names=self.names)
