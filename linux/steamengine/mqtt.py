"""MQTT with the paho client (paho-mqtt 1.x and 2.x): a single message for the jobs and the report,
a retained message read with a time limit, and the client the agent keeps connected.

Security note: the login goes to the broker in plain text (port 1883, unencrypted). Nothing here
ever prints or logs a user name or password, also not in an error message.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

import paho.mqtt.client as paho

from .config import Credentials

# CONNACK return codes of MQTT 3.1.1 that mean "login refused" (bad user name or password, not
# authorized): they do not get better by trying again soon
LOGIN_REFUSED = (4, 5)


class MqttError(Exception):
    """A message could not be sent. The text never holds a secret."""


def new_client(client_id: str) -> paho.Client:
    """A client for MQTT 3.1.1 with a clean session, for either major version of paho."""
    try:
        from paho.mqtt.enums import CallbackAPIVersion  # paho-mqtt 2.x

        return paho.Client(CallbackAPIVersion.VERSION2, client_id=client_id, protocol=paho.MQTTv311)
    except ImportError:
        return paho.Client(client_id=client_id, protocol=paho.MQTTv311)


def _rc(value: Any) -> int:
    """The return code of a callback as a number (paho 2 hands over a ReasonCode object)."""
    if isinstance(value, int):
        return value
    is_failure = getattr(value, "is_failure", None)
    if is_failure is False:
        return 0
    name = str(getattr(value, "getName", lambda: "")()).lower()
    if "user name" in name or "password" in name:
        return 4
    if "not authorized" in name:
        return 5
    number = getattr(value, "value", None)
    return number if isinstance(number, int) and number else 1


def _connect_error(code: int) -> str:
    return f"MQTT connection refused by the broker, return code {code}."


def publish(
    host: str,
    port: int,
    creds: Credentials,
    client_id: str,
    topic: str,
    payload: str | bytes,
    retain: bool = False,
    qos: int = 1,
    timeout: float = 10.0,
) -> None:
    """Connects, sends one message and waits until the broker took it. Raises MqttError."""
    publish_many(host, port, creds, client_id, [(topic, payload, retain)], qos=qos, timeout=timeout)


def publish_many(
    host: str,
    port: int,
    creds: Credentials,
    client_id: str,
    messages: list[tuple[str, str | bytes, bool]],
    qos: int = 1,
    timeout: float = 10.0,
) -> None:
    """Connects, sends the messages (topic, payload, retain) in their order and waits until the
    broker took each one. Raises MqttError."""
    done = threading.Event()
    state: dict[str, Any] = {"rc": None}

    def on_connect(_client: Any, _userdata: Any, _flags: Any, rc: Any, *_rest: Any) -> None:
        state["rc"] = _rc(rc)
        done.set()

    client = new_client(client_id)
    client.username_pw_set(creds.username, creds.password)
    client.on_connect = on_connect
    try:
        client.connect(host, port, keepalive=30)
    except (OSError, ValueError) as err:
        raise MqttError(f"Cannot connect to {host}:{port}: {err}") from None
    client.loop_start()
    try:
        if not done.wait(timeout):
            raise MqttError(f"Timeout connecting to {host}:{port}.")
        if state["rc"] != 0:
            raise MqttError(_connect_error(state["rc"]))
        for topic, payload, retain in messages:
            info = client.publish(topic, payload, qos=qos, retain=retain)
            deadline = time.monotonic() + timeout
            while not _published(info):
                if time.monotonic() >= deadline:
                    raise MqttError("The broker did not confirm the message in time.")
                time.sleep(0.02)
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001 - closing must never hide the result
            pass
        client.loop_stop()


def _published(info: Any) -> bool:
    """True once the broker has the message. paho 2 raises when the message could not go out at all
    (the connection dropped meanwhile), where paho 1 only never says yes: both are an MqttError for
    the jobs, which keep an end state then."""
    try:
        return bool(info.is_published())
    except (RuntimeError, ValueError) as err:
        raise MqttError(f"The message was not sent: {err}") from None


def read_retained(host: str, port: int, creds: Credentials, client_id: str, topic: str, timeout: float = 3.0) -> bytes | None:
    """The retained message of a topic, None when there is none within the time limit. Raises
    MqttError when the broker cannot be reached or refuses the login."""
    connected = threading.Event()
    got = threading.Event()
    state: dict[str, Any] = {"rc": None, "payload": None}

    def on_connect(client: Any, _userdata: Any, _flags: Any, rc: Any, *_rest: Any) -> None:
        state["rc"] = _rc(rc)
        if state["rc"] == 0:
            client.subscribe(topic, qos=1)
        connected.set()

    def on_message(_client: Any, _userdata: Any, message: Any) -> None:
        if message.retain and not got.is_set():
            state["payload"] = bytes(message.payload)
            got.set()

    client = new_client(client_id)
    client.username_pw_set(creds.username, creds.password)
    client.on_connect = on_connect
    client.on_message = on_message
    try:
        client.connect(host, port, keepalive=30)
    except (OSError, ValueError) as err:
        raise MqttError(f"Cannot connect to {host}:{port}: {err}") from None
    client.loop_start()
    try:
        if not connected.wait(timeout):
            raise MqttError(f"Timeout connecting to {host}:{port}.")
        if state["rc"] != 0:
            raise MqttError(_connect_error(state["rc"]))
        got.wait(timeout)
        return state["payload"]
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        client.loop_stop()


# Until the agent's first connection: a try this often, for this long after its start
START_RETRY_SEC = 2
START_RETRY_FOR_SEC = 180
# Then every round; a refused login up to this
RETRY_SEC = 20
LOGIN_RETRY_MAX_SEC = 300


class Connection:
    """The agent's connection: kept open, connected again by itself, with a last will that tells
    Home Assistant when the agent is gone. Messages of the subscribed topic are handed to
    on_message(payload, retained) from paho's thread."""

    def __init__(
        self,
        host: str,
        port: int,
        creds: Credentials,
        client_id: str,
        will_topic: str,
        command_topic: str,
        on_connected: Callable[[], None],
        on_message: Callable[[str, bool], None],
        on_problem: Callable[[str, str], None],
        keepalive: int = 60,
    ) -> None:
        self.host = host
        self.port = port
        self._command_topic = command_topic
        self._on_connected = on_connected
        self._on_message = on_message
        self._on_problem = on_problem
        self.connected = threading.Event()
        self._client = new_client(client_id)
        self._client.username_pw_set(creds.username, creds.password)
        # The broker sends this when the connection drops without a goodbye (PC off, agent crashed)
        self._client.will_set(will_topic, "offline", qos=1, retain=True)
        # The agent starts at sign-in, often before the network is up: until its first connection
        # it tries the broker every 2 s for 3 minutes (a woken PC shows in Home Assistant sooner).
        # After that every 20 s, as the Windows agent; only a refused login, which does not get
        # better by itself, is tried less and less often, up to 5 minutes.
        self._quick_until = time.monotonic() + START_RETRY_FOR_SEC
        self._client.reconnect_delay_set(min_delay=START_RETRY_SEC, max_delay=START_RETRY_SEC)
        self._client.on_connect = self._connected
        self._client.on_disconnect = self._disconnected
        self._client.on_message = self._message
        self._client.on_subscribe = self._subscribed
        if hasattr(self._client, "on_connect_fail"):
            self._client.on_connect_fail = self._connect_failed
        self._keepalive = keepalive

    def start(self) -> None:
        """Connects in the background and keeps trying; never raises for a broker that is not there."""
        self._client.connect_async(self.host, self.port, keepalive=self._keepalive)
        self._client.loop_start()

    def stop(self, goodbye_topic: str = "", goodbye: str = "") -> None:
        """Ends the connection; with a goodbye (the broker does not send the last will after a
        clean disconnect, so the agent says "offline" itself)."""
        try:
            if goodbye_topic and self.connected.is_set():
                info = self._client.publish(goodbye_topic, goodbye, qos=1, retain=True)
                deadline = time.monotonic() + 3
                while not info.is_published() and time.monotonic() < deadline:
                    time.sleep(0.05)
            self._client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        self._client.loop_stop()

    def send(self, topic: str, payload: str, retain: bool = False, qos: int = 0) -> bool:
        """Sends a message; False when there is no connection right now."""
        if not self.connected.is_set():
            return False
        try:
            info = self._client.publish(topic, payload, qos=qos, retain=retain)
        except (ValueError, RuntimeError):
            return False
        return info.rc == paho.MQTT_ERR_SUCCESS

    def _connected(self, client: Any, _userdata: Any, _flags: Any, rc: Any, *_rest: Any) -> None:
        code = _rc(rc)
        self._normal_retry()
        # 4 and 5: user or password wrong, not allowed
        self._client.reconnect_delay_set(min_delay=RETRY_SEC, max_delay=LOGIN_RETRY_MAX_SEC if code in (4, 5) else RETRY_SEC)
        if code != 0:
            self.connected.clear()
            self._on_problem("connect", _connect_error(code))
            return
        self._on_problem("connect", "")
        client.subscribe(self._command_topic, qos=1)
        self.connected.set()
        try:
            self._on_connected()
        except Exception as err:  # noqa: BLE001 - paho's thread must go on
            self._on_problem("announce", f"entities not announced: {err}")

    def _disconnected(self, *_args: Any) -> None:
        self.connected.clear()

    def _connect_failed(self, *_args: Any) -> None:
        # The broker is not there (PC booting before the network, Home Assistant restarting)
        self.connected.clear()
        if time.monotonic() >= self._quick_until:
            self._normal_retry()
        self._on_problem("connect", f"Cannot connect to {self.host}:{self.port}.")

    def _normal_retry(self) -> None:
        """Ends the quick tries of the start: the broker answered, or the 3 minutes are over."""
        if self._quick_until:
            self._quick_until = 0.0
            self._client.reconnect_delay_set(min_delay=RETRY_SEC, max_delay=RETRY_SEC)

    def _subscribed(self, _client: Any, _userdata: Any, _mid: Any, granted: Any, *_rest: Any) -> None:
        # 0x80 (128) = the broker refused the subscription (ACL): no commands would arrive
        codes = [_granted(g) for g in (granted if isinstance(granted, (list, tuple)) else [granted])]
        if any(c >= 128 for c in codes):
            self._on_problem("subscribe", f"the broker refused the subscription to {self._command_topic}, no commands arrive (check the MQTT user's rights).")
        else:
            self._on_problem("subscribe", "")

    def _message(self, _client: Any, _userdata: Any, message: Any) -> None:
        if message.topic != self._command_topic:
            return
        try:
            text = bytes(message.payload).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return
        self._on_message(text, bool(message.retain))


def _granted(value: Any) -> int:
    if isinstance(value, int):
        return value
    number = getattr(value, "value", None)
    return number if isinstance(number, int) else 0
