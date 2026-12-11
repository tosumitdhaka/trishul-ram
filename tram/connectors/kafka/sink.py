"""Kafka sink connector — produces messages to a Kafka topic."""

from __future__ import annotations

import json
import logging
import time

try:
    import orjson
except ImportError:  # pragma: no cover
    orjson = None  # type: ignore[assignment]

from tram.connectors.config_utils import cfg_int
from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import (
    BaseSink,
    DeliveryTier,
    SinkCapability,
    SinkCommitReceipt,
)
from tram.registry.registry import get_serializer, register_sink

logger = logging.getLogger(__name__)

# The only acks levels that mean "all in-sync replicas acknowledged" — the
# values the sink accepts now that commit() reports remote_durable (V18-01
# section 12, pending decision 1; audit concludes acks=all is required).
_DURABLE_ACKS = {"all", "-1"}

_FATAL_ERROR_NAMES = frozenset({
    "MessageSizeTooLargeError",
    "RecordTooLargeError",
    "InvalidTopicError",
    "TopicAuthorizationFailedError",
    "GroupAuthorizationFailedError",
    "ClusterAuthorizationFailedError",
    "UnsupportedVersionError",
    "UnsupportedForMessageFormatError",
    "SecurityDisabledError",
    "SaslAuthenticationFailedError",
    "SerializationError",
    "SerializerError",
    "ValueError",
    "TypeError",
})

_RETRIABLE_ERROR_NAMES = frozenset({
    "KafkaTimeoutError",
    "NotLeaderForPartitionError",
    "LeaderNotAvailableError",
    "UnknownTopicOrPartitionError",
    "RequestTimedOutError",
    "NotEnoughReplicasError",
    "NotEnoughReplicasAfterAppendError",
    "BrokerNotAvailableError",
    "NetworkException",
    "KafkaConnectionError",
    "NodeNotReadyError",
    "TimeoutError",
    "ConnectionError",
    "OSError",
})


def classify_producer_error(exc: Exception) -> str:
    """Classify a Kafka producer exception as ``'retriable'`` or ``'fatal'``."""
    retriable_attr = getattr(exc, "retriable", None)
    if isinstance(retriable_attr, bool):
        return "retriable" if retriable_attr else "fatal"
    for cls in type(exc).__mro__:
        name = cls.__name__
        if name in _FATAL_ERROR_NAMES:
            return "fatal"
        if name in _RETRIABLE_ERROR_NAMES:
            return "retriable"
    return "fatal"


def _assemble_json_chunk(item_bytes_list: list[bytes]) -> bytes:
    return b"[" + b",".join(item_bytes_list) + b"]"


def _dumps_record_orjson(record: dict) -> bytes | None:
    if orjson is None:
        return None
    try:
        return orjson.dumps(record, default=str)
    except TypeError:
        return None


def _loads_json_fast(data: bytes):
    if orjson is not None:
        return orjson.loads(data)
    return json.loads(data)


