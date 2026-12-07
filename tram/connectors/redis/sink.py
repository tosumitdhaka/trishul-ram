"""Redis sink connector — list, pubsub, or stream write with pipelining & pooling."""
from __future__ import annotations

import json
import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


def _split_multi_record_payload(data: bytes, meta: dict) -> list[bytes] | None:
    """Return per-record byte payloads when *data* is a multi-record batch.

    Returns ``None`` for single-record or opaque payloads so callers execute a
    single direct command instead of opening a pipeline.
    """
    stripped = data.lstrip()
    if stripped.startswith(b"["):
        try:
            parsed = json.loads(stripped)
        except Exception:
            return None
        if isinstance(parsed, list) and len(parsed) > 1:
            return [json.dumps(item).encode("utf-8") for item in parsed]
        return None
    if meta.get("serializer_type") == "ndjson":
        lines = [line for line in data.splitlines() if line.strip()]
        if len(lines) > 1:
            return lines
    return None


@register_sink("redis")
class RedisSink(BaseSink):
    """Write data to Redis using list (RPUSH), pubsub (PUBLISH), or stream (XADD) mode.

    Config keys:
        host        (str, default "localhost")
        port        (int, default 6379)
        db          (int, default 0)
        password    (str, optional)
        mode        (str, default "list")    "list", "pubsub", or "stream"
        key         (str, required)
        max_len     (int, optional)          XADD MAXLEN (stream mode only)
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.host: str = config.get("host", "localhost")
        self.port: int = int(config.get("port", 6379))
        self.db: int = int(config.get("db", 0))
        self.password: str | None = config.get("password")
        self.mode: str = config.get("mode", "list")
        self.key: str = config["key"]
        self.max_len: int | None = config.get("max_len")
        self._client = None
        self._client_lock = threading.Lock()

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                import redis
            except ImportError as exc:
                raise SinkError(
                    "Redis sink requires redis — install with: pip install tram[redis]"
                ) from exc
            try:
                kwargs = {
                    "host": self.host,
                    "port": self.port,
                    "db": self.db,
                    "decode_responses": False,
                }
                if self.password:
                    kwargs["password"] = self.password
                self._client = redis.Redis(**kwargs)
                return self._client
            except Exception as exc:
                raise SinkError(f"Redis client creation failed: {exc}") from exc

    def close(self) -> None:
        """Close the pooled Redis client (idempotent)."""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _write_batch_pipelined(self, client, items: list[bytes]) -> None:
        pipe = client.pipeline(transaction=False)
        if self.mode == "list":
            pipe.rpush(self.key, *items)
        elif self.mode == "pubsub":
            for item in items:
                pipe.publish(self.key, item)
        elif self.mode == "stream":
            for item in items:
                xadd_kwargs = {"name": self.key, "fields": {"data": item}}
                if self.max_len is not None:
                    xadd_kwargs["maxlen"] = self.max_len
                    xadd_kwargs["approximate"] = True
                pipe.xadd(**xadd_kwargs)
        else:
            raise SinkError(
                f"Redis sink: unknown mode '{self.mode}'. Use 'list', 'pubsub', or 'stream'."
            )
        pipe.execute()
        logger.info(
            "Redis pipelined write",
            extra={"key": self.key, "mode": self.mode, "count": len(items)},
        )

    def write(self, data: bytes, meta: dict) -> None:
        client = self._get_client()
        try:
            if self.mode not in ("list", "pubsub", "stream"):
                raise SinkError(
                    f"Redis sink: unknown mode '{self.mode}'. Use 'list', 'pubsub', or 'stream'."
                )
            items = _split_multi_record_payload(data, meta)
            if items is not None:
                self._write_batch_pipelined(client, items)
                return

            if self.mode == "list":
                client.rpush(self.key, data)
                logger.info("Redis RPUSH", extra={"key": self.key, "bytes": len(data)})
            elif self.mode == "pubsub":
                client.publish(self.key, data)
                logger.info("Redis PUBLISH", extra={"key": self.key, "bytes": len(data)})
            elif self.mode == "stream":
                xadd_kwargs = {"name": self.key, "fields": {"data": data}}
                if self.max_len is not None:
                    xadd_kwargs["maxlen"] = self.max_len
                    xadd_kwargs["approximate"] = True
                client.xadd(**xadd_kwargs)
                logger.info("Redis XADD", extra={"key": self.key, "bytes": len(data)})
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(f"Redis write failed: {exc}") from exc
