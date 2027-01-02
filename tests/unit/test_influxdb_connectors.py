"""Tests for InfluxDB source and sink connectors."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.influxdb.sink import InfluxDbSink
from tram.connectors.influxdb.source import InfluxDbSource
from tram.core.exceptions import SinkError, SourceError


class TestInfluxDbSource:
    def test_import_error_raises_source_error(self):
        with patch.dict(sys.modules, {"influxdb_client": None}):
            source = InfluxDbSource({"url": "http://localhost:8086", "token": "t", "org": "o", "query": "q"})
            with pytest.raises(SourceError, match="influxdb-client"):
                list(source.read())

    def test_query_returns_records(self):
        mock_record1 = MagicMock()
        mock_record1.values = {"_time": "2024-01-01", "_value": 42, "_field": "temp"}
        mock_record2 = MagicMock()
        mock_record2.values = {"_time": "2024-01-02", "_value": 43, "_field": "temp"}
        mock_table = MagicMock()
        mock_table.records = [mock_record1, mock_record2]
        mock_query_api = MagicMock()
        mock_query_api.query.return_value = [mock_table]
        mock_client_instance = MagicMock()
        mock_client_instance.query_api.return_value = mock_query_api
        mock_influx = MagicMock()
        mock_influx.InfluxDBClient.return_value = mock_client_instance

        with patch.dict(sys.modules, {"influxdb_client": mock_influx}):
            source = InfluxDbSource({"url": "http://localhost:8086", "token": "t", "org": "o", "query": 'from(bucket:"b")'})
            results = list(source.read())

        assert len(results) == 1
        data = json.loads(results[0][0])
        assert len(data) == 2

    def test_meta_has_row_count(self):
        mock_table = MagicMock()
        mock_table.records = [MagicMock(values={"x": 1})]
        mock_query_api = MagicMock()
        mock_query_api.query.return_value = [mock_table]
        mock_client_instance = MagicMock()
        mock_client_instance.query_api.return_value = mock_query_api
        mock_influx = MagicMock()
        mock_influx.InfluxDBClient.return_value = mock_client_instance

        with patch.dict(sys.modules, {"influxdb_client": mock_influx}):
            source = InfluxDbSource({"url": "http://localhost:8086", "token": "t", "org": "o", "query": "q"})
            _, meta = list(source.read())[0]

        assert meta["row_count"] == 1


class TestInfluxDbSink:
    def test_import_error_raises_sink_error(self):
        with patch.dict(sys.modules, {"influxdb_client": None}):
            sink = InfluxDbSink({"url": "http://localhost:8086", "token": "t", "org": "o", "bucket": "b", "measurement": "m"})
            with pytest.raises(SinkError, match="influxdb-client"):
                sink.write(b'[{"x":1}]', {})

    @pytest.mark.parametrize(
        ("configured", "expected"),
        [("ns", "ns"), ("us", "us"), ("ms", "ms"), ("s", "s"), (None, "ns"), ("unknown", "ns")],
    )
    def test_write_points_contract(self, configured, expected):
        """Strict optional-SDK double: documented names, ordered Points, exact write keyword."""
        calls = []
        sync = object()

        class Point:
            def __init__(self, measurement):
                self.measurement = measurement
                self.tags = {}
                self.fields = {}
                self.timestamp = None

            def tag(self, key, value):
                self.tags[key] = value
                return self

            def field(self, key, value):
                self.fields[key] = value
                return self

            def time(self, value, write_precision):
                self.timestamp = (value, write_precision)
                return self

        class WriteApi:
            def write(self, *, bucket, org, record, write_precision):
                calls.append((bucket, org, record, write_precision))

        class Client:
            def __init__(self, *, url, token, org, timeout):
                pass

            def write_api(self, *, write_options):
                assert write_options is sync
                return WriteApi()

            def close(self):
                pass

        # An unrestricted MagicMock would invent invalid enum attributes or
        # silently accept the wrong write keyword.
        mock_precision = SimpleNamespace(NS="ns", US="us", MS="ms", S="s")
        mock_influx = SimpleNamespace(
            Point=Point, WritePrecision=mock_precision, InfluxDBClient=Client
        )
        mock_write_module = SimpleNamespace(SYNCHRONOUS=sync)
        config = {
            "url": "http://127.0.0.1:1", "token": "synthetic", "org": "o",
            "bucket": "b", "measurement": "m", "tag_fields": ["site"],
            "timestamp_field": "at",
        }
        if configured is not None:
            config["precision"] = configured
        with patch.dict(sys.modules, {
            "influxdb_client": mock_influx,
            "influxdb_client.client": SimpleNamespace(write_api=mock_write_module),
            "influxdb_client.client.write_api": mock_write_module,
        }):
            sink = InfluxDbSink(config)
            try:
                sink.write(b'[{"site":"east","count":7,"at":101},{"site":"west","count":8,"at":102}]', {})
            finally:
                sink.close()
        assert len(calls) == 1
        bucket, org, points, precision = calls[0]
        assert (bucket, org, precision) == ("b", "o", expected)
        assert isinstance(points, list)
        assert [
            (p.measurement, p.tags, p.fields, p.timestamp) for p in points
        ] == [
            ("m", {"site": "east"}, {"count": 7}, (101, expected)),
            ("m", {"site": "west"}, {"count": 8}, (102, expected)),
        ]

    def test_empty_records_skipped(self):
        mock_influx = MagicMock()
        with patch.dict(sys.modules, {"influxdb_client": mock_influx}):
            sink = InfluxDbSink({
                "url": "http://localhost:8086", "token": "t", "org": "o",
                "bucket": "b", "measurement": "m",
            })
            sink.write(b'[]', {})
        mock_influx.InfluxDBClient.assert_not_called()