def _chunk_records_with_payloads(
    records: list[dict],
    *,
    serializer,
    chunk_records: int,
    chunk_bytes: int,
) -> list[tuple[list[dict], bytes | None]]:
    """Split *records* into chunks and reuse per-record serialized bytes when possible.

    For ``JsonSerializer`` (compact, ``indent is None``) and ``NdjsonSerializer``,
    each record is serialized once (via ``orjson.dumps`` when available) and
    assembled into the chunk payload directly, avoiding double-serialization on
    multi-chunk batches.
    """
    from tram.serializers.json_serializer import JsonSerializer
    from tram.serializers.ndjson_serializer import NdjsonSerializer

    is_compact_json = (
        isinstance(serializer, JsonSerializer) and serializer.indent is None
    )
    is_ndjson = isinstance(serializer, NdjsonSerializer)
    allow_orjson = not getattr(serializer, "ensure_ascii", False)
    ndjson_nl = serializer.newline.encode("utf-8") if is_ndjson else b""
    ndjson_nl_len = len(ndjson_nl)

    chunks: list[tuple[list[dict], bytes | None]] = []
    current: list[dict] = []
    current_parts: list[bytes] = []
    current_bytes = 0

    for record in records:
        if is_compact_json:
            item_bytes = _dumps_record_orjson(record) if allow_orjson else None
            if item_bytes is None:
                serialized = serializer.serialize([record])
                if serialized.startswith(b"[") and serialized.endswith(b"]"):
                    item_bytes = serialized[1:-1]
                else:
                    item_bytes = serialized
            # Account for enclosing '[' ']' and ',' separator in the assembled array.
            record_bytes = len(item_bytes) + (1 if current else 2)
        elif is_ndjson:
            item_bytes = _dumps_record_orjson(record) if allow_orjson else None
            if item_bytes is None:
                item_bytes = serializer.serialize([record])
            record_bytes = len(item_bytes) + (ndjson_nl_len if current else 0)
        else:
            serialized = serializer.serialize([record])
            item_bytes = serialized
            record_bytes = len(serialized)

        if current and (
            len(current) >= chunk_records or current_bytes + record_bytes > chunk_bytes
        ):
            if is_compact_json:
                payload: bytes | None = _assemble_json_chunk(current_parts)
            elif is_ndjson:
                payload = ndjson_nl.join(current_parts)
            else:
                payload = None
            chunks.append((current, payload))
            current = []
            current_parts = []
            current_bytes = 0
            if is_compact_json:
                record_bytes = len(item_bytes) + 2
            elif is_ndjson:
                record_bytes = len(item_bytes)

        current.append(record)
        if is_compact_json or is_ndjson:
            current_parts.append(item_bytes)
        current_bytes += record_bytes

    if current:
        if is_compact_json:
            payload = _assemble_json_chunk(current_parts)
        elif is_ndjson:
            payload = ndjson_nl.join(current_parts)
        else:
            payload = None
        chunks.append((current, payload))
    return chunks


def chunk_records_by_caps(
    records: list[dict],
    *,
    serializer,
    chunk_records: int,
    chunk_bytes: int,
) -> list[list[dict]]:
    """Split *records* into chunks bounded by record count and serialized size.

    Both caps are independent: a chunk boundary is forced when either the
    record count reaches ``chunk_records`` or adding the next record would push
    the chunk's serialized size past ``chunk_bytes``. Chunk order preserves the
    input order. A single record larger than ``chunk_bytes`` becomes its own
    (oversized) chunk — it is still sent alone and fails loudly at the broker
    if it exceeds the client ``max_request_size`` (never a silent skip).
    """
    return [
        chunk
        for chunk, _ in _chunk_records_with_payloads(
            records,
            serializer=serializer,
            chunk_records=chunk_records,
            chunk_bytes=chunk_bytes,
        )
    ]


