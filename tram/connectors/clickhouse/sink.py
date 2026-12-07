"""ClickHouse sink connector — inserts records via clickhouse-driver with batch buffering."""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import (
    BaseSink,
    DeliveryTier,
    SinkCapability,
    SinkCommitReceipt,
)
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


@register_sink("clickhouse")
class ClickHouseSink(BaseSink):
    """Insert records into a ClickHouse table using the native protocol.

    Buffers records in memory and flushes as a single bulk INSERT when either
    ``batch_size`` rows accumulate or ``batch_timeout_seconds`` elapses —
    preventing the ClickHouse "too many parts" error on MergeTree tables under
    high-throughput stream workloads (e.g. Kafka source).

    Requires clickhouse-driver: ``pip install tram[clickhouse]``

    Config keys:
        host                  (str,   default "localhost")  ClickHouse host
        port                  (int,   default 9000)         Native protocol port
        database              (str,   default "default")    Database name
        username              (str,   default "default")    Username
        password              (str,   default "")           Password
        table                 (str,   required)             Target table name
        secure                (bool,  default False)        Use TLS
        verify                (bool,  default True)         Verify TLS certificate
        connect_timeout       (int,   default 10)           Connection timeout (s)
        send_receive_timeout  (int,   default 300)          Send/receive timeout (s)
        batch_size            (int,   default 5000)         Flush when buffer reaches N rows
        batch_timeout_seconds (float, default 2.0)          Flush every N seconds regardless
        batch_flush_on_stop   (bool,  default True)         Flush remaining rows on close
        max_buffer_rows       (int,   default 100000)       Backpressure cap on buffered rows (0 = unlimited)
    """

    # V18-01 frozen tier table, section 6: remote_durable (confirmed insert,
    # retained buffer, serialized flushes — R1 fix). Not replay-safe: a replay
    # re-inserts the same rows (duplicates).
    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.host: str = config.get("host", "localhost")
        self.port: int = int(config.get("port", 9000))
        self.database: str = config.get("database", "default")
        self.username: str = config.get("username", "default")
        self.password: str = config.get("password", "")
        self.table: str = config["table"]
        if not _IDENTIFIER_RE.fullmatch(self.table):
            raise SinkError(
                f"ClickHouse table name {self.table!r} is not a valid identifier — "
                "use letters, digits, underscores, and at most one dot (db.table)"
            )
        self.secure: bool = bool(config.get("secure", False))
        self.verify: bool = bool(config.get("verify", True))
        self.connect_timeout: int = int(config.get("connect_timeout", 10))
        self.send_receive_timeout: int = int(config.get("send_receive_timeout", 300))
        self.batch_size: int = int(config.get("batch_size", 5000))
        self.batch_timeout_seconds: float = float(config.get("batch_timeout_seconds", 2.0))
        self.batch_flush_on_stop: bool = bool(config.get("batch_flush_on_stop", True))
        self.max_buffer_rows: int = int(config.get("max_buffer_rows", 100_000))

        self._buffer: list[dict] = []
        self._buffer_lock = threading.Lock()
        # Serializes timer / foreground (write) / close flushes: one bulk
        # insert at a time, never interleaved (plan C, R1 fix).
        self._flush_lock = threading.Lock()
        self._client = None
        self._client_lock = threading.Lock()
        self._latched_error: Exception | None = None
        self._closed = False
        self._flush_timer: threading.Timer | None = None
        self._schedule_flush()

    # ── Timer ──────────────────────────────────────────────────────────────

    def _schedule_flush(self) -> None:
        if self._closed or self.batch_timeout_seconds <= 0:
            return
        self._flush_timer = threading.Timer(self.batch_timeout_seconds, self._timer_flush)
        self._flush_timer.daemon = True
        self._flush_timer.start()

    def _timer_flush(self) -> None:
        try:
            self._flush()
        except Exception as exc:
            logger.error("ClickHouse timer flush failed", extra={"table": self.table, "error": str(exc)})
        if not self._closed:
            self._schedule_flush()

    # ── Buffer management ──────────────────────────────────────────────────

    def _flush(self, *, observed_error: Exception | None = None) -> None:
        """Deliver buffered rows as one bulk INSERT."""
        with self._flush_lock:
            if observed_error is not None and self._latched_error is observed_error:
                self._latched_error = None
            with self._buffer_lock:
                if not self._buffer:
                    return
                rows = self._buffer[:]
            try:
                self._insert_rows(rows)
            except Exception as exc:
                self._latched_error = exc
                raise
            with self._buffer_lock:
                del self._buffer[: len(rows)]

    def _disconnect_client(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass

    def close(self) -> None:
        """Flush remaining buffer, stop the timer, and disconnect the client."""
        if self._closed:
            return
        self._closed = True
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        if self.batch_flush_on_stop:
            try:
                self._flush()
            except Exception as exc:
                logger.error("ClickHouse close flush failed", extra={"table": self.table, "error": str(exc)})
        self._disconnect_client()

    # ── Delivery barrier ───────────────────────────────────────────────────

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Delivery flush/commit barrier (V18-01 section 6)."""
        latched = self._latched_error
        if latched is not None:
            self._latched_error = None
            raise SinkError(f"ClickHouse sink has a latched delivery failure: {latched}") from latched
        if deadline is not None and time.monotonic() >= deadline:
            raise SinkError("ClickHouse commit deadline exceeded before flush")
        self._flush()
        return SinkCommitReceipt(
            sink_key=self.__class__.__name__,
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes="synchronous insert confirmed; clickhouse-driver exposes no stronger receipt",
        )

    def latched_error(self) -> Exception | None:
        """Return the first unobserved flush failure, clearing it on read."""
        exc = self._latched_error
        self._latched_error = None
        return exc

    # ── Transport ──────────────────────────────────────────────────────────

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                from clickhouse_driver import Client
            except ImportError as exc:
                raise SinkError(
                    "ClickHouse sink requires clickhouse-driver — "
                    "install with: pip install tram[clickhouse]"
                ) from exc
            self._client = Client(
                host=self.host,
                port=self.port,
                database=self.database,
                user=self.username,
                password=self.password,
                secure=self.secure,
                verify=self.verify,
                connect_timeout=self.connect_timeout,
                send_receive_timeout=self.send_receive_timeout,
            )
            return self._client

    def _insert_rows(self, rows: list[dict]) -> None:
        try:
            client = self._get_client()
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(f"ClickHouse connection failed: {exc}") from exc
        try:
            client.execute(f"INSERT INTO {self.table} VALUES", rows)
            logger.info(
                "ClickHouse sink flushed batch",
                extra={"table": self.table, "rows": len(rows)},
            )
        except SinkError:
            self._disconnect_client()
            raise
        except Exception as exc:
            self._disconnect_client()
            raise SinkError(f"ClickHouse insert failed: {exc}") from exc

    # ── BaseSink interface ─────────────────────────────────────────────────

    def write(self, data: bytes, meta: dict) -> None:
        try:
            records = json.loads(data.decode())
        except Exception as exc:
            raise SinkError(f"ClickHouse sink: failed to parse input JSON: {exc}") from exc

        if not records:
            return

        admission = meta.get("_clickhouse_admitted_write")
        if (
            meta.get("_sink_write_retry_attempt", 0) > 0
            and isinstance(admission, tuple)
            and len(admission) == 3
            and admission[0] is self
            and admission[1] == data
        ):
            try:
                self._flush(observed_error=admission[2])
            except Exception as exc:
                meta["_clickhouse_admitted_write"] = (self, data, exc)
                raise
            meta.pop("_clickhouse_admitted_write", None)
            return

        with self._buffer_lock:
            if (
                self.max_buffer_rows > 0
                and len(self._buffer) + len(records) > self.max_buffer_rows
            ):
                raise SinkError(
                    f"ClickHouse buffer cap exceeded ({len(self._buffer)} + {len(records)} "
                    f"> max_buffer_rows={self.max_buffer_rows}) for table '{self.table}'"
                )
            self._buffer.extend(records)
            should_flush = len(self._buffer) >= self.batch_size

        if should_flush:
            try:
                self._flush()
            except Exception as exc:
                meta["_clickhouse_admitted_write"] = (self, data, exc)
                raise
