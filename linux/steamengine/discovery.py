"""The entities the agent announces to Home Assistant by MQTT discovery.

The same configs as the Windows agent sends (Get-SteamEngineDiscovery in windows/common/mqtt_publish.ps1,
see "Entities by MQTT discovery" in PROTOCOL.md): the integration finds the agent's entities by
their unique IDs, so these must not differ between the two.
"""

from __future__ import annotations

from typing import Any

from .config import Names

# HA marks the state sensors unavailable when the agent is silent this long (it sends every 5 min);
# telemetry comes every round, hence the short time
EXPIRE_SEC = 900
TELEMETRY_EXPIRE_SEC = 90


def _device(names: Names) -> dict[str, Any]:
    return {"identifiers": [names.device_id], "name": names.device_name, "manufacturer": "Steam Engine"}


def _entry(names: Names, component: str, key: str, name: str, config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    uid = names.unique_id(key)
    full = {"name": name, "unique_id": uid, "default_entity_id": f"{component}.{names.entity_prefix}{key}", **config}
    return f"homeassistant/{component}/{uid}/config", full


def entities(names: Names) -> list[tuple[str, dict[str, Any]]]:
    """The discovery of the agent's own entities: (topic, config) each."""
    device = _device(names)
    out: list[tuple[str, dict[str, Any]]] = []
    # key: the state field, also the end of the entity ID (binary_sensor.steam_pc_<key>)
    for key, name, icon, attrs in (
        ("steam_downloading", "Steam downloading", "mdi:download", '{{ {"appids": value_json.downloading_appids, "moving": value_json.steam_moving | default(\'OFF\')} | tojson }}'),
        ("steam_running", "Steam running", "mdi:steam", None),
        ("game_running", "Game running", "mdi:gamepad-variant", '{{ {"appid": value_json.game_appid} | tojson }}'),
    ):
        config: dict[str, Any] = {
            "state_topic": names.agent_state,
            "value_template": "{{ value_json." + key + " }}",
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "running",
            "icon": icon,
            "expire_after": EXPIRE_SEC,
            "device": device,
        }
        if attrs:
            config["json_attributes_topic"] = names.agent_state
            config["json_attributes_template"] = attrs
        out.append(_entry(names, "binary_sensor", key, name, config))
    # Free space: the state is the largest value of the drives with a library, the drives to install
    # to are an attribute. It does not expire: while the PC is off it keeps the last known values
    out.append(
        _entry(
            names,
            "sensor",
            "library_free",
            "Steam library free space",
            {
                "state_topic": names.agent_state,
                "value_template": "{{ value_json.free_gb }}",
                "unit_of_measurement": "GB",
                "device_class": "data_size",
                "state_class": "measurement",
                "icon": "mdi:harddisk",
                "json_attributes_topic": names.agent_state,
                "json_attributes_template": '{{ {"drives": value_json.drives, "space_reserve": value_json.space_reserve} | tojson }}',
                "device": device,
            },
        )
    )
    out.append(
        _entry(
            names,
            "sensor",
            "last_input",
            "Last input",
            {
                "state_topic": names.agent_telemetry,
                "value_template": "{{ value_json.last_input }}",
                "device_class": "timestamp",
                "icon": "mdi:clock-time-three-outline",
                "expire_after": TELEMETRY_EXPIRE_SEC,
                "device": device,
            },
        )
    )
    # A rate that could not be measured shows as 0: the integration takes a known value of this
    # sensor as a sign of life of the agent
    out.append(
        _entry(
            names,
            "sensor",
            "network",
            "Network throughput",
            {
                "state_topic": names.agent_telemetry,
                "value_template": "{{ value_json.network_bytes_s if value_json.network_bytes_s is not none else 0 }}",
                "unit_of_measurement": "B/s",
                "device_class": "data_rate",
                "icon": "mdi:lan-connect",
                "json_attributes_topic": names.agent_telemetry,
                "json_attributes_template": '{{ {"adapter": value_json.network_adapter} | tojson }}',
                "expire_after": TELEMETRY_EXPIRE_SEC,
                "device": device,
            },
        )
    )
    # Library and history from the report (retained), which only sends the states
    out.append(
        _entry(
            names,
            "sensor",
            "library",
            "Steam library",
            {
                "state_topic": names.library,
                "value_template": "{{ value_json.count }}",
                "unit_of_measurement": "games",
                "icon": "mdi:steam",
                "json_attributes_topic": names.library,
                "json_attributes_template": '{{ {"count": value_json.count, "games": value_json.games} | tojson }}',
                "device": device,
            },
        )
    )
    out.append(
        _entry(
            names,
            "sensor",
            "history",
            "Update history",
            {
                "state_topic": names.history,
                "value_template": "{{ value_json.latest }}",
                "device_class": "timestamp",
                "icon": "mdi:history",
                "json_attributes_topic": names.history,
                "json_attributes_template": '{{ {"total": value_json.total, "entries": value_json.entries} | tojson }}',
                "device": device,
            },
        )
    )
    # Job state from the install job and the report
    out.append(
        _entry(
            names,
            "sensor",
            "install_status",
            "Steam job",
            {
                "state_topic": names.job,
                "value_template": "{{ value_json.state }}",
                "json_attributes_topic": names.job,
                "icon": "mdi:tray-arrow-down",
                "device": device,
            },
        )
    )
    # PC buttons, available while the agent is online (key: the command)
    for key, name, icon in (
        ("shutdown", "Shut down PC", "mdi:power"),
        ("restart", "Restart PC", "mdi:restart"),
        ("lock", "Lock PC", "mdi:lock"),
        ("close_games", "Close games", "mdi:close-box-multiple"),
    ):
        out.append(
            _entry(
                names,
                "button",
                key,
                name,
                {
                    "command_topic": names.agent_command,
                    "payload_press": key,
                    "availability_topic": names.agent_status,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "icon": icon,
                    "device": device,
                },
            )
        )
    # Agent reachable: online on connect, offline by the last will (PC off, agent crashed)
    out.append(
        _entry(
            names,
            "binary_sensor",
            "agent_online",
            "Agent online",
            {
                "state_topic": names.agent_status,
                "payload_on": "online",
                "payload_off": "offline",
                "device_class": "connectivity",
                "icon": "mdi:lan-connect",
                "device": device,
            },
        )
    )
    return out


def plugin_topic(names: Names, kind: str, name: str) -> str:
    """The discovery topic of a plugin entity: kind 'command' (button "Run <name>") or 'busy'
    (binary sensor "Busy <name>"). The name in lower case, as the agent announces it."""
    n = name.lower()
    if kind == "command":
        return f"homeassistant/button/{names.unique_id('run_' + n)}/config"
    return f"homeassistant/binary_sensor/{names.unique_id('busy_' + n)}/config"


def plugin_entities(names: Names, commands: list[str], busy: list[str]) -> list[tuple[str, dict[str, Any]]]:
    device = _device(names)
    out: list[tuple[str, dict[str, Any]]] = []
    for name in commands:
        n = name.lower()
        out.append(
            (
                plugin_topic(names, "command", n),
                {
                    "name": "Run " + n,
                    "unique_id": names.unique_id("run_" + n),
                    "default_entity_id": f"button.{names.entity_prefix}run_{n}",
                    "command_topic": names.agent_command,
                    "payload_press": "run:" + n,
                    "availability_topic": names.agent_status,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "icon": "mdi:play-box-outline",
                    "device": device,
                },
            )
        )
    for name in busy:
        n = name.lower()
        out.append(
            (
                plugin_topic(names, "busy", n),
                {
                    "name": "Busy " + n,
                    "unique_id": names.unique_id("busy_" + n),
                    "default_entity_id": f"binary_sensor.{names.entity_prefix}busy_{n}",
                    "state_topic": names.agent_state,
                    "value_template": "{{ value_json.busy." + n + ' | default("OFF") }}',
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "running",
                    "icon": "mdi:progress-wrench",
                    "expire_after": EXPIRE_SEC,
                    "device": device,
                },
            )
        )
    return out


def stream_topic(names: Names) -> str:
    """The discovery topic of the binary sensor "Streaming", announced only while the agent knows a
    streaming host (stream.find_host)."""
    return f"homeassistant/binary_sensor/{names.unique_id('streaming')}/config"


def stream_entity(names: Names) -> tuple[str, dict[str, Any]]:
    """The binary sensor "Streaming": on while at least one client is connected to the host,
    attributes clients, host and host_id."""
    return _entry(
        names,
        "binary_sensor",
        "streaming",
        "Streaming",
        {
            "state_topic": names.agent_state,
            "value_template": '{{ "ON" if (value_json.stream_clients | default(0) | int(0)) > 0 else "OFF" }}',
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "running",
            "icon": "mdi:monitor-share",
            "json_attributes_topic": names.agent_state,
            "json_attributes_template": '{{ {"clients": value_json.stream_clients | default(0), "host": value_json.stream_host | default(none), "host_id": value_json.stream_host_id | default(none)} | tojson }}',
            "expire_after": EXPIRE_SEC,
            # Unavailable once the agent is gone (last will): a PC shut down during a stream leaves
            # stream_clients > 0 in the retained state, which must not count as a connected stream
            "availability_topic": names.agent_status,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": _device(names),
        },
    )