@register_sink("kafka")
class KafkaSink(BaseSink):
    """Produce serialized bytes as messages to a Kafka topic."""

    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        brokers = config["brokers"]
        self.brokers: list[str] = brokers if isinstance(brokers, list) else [brokers]
        self.topic: str = config["topic"]
        self.key_field: str | None = config.get("key_field")
        self.security_protocol: str = config.get("security_protocol", "PLAINTEXT")
        self.sasl_mechanism: str | None = config.get("sasl_mechanism")
        self.sasl_username: str | None = config.get("sasl_username")
        self.sasl_password: str | None = config.get("sasl_password")
        self.ssl_cafile: str | None = config.get("ssl_cafile")
        self.acks = config.get("acks", "all")
        if str(self.acks).lower() not in _DURABLE_ACKS:
            raise SinkError(
                f"kafka sink acks={self.acks!r} is not a durable acknowledgement level; "
                "the v1.8 delivery contract requires acks='all' (or -1) so commit() "
                "can report remote_durable truthfully"
            )
        self.compression_type: str | None = config.get("compression_type")
        self.chunk_records: int = cfg_int(config, "chunk_records", 1000)
        self.chunk_bytes: int = cfg_int(config, "chunk_bytes", 524288)
        self.max_request_size: int = cfg_int(config, "max_request_size", 1048576)
        if self.chunk_records < 1 or self.chunk_bytes < 1 or self.max_request_size < 1:
            raise SinkError(
                "kafka sink chunk_records/chunk_bytes/max_request_size must be >= 1"
            )
        if self.chunk_bytes > self.max_request_size:
            raise SinkError(
                f"kafka sink chunk_bytes ({self.chunk_bytes}) must be <= "
                f"max_request_size ({self.max_request_size})"
            )
        self.producer_max_retries: int = max(0, cfg_int(config, "producer_max_retries", 3))
        self.producer_retry_backoff_seconds: float = max(
            0.0, float(config.get("producer_retry_backoff_seconds", 0.25))
        )
        self.producer_max_backoff_seconds: float = max(
            0.0, float(config.get("producer_max_backoff_seconds", 5.0))
        )
        self._error_callback = config.get("error_callback")
        self.last_error_classification: str | None = None
        self._producer = None
        self._sticky_partition: int | None = None

    def _get_producer(self):
        if self._producer is not None:
            return self._producer
        try:
            from kafka import KafkaProducer
        except ImportError as exc:
            raise SinkError("Kafka sink requires kafka-python: pip install kafka-python") from exc

        kwargs: dict = dict(
            bootstrap_servers=self.brokers,
            acks=self.acks,
            security_protocol=self.security_protocol,
            max_request_size=self.max_request_size,
        )
        if self.compression_type:
            kwargs["compression_type"] = self.compression_type
        if self.sasl_mechanism:
            kwargs["sasl_mechanism"] = self.sasl_mechanism
            kwargs["sasl_plain_username"] = self.sasl_username
            kwargs["sasl_plain_password"] = self.sasl_password
        if self.ssl_cafile:
            kwargs["ssl_cafile"] = self.ssl_cafile

        try:
            self._producer = KafkaProducer(**kwargs)
        except Exception as exc:
            raise SinkError(f"Kafka producer init failed: {exc}") from exc
        return self._producer

    def write(self, data: bytes, meta: dict) -> None:
        producer = self._get_producer()

        if self._fast_path_eligible(data, meta):
            self._send_chunk(producer, data, key=None)
            return

        if self._single_message_within_caps(data, meta):
            key = self._extract_key_without_rechunk(data, meta)
            self._send_chunk(producer, data, key=key)
            return

        records, serializer = self._parse_payload(data, meta)
        if records is None:
            self._send_chunk(producer, data, key=self._legacy_key(data))
            return

        chunk_entries = _chunk_records_with_payloads(
            records,
            serializer=serializer,
            chunk_records=self.chunk_records,
            chunk_bytes=self.chunk_bytes,
        )
        if len(chunk_entries) <= 1:
            self._send_chunk(producer, data, key=self._batch_key(records))
            return

        key = self._batch_key(records)
        partition = None if key is not None else self._batch_partition(producer, records)
        total = len(chunk_entries)
        pending: list[tuple[int, object, bytes]] = []
        for index, (chunk, pre_payload) in enumerate(chunk_entries, start=1):
            payload = pre_payload if pre_payload is not None else serializer.serialize(chunk)
            future = None
            last_exc: Exception | None = None
            last_class = "fatal"
            for attempt in range(self.producer_max_retries + 1):
                try:
                    future = producer.send(self.topic, value=payload, key=key, partition=partition)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    last_class = classify_producer_error(exc)
                    if last_class == "retriable" and attempt < self.producer_max_retries:
                        delay = min(
                            self.producer_max_backoff_seconds,
                            self.producer_retry_backoff_seconds * (2 ** attempt),
                        )
                        logger.warning(
                            "Kafka retriable producer error on chunk — retrying",
                            extra={
                                "topic": self.topic,
                                "chunk": index,
                                "attempt": attempt + 1,
                                "max_retries": self.producer_max_retries,
                                "delay_seconds": delay,
                                "error": str(exc),
                            },
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    break
            if last_exc is not None:
                self._notify_error(last_exc, last_class, payload)
                delivered = 0
                for _, f, _ in pending:
                    try:
                        f.get(timeout=10)
                        delivered += 1
                    except Exception:
                        pass
                raise SinkError(
                    f"Kafka send failed [{last_class}] to topic '{self.topic}' at chunk {index} "
                    f"of {total} — {delivered} chunk(s) already delivered; a retry "
                    "re-sends from chunk 1 (duplicates possible, at-least-once): "
                    f"Kafka send failed to topic '{self.topic}': {last_exc}"
                ) from last_exc
            pending.append((index, future, payload))

        delivered = 0
        for index, future, payload in pending:
            last_exc = None
            last_class = "fatal"
            for attempt in range(self.producer_max_retries + 1):
                try:
                    if attempt > 0:
                        future = producer.send(
                            self.topic, value=payload, key=key, partition=partition
                        )
                    future.get(timeout=10)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    last_class = classify_producer_error(exc)
                    if last_class == "retriable" and attempt < self.producer_max_retries:
                        delay = min(
                            self.producer_max_backoff_seconds,
                            self.producer_retry_backoff_seconds * (2 ** attempt),
                        )
                        logger.warning(
                            "Kafka retriable producer error on chunk ack — retrying",
                            extra={
                                "topic": self.topic,
                                "chunk": index,
                                "attempt": attempt + 1,
                                "max_retries": self.producer_max_retries,
                                "delay_seconds": delay,
                                "error": str(exc),
                            },
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    break
            if last_exc is not None:
                self._notify_error(last_exc, last_class, payload)
                raise SinkError(
                    f"Kafka send failed [{last_class}] to topic '{self.topic}' at chunk {index} "
                    f"of {total} — {delivered} chunk(s) already delivered; a retry "
                    "re-sends from chunk 1 (duplicates possible, at-least-once): "
                    f"Kafka send failed to topic '{self.topic}': {last_exc}"
                ) from last_exc
            delivered += 1
            logger.info(
                "Kafka message sent",
                extra={"topic": self.topic, "bytes": len(payload)},
            )

    def _single_message_within_caps(self, data: bytes, meta: dict) -> bool:
        count = meta.get("output_record_count")
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            return False
        if count > self.chunk_records:
            return False
        if not isinstance(data, bytes) or len(data) > self.chunk_bytes:
            return False
        return True

    def _fast_path_eligible(self, data: bytes, meta: dict) -> bool:
        if self.key_field:
            return False
        return self._single_message_within_caps(data, meta)

    def _extract_key_without_rechunk(self, data: bytes, meta: dict) -> bytes | None:
        if not self.key_field:
            return None
        serializer_type = str(meta.get("serializer_type", "json") or "json").lower()
        if serializer_type == "ndjson":
            first_line = data.split(b"\n", 1)[0].strip()
            if first_line:
                try:
                    rec = _loads_json_fast(first_line)
                    if isinstance(rec, dict):
                        val = rec.get(self.key_field)
                        if val is not None:
                            return str(val).encode("utf-8")
                except Exception:
                    pass
        if serializer_type == "json":
            key = self._legacy_key(data)
            if key is not None:
                return key
        records, _ = self._parse_payload(data, meta)
        if records:
            return self._batch_key(records)
        return self._legacy_key(data)

    def _batch_partition(self, producer, records: list[dict]) -> int | None:
        if self._sticky_partition is not None:
            return self._sticky_partition
        try:
            partitions = set(producer.partitions_for(self.topic))
        except Exception:
            return None
        if not partitions:
            return None
        try:
            bucket = abs(hash(str(records[0]))) % len(partitions)
        except Exception:
            bucket = 0
        self._sticky_partition = sorted(partitions)[bucket]
        return self._sticky_partition

    def _parse_payload(self, data: bytes, meta: dict):
        serializer_type = str(meta.get("serializer_type", "json") or "json")
        serializer_config = dict(meta.get("serializer_config", {}) or {})
        try:
            serializer_cls = get_serializer(serializer_type)
            serializer = serializer_cls(serializer_config)
            records = serializer.parse(data)
        except Exception:
            return None, None
        if not isinstance(records, list) or not records:
            return None, None
        return records, serializer

    def _batch_key(self, records: list[dict]) -> bytes | None:
        if not self.key_field:
            return None
        try:
            key_val = records[0].get(self.key_field)
        except Exception:
            return None
        if key_val is None:
            return None
        return str(key_val).encode("utf-8")

    def _legacy_key(self, data: bytes) -> bytes | None:
        if not self.key_field:
            return None
        try:
            records = _loads_json_fast(data)
            if isinstance(records, list) and records:
                key_val = records[0].get(self.key_field)
                if key_val is not None:
                    return str(key_val).encode("utf-8")
        except Exception:
            pass
        return None

    def set_error_callback(self, callback) -> None:
        """Register an optional error/DLQ callback ``fn(exc, classification, payload)``."""
        self._error_callback = callback

    def _notify_error(self, exc: Exception, classification: str, payload: bytes) -> None:
        self.last_error_classification = classification
        if callable(self._error_callback):
            try:
                self._error_callback(exc, classification, payload)
            except Exception as cb_exc:
                logger.warning("Kafka sink error_callback failed: %s", cb_exc)

    def _send_chunk(
        self,
        producer,
        payload: bytes,
        *,
        key: bytes | None,
        partition: int | None = None,
    ) -> None:
        last_exc: Exception | None = None
        last_class = "fatal"
        for attempt in range(self.producer_max_retries + 1):
            try:
                future = producer.send(self.topic, value=payload, key=key, partition=partition)
                future.get(timeout=10)
                logger.info(
                    "Kafka message sent",
                    extra={"topic": self.topic, "bytes": len(payload)},
                )
                return
            except SinkError:
                raise
            except Exception as exc:
                last_exc = exc
                last_class = classify_producer_error(exc)
                if last_class == "retriable" and attempt < self.producer_max_retries:
                    delay = min(
                        self.producer_max_backoff_seconds,
                        self.producer_retry_backoff_seconds * (2 ** attempt),
                    )
                    logger.warning(
                        "Kafka retriable producer error — retrying",
                        extra={
                            "topic": self.topic,
                            "attempt": attempt + 1,
                            "max_retries": self.producer_max_retries,
                            "delay_seconds": delay,
                            "error": str(exc),
                        },
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                break
        assert last_exc is not None
        self._notify_error(last_exc, last_class, payload)
        raise SinkError(
            f"Kafka send failed [{last_class}] to topic '{self.topic}': {last_exc}"
        ) from last_exc

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        if self._producer is not None:
            if deadline is not None and time.monotonic() >= deadline:
                raise SinkError(f"Kafka commit deadline exceeded for topic '{self.topic}'")
            try:
                if deadline is not None:
                    timeout = max(0.0, deadline - time.monotonic())
                else:
                    timeout = 10
                self._producer.flush(timeout=timeout)
            except Exception as exc:
                raise SinkError(f"Kafka commit flush failed to topic '{self.topic}': {exc}") from exc
        return SinkCommitReceipt(
            sink_key=self.__class__.__name__,
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes=f"acks={self.acks} producer flush completed; broker confirmed every message",
        )

    def close(self) -> None:
        """Flush and close the Kafka producer cleanly. Idempotent."""
        producer = self._producer
        self._producer = None
        if producer is not None:
            try:
                producer.flush(timeout=10)
            except Exception:
                pass
            try:
                producer.close(timeout=10)
            except TypeError:
                try:
                    producer.close()
                except Exception:
                    pass
            except Exception:
                pass
