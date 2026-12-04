"""Constants for the Steam Engine integration."""

from __future__ import annotations

from datetime import timedelta

from .pc import UNNAMED

DOMAIN = "steam_engine"

# Entity IDs this integration creates its entities with (of the unnamed PC, pc.py). An entity that
# already exists keeps the entity ID it has in the registry (e.g. renamed by the user), so the logic
# looks its own entities up by unique ID (own_entities.py). The agent's entities are found by unique
# ID too (agent_entities.py).
ENTITY_PC = UNNAMED.own_entity_id("switch", "pc")
ENTITY_PC_STATE = UNNAMED.own_entity_id("sensor", "pc_state")
ENTITY_AUTO_OFF_ENABLED = UNNAMED.own_entity_id("switch", "auto_off")
ENTITY_WOKEN_BY_AUTOMATION = UNNAMED.own_entity_id("switch", "woken_by_automation")
ENTITY_AUTO_INSTALL_PURCHASES = UNNAMED.own_entity_id("switch", "install_new_purchases")
SAFE_SENSOR_ENTITY_ID = UNNAMED.own_entity_id("binary_sensor", "safe_to_shut_down")
ENTITY_STEAM_BUSY = UNNAMED.own_entity_id("binary_sensor", "steam_busy")
ENTITY_PLUGIN_BUSY = UNNAMED.own_entity_id("binary_sensor", "busy_by_plugin")
UPDATES_SENSOR_ENTITY_ID = UNNAMED.own_entity_id("sensor", "updates")
LAST_ANSWER_SENSOR_ENTITY_ID = UNNAMED.own_entity_id("sensor", "last_answer")
QUERY_SENSOR_ENTITY_ID = UNNAMED.own_entity_id("sensor", "query")
NOT_INSTALLED_SENSOR_ENTITY_ID = UNNAMED.own_entity_id("sensor", "not_installed")
ENTITY_DOWNLOAD_PROGRESS = UNNAMED.own_entity_id("sensor", "download_progress")
ENTITY_CURRENT_GAME = UNNAMED.own_entity_id("sensor", "current_game")
ENTITY_GAME_TO_INSTALL = UNNAMED.own_entity_id("select", "game_to_install")
ENTITY_INSTALLED_GAME = UNNAMED.own_entity_id("select", "installed_game")
ENTITY_INSTALL_GAME = UNNAMED.own_entity_id("button", "install_game")
ENTITY_UNINSTALL_GAME = UNNAMED.own_entity_id("button", "uninstall_game")
ENTITY_LAUNCH_GAME = UNNAMED.own_entity_id("button", "launch_game")
ENTITY_AUTO_UPDATE_PICKED = UNNAMED.own_entity_id("switch", "auto_update_picked_game")
ENTITY_STREAM_START = UNNAMED.own_entity_id("button", "stream_start")
ENTITY_STREAM_STOP = UNNAMED.own_entity_id("button", "stream_stop")
ENTITY_STREAM_ON = UNNAMED.own_entity_id("select", "stream_on")
ENTITY_PLAY_ON = UNNAMED.own_entity_id("select", "play_on")
# Keys of the entities: unique ID "<entry ID>_<key>" (unique_id()) and translation key
KEY_PC = "pc"
KEY_PC_STATE = "pc_state"
KEY_AUTO_OFF_ENABLED = "auto_off_enabled"
KEY_WOKEN_BY_AUTOMATION = "woken_by_automation"
KEY_AUTO_INSTALL_PURCHASES = "auto_install_purchases"
KEY_AUTO_UPDATE_PICKED = "auto_update_picked_game"
KEY_SAFE_TO_SHUT_DOWN = "safe_to_shut_down"
KEY_STEAM_BUSY = "steam_busy"
KEY_PLUGIN_BUSY = "plugin_busy"
KEY_UPDATES = "updates"
KEY_LAST_ANSWER = "last_answer"
KEY_QUERY = "query"
KEY_NOT_INSTALLED = "not_installed"
KEY_DOWNLOAD_PROGRESS = "download_progress"
KEY_CURRENT_GAME = "current_game"
KEY_GAME_TO_INSTALL = "game_to_install"
KEY_INSTALLED_GAME = "installed_game"
KEY_INSTALL_GAME = "install_game"
KEY_UNINSTALL_GAME = "uninstall_game"
KEY_LAUNCH_GAME = "launch_game"
KEY_STREAM_START = "stream_start"
KEY_STREAM_STOP = "stream_stop"
KEY_STREAM_ON = "stream_on"
KEY_PLAY_ON = "play_on"
# The stream entities exist only with streaming switched on and at least one TV (stream_tv.py);
# otherwise these unique IDs are removed from the registry
STREAM_ENTITY_KEYS = {
    KEY_STREAM_START: "button",
    KEY_STREAM_STOP: "button",
    KEY_STREAM_ON: "select",
    KEY_PLAY_ON: "select",
}


