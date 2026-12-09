"""InfluxDB sink connector — writes Points."""
from __future__ import annotations

import json
import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


@register_sink("influxdb")
class InfluxDbSink(BaseSink):
    """Write records as InfluxDB Points.

    Config keys:
        url             (str, required)
        token           (str, required)
        org             (str, required)
        bucket          (str, required)
        measurement     (str, required)
        tag_fields      (list[str], default [])   Fields to use as tags
        timestamp_field (str, optional)            Field to use as timestamp
        precision       (str, default "ns")        ns/us/ms/s
        timeout_ms      (int, default 30000)       HTTP client timeout in ms
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.url: str = config["url"]
        self.token: str = config["token"]
        self.org: str = config["org"]
        self.bucket: str = config["bucket"]
        self.measurement: str = config["measurement"]
        self.tag_fields: list[str] = config.get("tag_fields", [])
        self._tag_fields_set: frozenset[str] = frozenset(self.tag_fields)
        self.timestamp_field: str | None = config.get("timestamp_field")
        self.precision: str = config.get("precision", "ns")
        self.timeout_ms: int = int(config.get("timeout_ms", 30_000))
        self._client = None
        self._write_api = None
        self._client_lock = threading.Lock()

    def _get_write_api(self):
        if self._write_api is not None:
            return self._write_api
        with self._client_lock:
            if self._write_api is not None:
                return self._write_api
            try:
                from influxdb_client import InfluxDBClient
                from influxdb_client.client.write_api import SYNCHRONOUS
            except ImportError as exc:
                raise SinkError(
                    "InfluxDB sink requires influxdb-client — install with: pip install tram[influxdb]"
                ) from exc
            self._client = InfluxDBClient(
                url=self.url, token=self.token, org=self.org, timeout=self.timeout_ms
            )
            self._write_api = self._client.write_api(write_options=SYNCHRONOUS)
            return self._write_api

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
            self._write_api = None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

    def write(self, data: bytes, meta: dict) -> None:
        try:
            records = json.loads(data.decode())
        except Exception as exc:
            raise SinkError(f"InfluxDB sink: failed to parse input JSON: {exc}") from exc
        if not records:
            return
        try:
            from influxdb_client import Point, WritePrecision
        except ImportError as exc:
            raise SinkError(
                "InfluxDB sink requires influxdb-client — install with: pip install tram[influxdb]"
            ) from exc
        precision_map = {
            "ns": WritePrecision.NANOSECONDS,
            "us": WritePrecision.MICROSECONDS,
            "ms": WritePrecision.MILLISECONDS,
            "s": WritePrecision.SECONDS,
        }
        write_precision = precision_map.get(self.precision, WritePrecision.NANOSECONDS)
        try:
            write_api = self._get_write_api()
            tag_fields = self._tag_fields_set
            ts_field = self.timestamp_field
            measurement = self.measurement
            points = []
            for rec in records:
                p = Point(measurement)
                for k, v in rec.items():
                    if k == ts_field:
                        p = p.time(v, write_precision)
                    elif k in tag_fields:
                        p = p.tag(k, v)
                    else:
                        p = p.field(k, v)
                points.append(p)
            write_api.write(
                bucket=self.bucket, org=self.org, record=points, precision=write_precision
            )
            logger.info(
                "InfluxDB sink wrote points",
                extra={"bucket": self.bucket, "count": len(points)},
            )
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(f"InfluxDB write failed: {exc}") from exc
