"""AMQP sink connector — publishes messages via pika (RabbitMQ)."""
from __future__ import annotations

import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import (
    BaseSink,
    DeliveryTier,
    SinkCapability,
    SinkCommitReceipt,
)
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)

_RECONNECTABLE_AMQP_ERRORS = frozenset({
    "AMQPConnectionError",
    "StreamLostError",
    "ConnectionClosed",
    "ConnectionClosedByBroker",
    "ConnectionClosedByClient",
    "ConnectionWrongStateError",
    "ChannelClosed",
    "ChannelClosedByBroker",
    "ChannelClosedByClient",
    "ChannelWrongStateError",
    "AMQPChannelError",
})


def _is_reconnectable_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, OSError, BrokenPipeError)):
        return True
    for cls in type(exc).__mro__:
        if cls.__name__ in _RECONNECTABLE_AMQP_ERRORS:
            return True
    return False


@register_sink("amqp")
class AmqpSink(BaseSink):
    """Publish data to an AMQP exchange (RabbitMQ).

    Config keys:
        url             (str, default "amqp://guest:guest@localhost:5672/")
        exchange        (str, default "")
        routing_key     (str, required)
        content_type    (str, default "application/json")

    Delivery (V18-01 audit, pending decision 1): pika supports publisher
    confirms via ``channel.confirm_delivery()``. In blocking mode each
    ``basic_publish`` then blocks until the broker confirms the message (a
    ``basic.nack`` raises), so a synchronous return is a broker-confirmed
    publish. Mandatory routing rejects an unroutable message, and persistent
    message properties request storage across broker restarts. The receiving
    queue/exchange topology must also be durable to provide remote durability.
    A persistent connection and channel are reused across writes (with
    reconnect-once on connection loss) and closed in ``close()``; each
    ``basic_publish`` still blocks on its publisher confirm, so the sink holds
    no buffered state and ``commit()`` is a confirmed barrier at
    ``remote_durable``.
    """

    # V18-01 frozen tier table, section 6: remote_durable (publisher confirms).
    # Not replay-safe: re-publishing duplicates messages.
    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.url: str = config.get("url", "amqp://guest:guest@localhost:5672/")
        self.exchange: str = config.get("exchange", "")
        self.routing_key: str = config.get("routing_key", "")
        self.content_type: str = config.get("content_type", "application/json")
        self.declare_exchange: bool = bool(config.get("declare_exchange", False))
        self.exchange_type: str = config.get("exchange_type", "topic")
        self.durable: bool = bool(config.get("durable", True))
        self._lock = threading.Lock()
        self._connection = None
        self._channel = None

    def test_connection(self) -> dict:
        import socket
        import time
        from urllib.parse import urlparse
        t0 = time.monotonic()
        url = self.config.get("url", "amqp://guest:guest@localhost:5672/")
        parsed = urlparse(url)
        host = parsed.hostname or "localhost"
        port = parsed.port or 5672
        try:
            with socket.create_connection((host, port), timeout=8):
                latency = int((time.monotonic() - t0) * 1000)
                return {"ok": True, "latency_ms": latency, "detail": f"TCP {host}:{port} OK"}
        except Exception as exc:
            raise RuntimeError(f"AMQP TCP probe failed: {exc}")

    def _close_unlocked(self) -> None:
        channel = self._channel
        connection = self._connection
        self._channel = None
        self._connection = None
        if channel is not None:
            try:
                if getattr(channel, "is_open", True):
                    channel.close()
            except Exception as exc:
                logger.warning("AMQP channel cleanup failed", extra={"error": str(exc)})
        if connection is not None:
            try:
                if getattr(connection, "is_open", True):
                    connection.close()
            except Exception as exc:
                logger.warning("AMQP connection cleanup failed", extra={"error": str(exc)})

    def _ensure_channel_unlocked(self, pika):
        if self._connection is not None and self._channel is not None:
            if getattr(self._connection, "is_open", True) and getattr(
                self._channel, "is_open", True
            ):
                return self._channel
            self._close_unlocked()

        params = pika.URLParameters(self.url)
        connection = pika.BlockingConnection(params)
        try:
            channel = connection.channel()
            if self.declare_exchange and self.exchange:
                channel.exchange_declare(
                    exchange=self.exchange,
                    exchange_type=self.exchange_type,
                    durable=self.durable,
                )
            # Publisher confirms: basic_publish now blocks until the broker
            # confirms the message (or raises on basic.nack) — a synchronous
            # return is a broker-confirmed publish, never fire-and-forget.
            channel.confirm_delivery()
        except Exception:
            try:
                connection.close()
            except Exception:
                pass
            raise
        self._connection = connection
        self._channel = channel
        return channel

    def _publish_once_unlocked(self, pika, data: bytes) -> None:
        channel = self._ensure_channel_unlocked(pika)
        channel.basic_publish(
            exchange=self.exchange,
            routing_key=self.routing_key,
            body=data,
            mandatory=True,
            properties=pika.BasicProperties(
                content_type=self.content_type, delivery_mode=2,
            ),
        )

    def write(self, data: bytes, meta: dict) -> None:
        try:
            import pika
        except ImportError as exc:
            raise SinkError(
                "AMQP sink requires pika — install with: pip install tram[amqp]"
            ) from exc

        with self._lock:
            try:
                self._publish_once_unlocked(pika, data)
            except Exception as exc:
                if _is_reconnectable_error(exc):
                    logger.warning(
                        "AMQP publish failed on connection error; reconnecting once",
                        extra={"routing_key": self.routing_key, "error": str(exc)},
                    )
                    self._close_unlocked()
                    try:
                        self._publish_once_unlocked(pika, data)
                    except Exception as exc2:
                        self._close_unlocked()
                        raise SinkError(f"AMQP publish failed: {exc2}") from exc2
                else:
                    raise SinkError(f"AMQP publish failed: {exc}") from exc

            logger.info(
                "Published to AMQP",
                extra={"routing_key": self.routing_key, "bytes": len(data)},
            )

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Delivery flush/commit barrier (V18-01 section 6).

        Each ``write()`` blocks on the broker's publisher confirm, so the sink
        holds no buffered state; the barrier confirms the synchronous
        confirmed-publish contract at ``remote_durable``.
        """
        return SinkCommitReceipt(
            sink_key=self.__class__.__name__,
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes=(
                "mandatory persistent publication confirmed; receiving topology "
                "must be durable; nothing buffered"
            ),
        )

    def close(self) -> None:
        """Close the persistent AMQP channel and connection cleanly. Idempotent."""
        with self._lock:
            self._close_unlocked()
