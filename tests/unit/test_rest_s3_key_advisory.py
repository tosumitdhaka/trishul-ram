"""L017 advisory and actual paginated REST/S3 CLI behavior (offline only)."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tram.api.app import create_app
from tram.cli.main import app
from tram.connectors.s3 import sink as s3
from tram.core.config import AppConfig
from tram.core.exceptions import ConfigError
from tram.pipeline.linter import lint
from tram.pipeline.loader import load_pipeline_from_yaml

LEGACY = "{pipeline}_{timestamp}.bin"
LOCAL_COPY = "{pipeline}_{run_id}_{part}.bin"
FIXED = "chosen.json"
UNIQUE = "records/{field.id}.json"
OLD_KEY = "s3-smoke_20310203T040506.bin"
OMIT = object()
NOW = datetime(2031, 2, 3, 4, 5, 6, tzinfo=UTC)


def document(template=OMIT, *, paginate=True):
    sink = {"type": "s3", "bucket": "fixture", "endpoint_url": "http://127.0.0.1:9"}
    if template is not OMIT:
        sink["key_template"] = template
    return {
        "name": "s3-smoke",
        "enabled": False,
        "schedule": {"type": "manual"},
        "source": {
            "type": "rest", "url": "http://127.0.0.1:8/rows",
            "paginate": paginate, "page_size": 2,
        },
        "serializer_in": {"type": "json"},
        "sinks": [sink],
        "on_error": "abort",
    }


def encoded(raw, expanded=False):
    graph = {"pipeline": raw}
    if expanded:
        config = load_pipeline_from_yaml(yaml.safe_dump(graph))
        graph = {"pipeline": config.model_dump(mode="json")}
    return yaml.safe_dump(graph)


def cli_validate(file):
    # A fresh interpreter exercises the normal Typer/Rich CLI capture path
    # without CliRunner competing with the live pytest logging stream.
    script = """\
import socket
def blocked(*args, **kwargs):
    raise AssertionError("network not allowed")
socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = blocked
from tram.cli.main import app
app()
"""
    return subprocess.run(
        [sys.executable, "-c", script, "validate", str(file), "--json"],
        capture_output=True, text=True, check=False, timeout=60,
    )


def findings(text):
    return [f for f in lint(load_pipeline_from_yaml(text)) if f.rule_id == "L017"]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Never connect to the network or use an actual AWS environment/profile."""
    def no_network(*args, **kwargs):
        raise AssertionError("external network is not part of this fixture")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.chdir(tmp_path)
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ROLE_ARN",
              "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
              "AWS_CONTAINER_CREDENTIALS_FULL_URI", "TRAM_API_KEY", "TRAM_AUTH_USERS", "TRAM_AUTH_SECRET"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {
        "AWS_ACCESS_KEY_ID": "fixture", "AWS_SECRET_ACCESS_KEY": "fixture",
        "AWS_CONFIG_FILE": str(tmp_path / "no-config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "no-credentials"),
        "AWS_EC2_METADATA_DISABLED": "true", "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_MAX_ATTEMPTS": "1", "NO_PROXY": "*", "no_proxy": "*",
        "TRAM_DB_URL": f"sqlite:///{tmp_path / 'metadata.sqlite'}",
        "TRAM_PIPELINE_DIR": str(tmp_path / "unused"), "TRAM_MODE": "standalone",
        "TRAM_AUTH_MODE": "none", "TRAM_RELOAD_ON_START": "false",
    }.items():
        monkeypatch.setenv(k, v)


@pytest.mark.parametrize(("template", "warn"), [
    (OMIT, True), (LEGACY, True), (LOCAL_COPY, True),
    (FIXED, False), (UNIQUE, False), ("run/{run_id}.json", False),
])
@pytest.mark.parametrize("expanded", [False, True])
def test_l017_public_validate_is_advisory(tmp_path, template, warn, expanded):
    text = encoded(document(template), expanded)
    cfg = load_pipeline_from_yaml(text)
    before = cfg.model_dump(mode="json")
    warnings = findings(text)
    assert len(warnings) == int(warn)
    if warn:
        assert all(f.severity == "warning" for f in warnings)
        assert "replace earlier page objects" in warnings[0].message
        assert ("S3 currently renders {part} as 1" in warnings[0].message) == (template == LOCAL_COPY)
    lint(cfg)
    assert cfg.model_dump(mode="json") == before
    assert cfg.sinks[0].key_template == (LEGACY if template is OMIT else template)
    file = tmp_path / "config.yml"
    file.write_text(text)
    cli = cli_validate(file)
    assert cli.returncode == 0, cli.stdout + cli.stderr
    result = json.loads(cli.stdout)
    assert result["valid"] and result["errors"] == []
    assert [f["severity"] for f in result["findings"] if f["rule_id"] == "L017"] == (
        ["warning"] if warn else []
    )


@pytest.mark.parametrize("case", [
    "nonpaged", "other-source", "non-json-input", "non-json-global",
    "non-json-sink", "multi-target", "two-s3-targets", "s3-dlq", "gcs", "azure",
])
def test_l017_stays_within_tested_scope(case):
    raw = document(LEGACY)
    sink = raw["sinks"][0]
    if case == "nonpaged":
        raw["source"]["paginate"] = False
    elif case == "other-source":
        raw["source"] = {"type": "local", "path": "/unused"}
    elif case == "non-json-input":
        raw["serializer_in"] = {"type": "csv"}
    elif case == "non-json-global":
        raw["serializer_out"] = {"type": "ndjson"}
    elif case == "non-json-sink":
        sink["serializer_out"] = {"type": "ndjson"}
    elif case == "multi-target":
        raw["sinks"].append({"type": "local", "path": "/unused"})
    elif case == "two-s3-targets":
        raw["sinks"].append({**sink, "bucket": "other-fixture"})
    elif case == "s3-dlq":
        raw["dlq"] = dict(sink)
    elif case == "gcs":
        raw["sinks"] = [{"type": "gcs", "bucket": "fixture", "blob_template": LEGACY}]
    elif case == "azure":
        raw["sinks"] = [{"type": "azure_blob", "container": "fixture", "blob_template": LEGACY}]
    for expanded in (False, True):
        assert findings(encoded(raw, expanded)) == []


def test_l017_effective_sink_serializer_and_singular_shorthand():
    raw = document(LEGACY)
    raw["sink"] = raw.pop("sinks")[0]
    raw["serializer_out"] = {"type": "ndjson"}
    raw["sink"]["serializer_out"] = {"type": "json"}
    assert len(findings(encoded(raw))) == 1
    assert len(findings(encoded(raw, True))) == 1


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("template", [OMIT, LEGACY, FIXED])
def test_s3_overwrite_flag_is_still_invalid(tmp_path, template, flag):
    raw = document(template)
    raw["sinks"][0]["overwrite"] = flag
    text = encoded(raw)
    with pytest.raises(ConfigError, match="overwrite"):
        load_pipeline_from_yaml(text)
    file = tmp_path / "bad.yml"
    file.write_text(text)
    res = cli_validate(file)
    assert res.returncode == 1
    assert "overwrite" in json.loads(res.stdout)["errors"][0]


def api_warning(client, text, *, as_json):
    response = client.post("/api/pipelines/dry-run", **(
        {"json": {"yaml_text": text}} if as_json else
        {"content": text, "headers": {"content-type": "text/plain"}}
    ))
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["valid"], result
    return [w for w in result.get("warnings", []) if "replace earlier page objects" in w]


@pytest.mark.parametrize(("template", "warn"), [
    (OMIT, True), (LEGACY, True), (LOCAL_COPY, True), (FIXED, False), (UNIQUE, False),
])
@pytest.mark.parametrize("expanded", [False, True])
def test_api_save_reopen_preserves_key_and_warning(template, warn, expanded):
    text = encoded(document(template), expanded)
    expected = LEGACY if template is OMIT else template
    with TestClient(create_app(AppConfig.from_env())) as client:
        assert len(api_warning(client, text, as_json=False)) == int(warn)
        assert len(api_warning(client, text, as_json=True)) == int(warn)
        post = client.post("/api/pipelines", content=text, headers={"content-type": "text/plain"})
        assert post.status_code == 201, post.text
        update = client.put("/api/pipelines/s3-smoke", content=text + "# stored\n",
                            headers={"content-type": "text/plain"})
        assert update.status_code == 200, update.text
    # Independently construct the app against the same persistent SQLite.
    with TestClient(create_app(AppConfig.from_env())) as client:
        reopened = client.get("/api/pipelines/s3-smoke")
        assert reopened.status_code == 200, reopened.text
        stored = reopened.json()["yaml"]
        assert load_pipeline_from_yaml(stored).sinks[0].key_template == expected
        assert len(api_warning(client, stored, as_json=True)) == int(warn)
        state = client.app.state.controller.get("s3-smoke")
        assert state.yaml_text == text + "# stored\n"


class Recorder:
    """Latest-object semantics of a tiny synthetic unversioned bucket."""

    def __init__(self):
        self.keys: dict[str, bytes] = {}
        self.attempts: list[tuple[str, bytes]] = []

    def put(self, key, body):
        self.attempts.append((key, body))
        self.keys[key] = body


class EmptyResponse:
    def stream(self, *args, **kwargs):
        yield b""


@pytest.fixture(params=["recorded-client", "real-sdk"])
def recorder(monkeypatch, request):
    provider = Recorder()
    if request.param == "recorded-client":
        # The project's normal CI intentionally excludes the heavy S3 extra.
        # Exercise real CLI/REST/S3 sink up to the client boundary even there.
        def put_object(*, Bucket, Key, Body, ContentType):
            assert Bucket == "fixture" and ContentType == "application/json"
            provider.put(Key, Body)
            return {"ETag": '"fixture"'}

        mock = SimpleNamespace(put_object=put_object, close=lambda: None)
        monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *a, **kw: mock))
    else:
        boto3 = pytest.importorskip("boto3")
        from botocore.awsrequest import AWSResponse
        from botocore.httpsession import URLLib3Session

        monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)

        def send(self, request):
            url = urlsplit(request.url)
            assert url.netloc == "127.0.0.1:9" and request.method == "PUT"
            assert url.path.startswith("/fixture/") and not url.query
            assert all(str(k).lower() not in {"if-none-match", "if-match"} for k in request.headers)
            body = request.body.read() if hasattr(request.body, "read") else request.body
            provider.put(unquote(url.path.removeprefix("/fixture/")), body)
            return AWSResponse(request.url, 200, {"content-length": "0", "etag": '"fixture"'}, EmptyResponse())

        monkeypatch.setattr(URLLib3Session, "send", send)
    return provider