def unique_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_{key}"


# The agent's MQTT device "Steam PC" (identifiers in steam-agent.ps1), parent of the device "Steam Engine"
AGENT_DEVICE = UNNAMED.agent_device

# Label that plugins give their entities while they need the PC: "PC busy" (label ID pc_busy)
LABEL_PC_BUSY = UNNAMED.busy_label
# Buttons of the PC pushes (mobile_app_notification_action)
ACTION_PC_SHUTDOWN = UNNAMED.action("STEAM_ENGINE_PC_SHUTDOWN")
ACTION_AUTO_OFF_ON = UNNAMED.action("STEAM_ENGINE_AUTO_OFF_ON")

# Steam jobs and the integration's store
STORAGE_KEY = UNNAMED.store_key
STORAGE_VERSION = 1
AGENT_COMMAND_TOPIC = UNNAMED.agent_command_topic
UNINSTALL_RESULT_TOPIC = UNNAMED.uninstall_result_topic
# Progress and result of moving a game to another drive (move.ps1; end states retained, steam_move.py)
MOVE_TOPIC = UNNAMED.move_topic
# Installed depots per game with their manifest IDs (report.ps1, retained): {"<appid>": {"<depot>": "<id>"}}.
# Not in the library sensor, so its attributes stay small for the recorder.
DEPOTS_TOPIC = UNNAMED.depots_topic
# The installed games (report.ps1, retained); the agent's library sensor reads it
LIBRARY_TOPIC = UNNAMED.library_topic
# Note for the lock script on the PC (retained, QoS 1): a game start from Home Assistant woke the PC,
# so the lock at logon is left out once. {"appid": "<appid>", "until": "<UTC ISO 8601>"}; empty clears.
LAUNCH_PENDING_TOPIC = UNNAMED.launch_pending_topic
AGENT_CONFIG_TOPIC = UNNAMED.agent_config_topic
# How long the note is valid (its "until"); the integration clears it after this time at the latest
LAUNCH_PENDING_VALID = timedelta(minutes=10)
# A second uninstall of the same game within this time is ignored (the list in the dashboard lags behind);
# the same for a second move of a game
UNINSTALL_GUARD = timedelta(minutes=2)
# A Steam job without progress this long no longer keeps the PC on (and the stall push says so)
BUSY_STALL_LIMIT = timedelta(hours=6)

# Options. Sections group the settings page; values inside are stored per section.
SECTION_NOTIFY = "notify"
CONF_NOTIFY_SERVICE = "notify_service"  # empty: no pushes at all
CONF_LINK = "link"
CONF_PUSH_KINDS = "push_kinds"  # the kinds of pushes that are sent (push.py)
CONF_QUIET_AUTO_UPDATES = "quiet_auto_updates"  # jobs of automatic updates only push on a failure
# The value of "no pushes" in the form (stored as an empty service)
NOTIFY_NONE = "none"
# Kinds of pushes, in the order of the settings page. Pushes that answer a button of a push are sent
# whatever is chosen.
PUSH_PROGRESS = "progress"  # a job started, its progress (also the start of a move)
PUSH_RESULT = "result"  # the end of a job (also of a move)
PUSH_UPDATES = "updates"  # new updates found
PUSH_PURCHASES = "purchases"  # new purchases
PUSH_UNINSTALL = "uninstall"  # result of an uninstall
PUSH_IDLE = "idle"  # idle PC: shut it down?, and the automatic shut down
PUSH_REMINDER = "reminder"  # auto off has been switched off for long
PUSH_PROBLEMS = "problems"  # not enough space, stalled or aborted job, silent or unreachable agent, shut down refused
PUSH_KINDS = (
    PUSH_PROGRESS,
    PUSH_RESULT,
    PUSH_UPDATES,
    PUSH_PURCHASES,
    PUSH_UNINSTALL,
    PUSH_IDLE,
    PUSH_REMINDER,
    PUSH_PROBLEMS,
)

