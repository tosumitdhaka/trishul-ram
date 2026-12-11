"""MQTT source connector — subscribes and yields messages as a stream."""
from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Iterator

from tram.connectors.bridge import BoundedBridgeQueue
from tram.core.config import source_bridge_max_bytes, source_bridge_max_count
from tram.core.exceptions import SourceError
from tram.interfaces.base_source import BaseSource
from tram.registry.registry import register_source

logger = logging.getLogger(__name__)


@register_source("mqtt")
class MqttSource(BaseSource):
    """Subscribe to an MQTT topic and yield messages as a stream.

    Config keys:
        host                (str, required)
        port                (int, default 1883)
        topic               (str, required)
        qos                 (int, default 0; valid 0, 1, or 2)
        client_id           (str, default "")
        username            (str, optional)
        password            (str, optional)
        tls                 (bool, default False)
        keepalive           (int, default 60)
        reconnect_min_delay (int, default 1)
        reconnect_max_delay (int, default 120)

    The internal producer→reader bridge is bounded by count and bytes
    (``TRAM_SOURCE_BRIDGE_MAX_COUNT`` / ``TRAM_SOURCE_BRIDGE_MAX_BYTES``).
    Overflow backpressures the paho network loop (cooperative put — the loop
    stays responsive to heartbeats) and never drops a payload (V18-01 §9).
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.host: str = config["host"]
        self.port: int = int(config.get("port", 1883))
        self.topic: str = config["topic"]
        self.qos: int = int(config.get("qos", 0))
        if not (0 <= self.qos <= 2):
            raise SourceError(f"MQTT qos must be 0, 1, or 2 (got {self.qos})")
        self.client_id: str = config.get("client_id", "")
        self.username: str | None = config.get("username")
        self.password: str | None = config.get("password")
        self.tls: bool = bool(config.get("tls", False))
        self.keepalive: int = int(config.get("keepalive", 60))
        self.reconnect_min_delay: int = int(config.get("reconnect_min_delay", 1))
        self.reconnect_max_delay: int = int(config.get("reconnect_max_delay", 120))
        if self.reconnect_min_delay < 1 or self.reconnect_max_delay < 1:
            raise ValueError("MQTT reconnect_min_delay and reconnect_max_delay must be >= 1")
        if self.reconnect_min_delay > self.reconnect_max_delay:
            raise ValueError("MQTT reconnect_min_delay must be <= reconnect_max_delay")
        self._stop_event = threading.Event()
        self._client_lock = threading.Lock()
        self._client = None
        self._queue: BoundedBridgeQueue = BoundedBridgeQueue(
            max_count=source_bridge_max_count(),
            max_bytes=source_bridge_max_bytes(),
        )

    def _get_mqtt_client(self):
        try:
            from paho.mqtt import client as mqtt_module
        except ImportError as exc:
            raise SourceError(
                "MQTT source requires paho-mqtt — install with: pip install tram[mqtt]"
            ) from exc
        callback_api_version = getattr(mqtt_module, "CallbackAPIVersion", None)
        if callback_api_version is not None and hasattr(callback_api_version, "VERSION2"):
            client = mqtt_module.Client(
                callback_api_version=callback_api_version.VERSION2,
                client_id=self.client_id,
            )
        else:
            client = mqtt_module.Client(client_id=self.client_id)
        if self.username:
            client.username_pw_set(self.username, self.password)
        if self.tls:
            client.tls_set()
        if hasattr(client, "reconnect_delay_set"):
            client.reconnect_delay_set(
                min_delay=self.reconnect_min_delay,
                max_delay=self.reconnect_max_delay,
            )
        return client

    def stop(self) -> None:
        """Unblock read() and shut down the MQTT client cleanly."""
        self._stop_event.set()
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

    def read(self) -> Iterator[tuple[bytes, dict]]:
        client = self._get_mqtt_client()

        def on_message(client, userdata, msg):
            self._queue.put_cooperative(
                (msg.payload, {"mqtt_topic": msg.topic, "mqtt_qos": msg.qos}),
                stop_event=self._stop_event,
            )

        def on_connect(client, userdata, flags, reason_code, properties=None):
            is_failure = getattr(reason_code, "is_failure", None)
            ok = (not is_failure) if is_failure is not None else (reason_code == 0)
            if ok:
                client.subscribe(self.topic, qos=self.qos)
                logger.info("MQTT source connected and subscribed", extra={"topic": self.topic})
            else:
                logger.error("MQTT connection failed with reason_code=%s", reason_code)

        def on_disconnect(
            client,
            userdata,
            disconnect_flags=None,
            reason_code=None,
            properties=None,
        ):
            # VERSION2 passes (client, userdata, disconnect_flags, reason_code, properties);
            # VERSION1 / legacy mocks may pass (client, userdata, rc).
            rc = reason_code if reason_code is not None else disconnect_flags
            is_failure = getattr(rc, "is_failure", None)
            unexpected = is_failure if is_failure is not None else (rc not in (None, 0))
            if unexpected and not self._stop_event.is_set():
                logger.warning(
                    "MQTT source disconnected unexpectedly; will reconnect",
                    extra={"topic": self.topic, "reason_code": str(rc)},
                )
            else:
                logger.info(
                    "MQTT source disconnected",
                    extra={"topic": self.topic, "reason_code": str(rc)},
                )

        client.on_message = on_message
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        with self._client_lock:
            self._client = client
        try:
            client.connect(self.host, self.port, keepalive=self.keepalive)
            client.loop_start()
        except Exception as exc:
            with self._client_lock:
                self._client = None
            raise SourceError(f"MQTT connect failed: {exc}") from exc

        try:
            while not self._stop_event.is_set() or not self._queue.empty():
                try:
                    payload, meta = self._queue.get(timeout=0.2)
                    yield payload, meta
                except queue.Empty:
                    if self._stop_event.is_set():
                        break
                    continue
        finally:
            self._stop_event.set()
            with self._client_lock:
                active = self._client
                self._client = None
            if active is not None:
                try:
                    active.loop_stop()
                except Exception:
                    pass
                try:
                    active.disconnect()
                except Exception:
                    pass
