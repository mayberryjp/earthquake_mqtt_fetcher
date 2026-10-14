from __future__ import annotations

import atexit
from collections.abc import Iterable
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from earthquake_mqtt_fetcher.config import settings
from earthquake_mqtt_fetcher.logging import get_logger

log = get_logger("mqtt")

Message = tuple[str, str | int, bool]

AVAILABLE_ONLINE = "online"
AVAILABLE_OFFLINE = "offline"

_client: mqtt.Client | None = None
_availability_topic: str | None = None


def configure(name: str) -> None:
    """Enable availability: the broker publishes `offline` via the will if we drop."""
    global _availability_topic
    _availability_topic = f"earthquake/{name}/available"
    atexit.register(close)


def _on_connect(client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any) -> None:
    if reason_code.is_failure:
        log.error("MQTT connect refused: %s", reason_code)
        return
    # runs on every (re)connect, so the retained state recovers after the will fired
    if _availability_topic:
        client.publish(_availability_topic, AVAILABLE_ONLINE, qos=1, retain=True)


def _get_client() -> mqtt.Client | None:
    global _client
    if _client is not None:
        return _client
    client = mqtt.Client(CallbackAPIVersion.VERSION2)
    client.username_pw_set(settings.mqtt_username, settings.mqtt_password)
    client.on_connect = _on_connect
    if _availability_topic:
        client.will_set(_availability_topic, AVAILABLE_OFFLINE, qos=1, retain=True)
    try:
        client.connect(settings.mqtt_host, settings.mqtt_port)
    except OSError:
        log.exception("Error connecting to MQTT broker %s:%s", settings.mqtt_host, settings.mqtt_port)
        return None
    client.loop_start()
    _client = client
    return client


def close() -> None:
    global _client
    client, _client = _client, None
    if client is None:
        return
    try:
        # a clean disconnect suppresses the will, so announce offline explicitly
        if _availability_topic:
            client.publish(_availability_topic, AVAILABLE_OFFLINE, qos=1, retain=True).wait_for_publish(5)
        client.disconnect()
    except (OSError, ValueError, RuntimeError):
        log.exception("Error disconnecting from MQTT broker")
    finally:
        client.loop_stop()


def publish(messages: Iterable[Message]) -> None:
    client = _get_client()
    if client is None:
        return
    for topic, payload, retain in messages:
        try:
            result = client.publish(topic, payload=payload, qos=2, retain=retain)
            result.wait_for_publish()
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                log.error("Failed to publish to %s (rc=%s)", topic, result.rc)
        except (ValueError, RuntimeError):
            log.exception("Error publishing to %s", topic)
