"""MQTT sink connector — publishes data to an MQTT topic."""
from __future__ import annotations

import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


@register_sink("mqtt")
class MqttSink(BaseSink):
    """Publish data to an MQTT topic over a persistent client connection.

    Config keys:
        host                    (str, required)
        port                    (int, default 1883)
        topic                   (str, required)
        qos                     (int, default 0; valid 0, 1, or 2)
        retain                  (bool, default False)
        username                (str, optional)
        password                (str, optional)
        tls                     (bool, default False)
        client_id               (str, default "")
        keepalive               (int, default 60)
        publish_timeout_seconds (float, default 30.0)
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.host: str = config["host"]
        self.port: int = int(config.get("port", 1883))
        self.topic: str = config["topic"]
        self.qos: int = int(config.get("qos", 0))
        if not (0 <= self.qos <= 2):
            raise SinkError(f"MQTT qos must be 0, 1, or 2 (got {self.qos})")
        self.retain: bool = bool(config.get("retain", False))
        self.username: str | None = config.get("username")
        self.password: str | None = config.get("password")
        self.tls: bool = bool(config.get("tls", False))
        self.client_id: str = config.get("client_id", "")
        self.keepalive: int = int(config.get("keepalive", 60))
        self.publish_timeout_seconds: float = float(config.get("publish_timeout_seconds", 30.0))
        if self.publish_timeout_seconds <= 0:
            raise SinkError("MQTT publish_timeout_seconds must be > 0")
        self._lock = threading.Lock()
        self._client = None

    def _get_mqtt_client(self):
        try:
            from paho.mqtt import client as mqtt_module
        except ImportError as exc:
            raise SinkError(
                "MQTT sink requires paho-mqtt — install with: pip install tram[mqtt]"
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
            client.reconnect_delay_set(min_delay=1, max_delay=120)
        return client

    def _ensure_connected(self):
        if self._client is None:
            client = self._get_mqtt_client()
            client.connect(self.host, self.port, keepalive=self.keepalive)
            client.loop_start()
            self._client = client
        return self._client

    def _reset_client(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.loop_stop()
            except Exception:
                pass
            try:
                client.disconnect()
            except Exception:
                pass

    def _publish_once(self, client, data: bytes) -> None:
        result = client.publish(self.topic, payload=data, qos=self.qos, retain=self.retain)
        rc = getattr(result, "rc", 0)
        if isinstance(rc, int) and not isinstance(rc, bool) and rc != 0:
            raise RuntimeError(f"MQTT publish returned rc={rc}")
        result.wait_for_publish(timeout=self.publish_timeout_seconds)
        # In paho-mqtt>=2.0, wait_for_publish(timeout=...) returns silently on timeout
        # leaving is_published() == False. Guard explicitly so we never treat a
        # timed-out publish as delivered.
        is_published = getattr(result, "is_published", None)
        if callable(is_published) and is_published() is False:
            raise TimeoutError(
                f"MQTT publish timed out after {self.publish_timeout_seconds}s"
            )

    def write(self, data: bytes, meta: dict) -> None:
        with self._lock:
            reused = self._client is not None
            try:
                client = self._ensure_connected()
                self._publish_once(client, data)
            except SinkError:
                self._reset_client()
                raise
            except Exception as first_exc:
                self._reset_client()
                if not reused:
                    raise SinkError(f"MQTT publish failed: {first_exc}") from first_exc
                logger.warning(
                    "MQTT persistent publish failed; reconnecting and retrying once",
                    extra={"topic": self.topic, "error": str(first_exc)},
                )
                try:
                    client = self._ensure_connected()
                    self._publish_once(client, data)
                except SinkError:
                    self._reset_client()
                    raise
                except Exception as retry_exc:
                    self._reset_client()
                    raise SinkError(f"MQTT publish failed: {retry_exc}") from retry_exc
            logger.info("Published to MQTT topic", extra={"topic": self.topic, "bytes": len(data)})

    def close(self) -> None:
        """Disconnect and stop the persistent MQTT client loop."""
        with self._lock:
            self._reset_client()
