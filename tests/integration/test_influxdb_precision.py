"""Supported InfluxDB SDK precision contract, with a successful loopback recorder only.

Requires the optional influxdb extra. The listener records raw ordinary requests
and returns HTTP 204; it is not a database and proves no persistence.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from tram.cli.main import app
from tram.connectors.influxdb.sink import InfluxDbSink

TIMESTAMPS = {
    "ns": 1781523265123456789,
    "us": 1781523265123456,
    "ms": 1781523265123,
    "s": 1781523265,
}


@pytest.fixture
def recorder():
    pytest.importorskip("influxdb_client")
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            target = urlsplit(self.path)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((target.path, parse_qs(target.query), body))
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            server_thread.join()


def _config(url):
    return {
        "url": url, "token": "synthetic-only", "org": "qa-org", "bucket": "qa-bucket",
        "measurement": "room", "tag_fields": ["site"], "timestamp_field": "at",
    }


def _records(stamp):
    return [
        {"site": "east", "count": 7, "temp": 12.5, "at": stamp},
        {"site": "west", "count": 8, "temp": 13.5, "at": stamp + 1},
    ]


def _assert_request(requests, unit, expected_body):
    assert len(requests) == 1
    path, query, body = requests[0]
    assert path == "/api/v2/write"
    assert query == {"org": ["qa-org"], "bucket": ["qa-bucket"], "precision": [unit]}
    assert body == expected_body


def _expected_body(stamp):
    # This oracle is not built using SDK Point or the implementation under test.
    return (
        f"room,site=east count=7i,temp=12.5 {stamp}\n"
        f"room,site=west count=8i,temp=13.5 {stamp + 1}"
    ).encode()


@pytest.mark.parametrize("configured", ["ns", "us", "ms", "s", None])
def test_real_sdk_timestamp_precision(recorder, configured):
    url, requests = recorder
    config = _config(url)
    if configured is not None:
        config["precision"] = configured
    unit = configured or "ns"
    stamp = TIMESTAMPS[unit]
    sink = InfluxDbSink(config)
    try:
        sink.write(json.dumps(_records(stamp)).encode(), {"row_count": 2})
        _assert_request(requests, unit, _expected_body(stamp))
    finally:
        sink.close()


def test_real_sdk_without_timestamp_preserves_point_default(recorder):
    url, requests = recorder
    config = _config(url)
    config["precision"] = "ms"
    # No timestamp provided: the SDK's untouched Point defaults to ns and
    # emits no timestamp. Do not manufacture one or force its precision.
    sink = InfluxDbSink(config)
    try:
        sink.write(b'[{"site":"east","count":7},{"site":"west","count":8}]', {})
        _assert_request(requests, "ns", b"room,site=east count=7i\nroom,site=west count=8i")
    finally:
        sink.close()


def test_real_sdk_through_run_command(recorder, tmp_path):
    url, requests = recorder
    stamp = TIMESTAMPS["ms"]
    source = tmp_path / "source"
    source.mkdir()
    (source / "records.json").write_text(json.dumps(_records(stamp)))
    pipeline = tmp_path / "pipeline.yaml"
    # JSON is valid YAML; no quoting ambiguity or ambient configuration needed.
    pipeline.write_text(json.dumps({
        "pipeline": {
            "name": "influx-precision-test",
            "source": {"type": "local", "path": str(source)},
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "sink": {"type": "influxdb", **_config(url), "precision": "ms"},
        },
    }))
    result = CliRunner().invoke(app, ["run", str(pipeline)])
    assert result.exit_code == 0, result.output
    assert "Completed: 2 records in, 2 out, 0 skipped" in result.output
    _assert_request(requests, "ms", _expected_body(stamp))