SECTION_AUTO_OFF = "auto_off"
CONF_IDLE_MINUTES = "idle_minutes"
CONF_QUIET_MINUTES = "quiet_minutes"
CONF_MIN_AFTER_WAKE_MINUTES = "min_after_wake_minutes"
CONF_NETWORK_LIMIT_KBS = "network_limit_kbs"

SECTION_IDLE_PROMPT = "idle_prompt"
CONF_PROMPT_AFTER_MINUTES = "prompt_after_minutes"
CONF_AFTER_DOWNLOAD_MINUTES = "after_download_minutes"
CONF_AFTER_GAME_MINUTES = "after_game_minutes"

SECTION_REMINDER = "reminder"
CONF_REMINDER_AFTER_HOURS = "after_hours"
CONF_REMINDER_EVERY_HOURS = "every_hours"

SECTION_PC = "pc"
CONF_REACHABLE_ENTITY = "reachable_entity"
CONF_WAKE_ENTITY = "wake_entity"
# Start a game on a switched-off PC without the lock at logon (security trade-off, off by default)
CONF_LAUNCH_UNLOCKED = "launch_unlocked"
# How long the lock script at logon looks for that note before it locks (seconds). Sent to the PC
# as agent/config (retained), the agent keeps it in a local file: at logon the network may not be up.
CONF_LOCK_WAIT = "lock_wait"
LOCK_WAIT_MIN = 5
LOCK_WAIT_MAX = 60
# Entity domains that can wake the PC, and how they are triggered
WAKE_ACTIONS = {"button": "press", "input_button": "press", "switch": "turn_on", "script": "turn_on"}

SECTION_STEAM = "steam"
CONF_CHECK_EVERY_HOURS = "check_every_hours"
CONF_STEAM_LINK = "link"
CONF_STALLED_MINUTES = "stalled_minutes"
CONF_API_KEY = "api_key"
CONF_STEAM_ID = "steam_id"
# Overflow drive (steam_jobs.py): a lower-case drive letter ("e"), "" for none. A new purchase
# installed by itself (or by the button of the purchase push) that finds no space on the default
# drive, or finds it not there, goes there once instead. NOTIFY_NONE stands for "" in the form.
CONF_OVERFLOW_DRIVE = "overflow_drive"

# Active hours (active_hours.py): automatic work starts only inside this window of the day.
# Times as HH:MM:SS (what the time selector stores); start == end means all day.
SECTION_ACTIVE_HOURS = "active_hours"
CONF_ACTIVE_ENABLED = "enabled"
CONF_ACTIVE_START = "start"
CONF_ACTIVE_END = "end"

