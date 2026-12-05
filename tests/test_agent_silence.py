"""The silent agent (agent_silence.py): one finding for the push (after 10 min) and the hint under
Repairs (after 30 min), also without a "PC reachable" sensor when the agent hangs, and nothing while
Home Assistant's MQTT connection is down."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.steam_engine.const import DOMAIN
from custom_components.steam_engine.push import TAG_AGENT

from .test_jobs_power import (  # noqa: F401 (setup_entry is a fixture)
    AGENT_ONLINE,
    NOTIFY,
    PHONE,
    Setup,
    _pc_on,
    setup_entry,
)

STEAM_RUNNING = "binary_sensor.steam_pc_steam_running"
HINT = "agent_not_running"


def _agent_pushes(calls: list[ServiceCall]) -> list[str]:
    """The pushes with the agent's tag: their message ("clear_notification" when taken away)."""
    return [c.data["message"] for c in calls if c.data.get("data", {}).get("tag") == TAG_AGENT]


async def _at(hass: HomeAssistant, minutes: int) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done()


async def test_hanging_agent_push_then_hint(hass: HomeAssistant, setup_entry: Setup) -> None:
    """No reachable sensor: the agent is connected but its state expired (it hangs). The push comes
    after 10 min, the hint after 30 min; both go when the agent reports again."""
    pushes = async_mock_service(hass, "notify", PHONE)
    _pc_on(hass)
    hass.states.async_set(STEAM_RUNNING, "unavailable")
    await setup_entry(NOTIFY)
    issues = ir.async_get(hass)

    await _at(hass, 9)
    assert _agent_pushes(pushes) == []
    await _at(hass, 11)
    assert len(_agent_pushes(pushes)) == 1
    assert issues.async_get_issue(DOMAIN, HINT) is None
    await _at(hass, 29)
    assert issues.async_get_issue(DOMAIN, HINT) is None
    await _at(hass, 31)
    assert issues.async_get_issue(DOMAIN, HINT) is not None
    assert len(_agent_pushes(pushes)) == 1  # once only

    hass.states.async_set(STEAM_RUNNING, "on")
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, HINT) is None
    assert _agent_pushes(pushes)[-1] == "clear_notification"


async def test_mqtt_down_says_nothing(hass: HomeAssistant, setup_entry: Setup) -> None:
    """HA's MQTT connection is down (agent_online unavailable): nothing is known about the agent,
    so neither push nor hint, however long it lasts."""
    pushes = async_mock_service(hass, "notify", PHONE)
    _pc_on(hass)
    await setup_entry(NOTIFY)
    hass.states.async_set(AGENT_ONLINE, "unavailable")
    hass.states.async_set(STEAM_RUNNING, "unavailable")
    await hass.async_block_till_done()

    await _at(hass, 60)
    assert _agent_pushes(pushes) == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, HINT) is None


async def test_back_before_the_wait_no_push(hass: HomeAssistant, setup_entry: Setup) -> None:
    """The agent hangs for a few minutes only: no push, no hint, and no push taken away either."""
    pushes = async_mock_service(hass, "notify", PHONE)
    _pc_on(hass)
    hass.states.async_set(STEAM_RUNNING, "unavailable")
    await setup_entry(NOTIFY)
    await _at(hass, 5)
    hass.states.async_set(STEAM_RUNNING, "off")
    await hass.async_block_till_done()

    await _at(hass, 40)
    assert _agent_pushes(pushes) == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, HINT) is None
