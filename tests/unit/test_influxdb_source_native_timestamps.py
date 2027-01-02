"""Finite annotated-CSV results through the real optional InfluxDB SDK."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from typer.testing import CliRunner

from tram.cli.main import app
from tram.connectors.influxdb.source import InfluxDbSource

# These expected rows are independent of the SDK/connector's decoding.
PLAIN_ROWS = [
    {"result": "_result", "table": 0, "_measurement": "synthetic_sensor",
     "_field": "temp", "_value": 22.25, "healthy": True, "sensor": "alpha", "sequence": 0},
    {"result": "_result", "table": 0, "_measurement": "synthetic_sensor",
     "_field": "temp", "_value": 18.5, "healthy": False, "sensor": "alpha", "sequence": 1},
    {"result": "_result", "table": 1, "_measurement": "synthetic_sensor",
     "_field": "humidity", "_value": 51.25, "healthy": True, "sensor": "beta", "sequence": 2},
]
PLAIN_SHA256 = "33866e4f2086d8e9dd6096d38b6d4ae4bbac6dbfe677724d34b840d296d71bfc"
WIRE_TIMESTAMPS = [
    ("2026-01-02T03:04:05.123456Z", "2026-01-02T09:04:05.500000+05:30"),
    ("2026-01-02T03:04:06Z", "2026-01-01T22:04:06-05:00"),
    ("2026-01-02T08:34:07+05:30", "2026-01-02T03:04:07Z"),
]
EXPECTED_TIMESTAMPS = [
    ("2026-01-02T03:04:05.123456+00:00", "2026-01-02T09:04:05.500000+05:30"),
    ("2026-01-02T03:04:06+00:00", "2026-01-01T22:04:06-05:00"),
    ("2026-01-02T08:34:07+05:30", "2026-01-02T03:04:07+00:00"),
]
QUERY_BASE = (
    'from(bucket: "synthetic") |> range(start: -1h)'
    ' |> filter(fn: (r) => r._measurement == "synthetic_sensor")'
)


def flux_fixture(timestamps: bool) -> tuple[str, bytes, list[dict]]:
    columns = list(PLAIN_ROWS[0])
    datatypes = ["string", "long", "string", "string", "double", "boolean", "string", "long"]
    groups = ["false", "false", "true", "true", "false", "false", "true", "false"]
    if timestamps:
        columns += ["_time", "observed_at", "timestamp_text"]
        datatypes += ["dateTime:RFC3339", "dateTime:RFC3339", "string"]
        groups += ["false", "false", "false"]
    query = QUERY_BASE + ' |> keep(columns: [' + ",".join(json.dumps(k) for k in columns[2:]) + "])"
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["#datatype", *datatypes])
    writer.writerow(["#group", *groups])
    writer.writerow(["#default", "_result", *([""] * (len(columns) - 1))])
    writer.writerow(["", *columns])
    expected = []
    for i, row in enumerate(PLAIN_ROWS):
        csv_row = ["", row["table"], row["_measurement"], row["_field"], row["_value"],
                   str(row["healthy"]).lower(), row["sensor"], row["sequence"]]
        result = dict(row)
        if timestamps:
            wire_time, wire_observed = WIRE_TIMESTAMPS[i]
            csv_row += [wire_time, wire_observed, wire_time]
            time, observed = EXPECTED_TIMESTAMPS[i]
            result.update(_time=time, observed_at=observed, timestamp_text=wire_time)
        writer.writerow(["", *csv_row])
        expected.append(result)
    return query, stream.getvalue().encode(), expected


@contextmanager
def flux_endpoint(body: bytes):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, json.loads(raw)))
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


def source_config(url: str, query: str) -> dict:
    return {"url": url, "org": "offline-synthetic", "token": "fictional-fixture",
            "query": query, "timeout": 4}


def assert_requests(requests, query, count):
    assert len(requests) == count
    for path, payload in requests:
        target = urlsplit(path)
        assert target.path == "/api/v2/query"
        assert parse_qs(target.query)["org"] == ["offline-synthetic"]
        assert payload["query"] == query


@pytest.mark.parametrize("timestamps", [False, True], ids=["primitive", "native-timestamps"])
def test_real_sdk_source_preserves_typed_rows_and_close(timestamps):
    sdk = pytest.importorskip("influxdb_client")
    query, wire, expected = flux_fixture(timestamps)
    with flux_endpoint(wire) as (url, requests):
        config = source_config(url, query)
        with sdk.InfluxDBClient(url=url, org=config["org"], token=config["token"],
                               timeout=4000) as client:
            tables = client.query_api().query(query)
            assert [len(table.records) for table in tables] == [2, 1]
            native = [record.values for table in tables for record in table.records]
        for index, row in enumerate(native):
            assert type(row["table"]) is int
            assert type(row["_value"]) is float
            assert type(row["healthy"]) is bool
            assert type(row["sequence"]) is int
            if timestamps:
                for column in ("_time", "observed_at"):
                    assert isinstance(row[column], datetime)
                    assert row[column].utcoffset() is not None
                    assert row[column].isoformat() == expected[index][column]
                assert type(row["timestamp_text"]) is str
                assert row["timestamp_text"] == WIRE_TIMESTAMPS[index][0]

        # Observe the real normal close without replacing SDK behavior.
        close = sdk.InfluxDBClient.close.__code__
        events = []
        previous = sys.getprofile()

        def observe(frame, event, _arg):
            if frame.f_code is close and event in ("call", "return"):
                events.append(event)

        try:
            sys.setprofile(observe)
            items = list(InfluxDbSource(config).read())
        finally:
            sys.setprofile(previous)
        assert events == ["call", "return"]
        assert len(items) == 1
        raw, meta = items[0]
        assert meta == {"source_query": query, "row_count": 3}
        assert raw == json.dumps(expected).encode()
        assert json.loads(raw) == expected
        if not timestamps:
            assert len(raw) == 474
            assert hashlib.sha256(raw).hexdigest() == PLAIN_SHA256
        assert_requests(requests, query, 2)


@pytest.mark.parametrize("timestamps", [False, True], ids=["primitive", "native-timestamps"])
def test_cli_real_flux_source_to_local_json(timestamps, tmp_path, monkeypatch):
    pytest.importorskip("influxdb_client")
    query, wire, expected = flux_fixture(timestamps)
    monkeypatch.setenv("TRAM_STATE_DIR", str(tmp_path / "state"))
    with flux_endpoint(wire) as (url, requests):
        output = tmp_path / "out"
        document = {"version": "1", "pipeline": {
            "name": "influx-source-check", "enabled": False, "schedule": {"type": "manual"},
            "source": {"type": "influxdb", **source_config(url, query)},
            "serializer_in": {"type": "json"}, "serializer_out": {"type": "json"},
            "sinks": [{"type": "local", "path": str(output), "file_mode": "single",
                       "filename_template": "checked.json"}], "on_error": "abort",
        }}
        config = tmp_path / "pipeline.yaml"
        config.write_text(yaml.safe_dump(document, sort_keys=False))
        result = CliRunner().invoke(app, ["run", str(config)])
        assert result.exit_code == 0, result.output
        assert "Completed: 3 records in, 3 out, 0 skipped" in result.output
        assert list(output.iterdir()) == [output / "checked.json"]
        raw = (output / "checked.json").read_bytes()
        assert json.loads(raw) == expected
        if not timestamps:
            assert len(raw) == 474
            assert hashlib.sha256(raw).hexdigest() == PLAIN_SHA256
        assert_requests(requests, query, 1)


@pytest.mark.parametrize("value", [datetime(2026, 1, 2, 3, 4, 5), object()],
                         ids=["naive-datetime", "arbitrary-object"])
def test_datetime_json_default_retains_stdlib_type_error(value):
    # A pure encoding contract, not an abnormal provider/query simulation.
    from tram.connectors.influxdb.source import _encode_flux_datetime

    with pytest.raises(TypeError) as original:
        json.dumps(value)
    with pytest.raises(TypeError) as actual:
        json.dumps(value, default=_encode_flux_datetime)
    assert str(actual.value) == str(original.value)