def body(ids, *, repeated=False):
    return json.dumps([
        {"group": "chosen", "id": i} if repeated else {"id": i} for i in ids
    ], separators=(",", ":")).encode()


@pytest.mark.parametrize(("template", "rows", "paginate", "expected_ids", "repeated"), [
    (OMIT, 7, True, [[6]], False),
    (LEGACY, 7, True, [[6]], False),
    (LOCAL_COPY, 5, True, [[4]], False),
    (FIXED, 5, True, [[4]], False),
    (UNIQUE, 5, True, [[0], [1], [2], [3], [4]], False),
    ("records/{field.group}.json", 5, True, [[4]], True),
    ("records/{field.group}.json", 5, True, [[4]], False),
    (OMIT, 5, False, [[0, 1, 2, 3, 4]], False),
])
@pytest.mark.parametrize("expanded", [False, True])
def test_cli_s3_key_and_body_contract_unchanged(
    tmp_path, monkeypatch, recorder, template, rows, paginate, expected_ids, repeated, expanded,
):
    receipts = []
    original_commit = s3.S3Sink.commit

    def observe_commit(instance, *args, **kwargs):
        receipt = original_commit(instance, *args, **kwargs)
        receipts.append((receipt.confirmed, receipt.tier.value))
        return receipt

    def source(self, request):
        assert str(request.url).startswith("http://127.0.0.1:8/rows")
        offset = int(request.url.params.get("offset", 0))
        limit = int(request.url.params.get("limit", rows))
        return httpx.Response(200, content=body(range(offset, min(rows, offset + limit)), repeated=repeated))

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", source)
    monkeypatch.setattr(s3, "utc_now", lambda: NOW)
    monkeypatch.setattr(s3.S3Sink, "commit", observe_commit)
    file = tmp_path / "pipeline.yml"
    file.write_text(encoded(document(template, paginate=paginate), expanded))
    cli = CliRunner().invoke(app, ["run", str(file)])
    assert cli.exit_code == 0, (cli.output, cli.exception)
    assert f"{rows} records in, {rows} out, 0 skipped" in cli.output
    assert receipts and all(r == (True, "remote_durable") for r in receipts)
    assert sorted(recorder.keys.values()) == sorted(body(ids, repeated=repeated) for ids in expected_ids)

    partitions = (
        [[i] for i in range(rows)] if template == UNIQUE else
        [list(range(i, min(i + 2, rows))) for i in range(0, rows, 2)] if paginate else
        [list(range(rows))]
    )
    assert [b for _, b in recorder.attempts] == [body(ids, repeated=repeated) for ids in partitions]
    if template is OMIT or template == LEGACY:
        assert set(recorder.keys) == {OLD_KEY}
    elif template == LOCAL_COPY:
        assert len(recorder.keys) == 1 and next(iter(recorder.keys)).endswith("_1.bin")
    elif template == FIXED:
        assert set(recorder.keys) == {FIXED}
    elif template == UNIQUE:
        assert set(recorder.keys) == {f"records/{i}.json" for i in range(rows)}
    else:
        assert set(recorder.keys) == ({"records/chosen.json"} if repeated else {"records/unknown.json"})
