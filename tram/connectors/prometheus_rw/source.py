"""Prometheus Remote-Write source — accepts Prometheus remote_write POSTs."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Generator

from tram.connectors.bridge import BoundedBridgeQueue
from tram.core.config import source_bridge_max_bytes, source_bridge_max_count
from tram.core.exceptions import SourceError
from tram.interfaces.base_source import BaseSource, DecodedBatch
from tram.registry.registry import register_source

logger = logging.getLogger(__name__)

_WRITE_REQUEST_CLS = None
_WRITE_REQUEST_LOCK = threading.Lock()


def _get_write_request_cls():
    """Return the cached ``prometheus.WriteRequest`` protobuf class.

    Built once in-process from a static ``FileDescriptorProto`` without
    spawning ``protoc`` or writing temporary files.
    """
    global _WRITE_REQUEST_CLS
    if _WRITE_REQUEST_CLS is not None:
        return _WRITE_REQUEST_CLS
    with _WRITE_REQUEST_LOCK:
        if _WRITE_REQUEST_CLS is not None:
            return _WRITE_REQUEST_CLS

        from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

        fdp = descriptor_pb2.FileDescriptorProto()
        fdp.name = "prom.proto"
        fdp.package = "prometheus"
        fdp.syntax = "proto3"

        FDP = descriptor_pb2.FieldDescriptorProto

        lbl = fdp.message_type.add()
        lbl.name = "Label"
        f = lbl.field.add()
        f.name, f.number, f.label, f.type = "name", 1, FDP.LABEL_OPTIONAL, FDP.TYPE_STRING
        f = lbl.field.add()
        f.name, f.number, f.label, f.type = "value", 2, FDP.LABEL_OPTIONAL, FDP.TYPE_STRING

        smp = fdp.message_type.add()
        smp.name = "Sample"
        f = smp.field.add()
        f.name, f.number, f.label, f.type = "value", 1, FDP.LABEL_OPTIONAL, FDP.TYPE_DOUBLE
        f = smp.field.add()
        f.name, f.number, f.label, f.type = "timestamp", 2, FDP.LABEL_OPTIONAL, FDP.TYPE_INT64

        ts = fdp.message_type.add()
        ts.name = "TimeSeries"
        f = ts.field.add()
        f.name, f.number, f.label, f.type = "labels", 1, FDP.LABEL_REPEATED, FDP.TYPE_MESSAGE
        f.type_name = ".prometheus.Label"
        f = ts.field.add()
        f.name, f.number, f.label, f.type = "samples", 2, FDP.LABEL_REPEATED, FDP.TYPE_MESSAGE
        f.type_name = ".prometheus.Sample"

        wr = fdp.message_type.add()
        wr.name = "WriteRequest"
        f = wr.field.add()
        f.name, f.number, f.label, f.type = "timeseries", 1, FDP.LABEL_REPEATED, FDP.TYPE_MESSAGE
        f.type_name = ".prometheus.TimeSeries"

        pool = descriptor_pool.DescriptorPool()
        pool.Add(fdp)
        desc = pool.FindMessageTypeByName("prometheus.WriteRequest")
        _WRITE_REQUEST_CLS = message_factory.GetMessageClass(desc)
        return _WRITE_REQUEST_CLS


@register_source("prometheus_rw")
class PrometheusRWSource(BaseSource):
    """Accept Prometheus remote_write payloads forwarded from the daemon.

    Uses the same global webhook registry as WebhookSource.
    Snappy-decompresses and decodes the protobuf WriteRequest,
    converting each TimeSeries to a dict of {labels, samples}.

    Config:
        path (str): URL path segment. Default "prom-rw".
        secret (str, optional): Bearer token for auth.

    The registered registry queue is bounded by count and bytes
    (``TRAM_SOURCE_BRIDGE_MAX_COUNT`` / ``TRAM_SOURCE_BRIDGE_MAX_BYTES``);
    the webhook router's ``put_nowait`` turns overflow into an explicit
    HTTP 503 — never a silent drop (V18-01 §9 / plan F).
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.path: str = config.get("path", "prom-rw").lstrip("/")
        self.secret: str | None = config.get("secret")
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def _check_deps(self):
        missing = []
        try:
            import snappy  # noqa: F401
        except ImportError:
            try:
                import cramjam  # noqa: F401
            except ImportError:
                missing.append("python-snappy or cramjam")
        try:
            import google.protobuf  # noqa: F401
        except ImportError:
            missing.append("protobuf")
        if missing:
            raise SourceError(
                f"PrometheusRW source requires: {', '.join(missing)} — "
                "install with: pip install tram[prometheus_rw]"
            )

    @staticmethod
    def _snappy_uncompressed_length(data: bytes) -> int | None:
        """Read Snappy's leading varint uncompressed length without allocating."""
        length = 0
        shift = 0
        for idx, b in enumerate(data[:5]):
            length |= (b & 0x7F) << shift
            if not (b & 0x80):
                return length
            shift += 7
            if idx == 4:
                return None
        return None

    def _max_decompressed_bytes(self) -> int:
        import os

        raw = self.config.get("max_decompressed_bytes")
        if raw is None:
            raw = os.environ.get("TRAM_PROMETHEUS_RW_MAX_DECOMPRESSED_BYTES", "33554432")
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            limit = 33554432
        return max(limit, 1)

    def _decompress(self, data: bytes) -> bytes:
        limit = self._max_decompressed_bytes()
        declared = self._snappy_uncompressed_length(data)
        if declared is not None and declared > limit:
            raise SourceError(
                f"PrometheusRW snappy payload uncompressed size ({declared} bytes) "
                f"exceeds limit ({limit} bytes)"
            )
        decompressed: bytes | None = None
        try:
            import snappy
            decompressed = snappy.decompress(data)
        except ImportError:
            pass
        if decompressed is None:
            try:
                import cramjam
                decompressed = bytes(cramjam.snappy.decompress(data))
            except ImportError:
                pass
        if decompressed is None:
            raise SourceError("No snappy library available")
        if len(decompressed) > limit:
            raise SourceError(
                f"PrometheusRW snappy payload decompressed size ({len(decompressed)} bytes) "
                f"exceeds limit ({limit} bytes)"
            )
        return decompressed

    def _decode_write_request(self, data: bytes) -> list[dict]:
        """Decode a Prometheus WriteRequest protobuf into list of dicts."""
        try:
            WriteRequest = _get_write_request_cls()
            msg = WriteRequest()
            msg.ParseFromString(data)

            records = []
            for ts in msg.timeseries:
                labels = {lbl.name: lbl.value for lbl in ts.labels}
                for sample in ts.samples:
                    records.append({
                        **labels,
                        "__value__": sample.value,
                        "__timestamp_ms__": sample.timestamp,
                    })
            return records
        except Exception as exc:
            logger.warning("Proto decode failed, yielding raw: %s", exc)
            return [{"raw": data.hex()}]

    def test_connection(self) -> dict:
        path = self.config.get("path", "prom-rw").lstrip("/")
        return {"ok": True, "latency_ms": None, "detail": f"Local HTTP listener at /webhooks/{path}"}

    def read_batches(self) -> Generator[tuple[DecodedBatch, dict]]:
        """Yield pre-decoded ``(DecodedBatch, meta)`` pairs without JSON re-encoding."""
        self._check_deps()

        import queue

        from tram.connectors.webhook import _WEBHOOK_SECRETS
        from tram.connectors.webhook.source import _REGISTRY_LOCK, _WEBHOOK_REGISTRY

        q: BoundedBridgeQueue = BoundedBridgeQueue(
            max_count=source_bridge_max_count(),
            max_bytes=source_bridge_max_bytes(),
        )
        self._stop_event.clear()
        with _REGISTRY_LOCK:
            _WEBHOOK_REGISTRY[self.path] = q
            if self.secret:
                _WEBHOOK_SECRETS[self.path] = self.secret
            else:
                _WEBHOOK_SECRETS.pop(self.path, None)

        try:
            while not self._stop_event.is_set():
                try:
                    body, meta = q.get(timeout=1.0)
                    try:
                        decompressed = self._decompress(body)
                        records = self._decode_write_request(decompressed)
                    except Exception as exc:
                        logger.warning("PrometheusRW decode error: %s", exc)
                        continue

                    yield DecodedBatch(records=records, raw_bytes_len=len(body)), {
                        **meta,
                        "source": "prometheus_rw",
                    }
                except queue.Empty:
                    continue
        finally:
            with _REGISTRY_LOCK:
                _WEBHOOK_REGISTRY.pop(self.path, None)
                _WEBHOOK_SECRETS.pop(self.path, None)

    def read(self) -> Generator[tuple[bytes, dict]]:
        for batch, meta in self.read_batches():
            yield json.dumps(batch.records).encode("utf-8"), meta