# Streaming (stream.py). The switch shows the stream controls; the protection against shutting down
# while a stream is connected is always on, whatever the switch says.
SECTION_STREAMING = "streaming"
CONF_STREAMING_ENABLED = "enabled"
# A binary_sensor or input_boolean of the user's own that is on while a stream is connected (hosts
# the agent does not detect); "" = the agent's detection only
CONF_STREAM_ENTITY = "stream_entity"
# A game start that has to wake the PC waits for a stream to connect before the game starts, so it
# shows in the stream (steam_jobs.py async_launch); only with the switch on
CONF_LAUNCH_WAITS = "launch_waits"
CONF_WAIT_MINUTES = "wait_minutes"  # how long it waits
# TVs (media_player entities) a stream can be started on (stream_tv.py); only with the switch on
CONF_TVS = "tvs"
# The app or source a TV is switched to, only when it is in the TV's source list; "" = none
CONF_APP_SOURCE = "app_source"
# Entities run when a stream starts (once the PC is ready) and when it stops, as the wake entity;
# scripts get the variables media_player, pc, appid and host_id. "" = none (stop: the TV is turned off)
CONF_START_ACTION = "start_action"
CONF_STOP_ACTION = "stop_action"
# What the button "End stream" (stream_stop) does besides the TV or the stop action (steam_jobs.py
# async_stream_stop): nothing more, close the running games, or close them and shut the PC down when
# an automation woke it (the wake flag, as for auto off)
CONF_STOP_MODE = "stop_mode"
STOP_TV = "tv"
STOP_CLOSE_GAME = "close_game"
STOP_SHUTDOWN = "shutdown"
STOP_MODES = (STOP_TV, STOP_CLOSE_GAME, STOP_SHUTDOWN)

DEFAULT_OPTIONS: dict[str, dict] = {
    SECTION_PC: {
        CONF_REACHABLE_ENTITY: "",
        CONF_WAKE_ENTITY: "",
        CONF_LAUNCH_UNLOCKED: False,
        CONF_LOCK_WAIT: LOCK_WAIT_MIN,
    },
    SECTION_NOTIFY: {
        CONF_NOTIFY_SERVICE: "",
        CONF_LINK: "",
        CONF_PUSH_KINDS: list(PUSH_KINDS),
        CONF_QUIET_AUTO_UPDATES: False,
    },
    SECTION_AUTO_OFF: {
        CONF_IDLE_MINUTES: 30,
        CONF_QUIET_MINUTES: 15,
        CONF_MIN_AFTER_WAKE_MINUTES: 30,
        CONF_NETWORK_LIMIT_KBS: 100,
    },
    SECTION_IDLE_PROMPT: {
        CONF_PROMPT_AFTER_MINUTES: 60,
        CONF_AFTER_DOWNLOAD_MINUTES: 30,
        CONF_AFTER_GAME_MINUTES: 30,
    },
    SECTION_REMINDER: {
        CONF_REMINDER_AFTER_HOURS: 10,
        CONF_REMINDER_EVERY_HOURS: 3,
    },
    SECTION_STEAM: {
        CONF_CHECK_EVERY_HOURS: 1,
        CONF_STEAM_LINK: "",
        CONF_STALLED_MINUTES: 20,
        CONF_API_KEY: "",
        CONF_STEAM_ID: "",
        CONF_OVERFLOW_DRIVE: "",
    },
    SECTION_ACTIVE_HOURS: {
        CONF_ACTIVE_ENABLED: False,
        CONF_ACTIVE_START: "08:00:00",
        CONF_ACTIVE_END: "20:00:00",
    },
    SECTION_STREAMING: {
        CONF_STREAMING_ENABLED: False,
        CONF_STREAM_ENTITY: "",
        CONF_LAUNCH_WAITS: False,
        CONF_WAIT_MINUTES: 5,
        CONF_TVS: [],
        CONF_APP_SOURCE: "",
        CONF_START_ACTION: "",
        CONF_STOP_ACTION: "",
        CONF_STOP_MODE: STOP_SHUTDOWN,
    },
}


def merged_options(options: dict) -> dict[str, dict]:
    """Return the stored options on top of the defaults, section by section."""
    return {
        section: {**defaults, **(options.get(section) or {})}
        for section, defaults in DEFAULT_OPTIONS.items()
    }


def lock_wait(pc: dict) -> int:
    """The lock wait of the PC section, a whole number of seconds from LOCK_WAIT_MIN to LOCK_WAIT_MAX
    (the number selector stores a float; an old or broken value gives the nearest limit)."""
    try:
        seconds = int(float(pc.get(CONF_LOCK_WAIT, LOCK_WAIT_MIN)))
    except (TypeError, ValueError):
        seconds = LOCK_WAIT_MIN
    return max(LOCK_WAIT_MIN, min(LOCK_WAIT_MAX, seconds))
