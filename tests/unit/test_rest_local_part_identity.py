"""Paginated REST JSON Local naming and consumer identity regressions."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import yaml
from typer.testing import CliRunner

from tram.cli.main import app
from tram.connectors import file_sink_common
from tram.models.pipeline import LocalSinkConfig, PipelineConfig
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.linter import lint
from tram.pipeline.loader import load_pipeline_from_yaml

LEGACY = "{pipeline}_{timestamp}.bin"
RESOLVED = "{pipeline}_{run_id}_{part}.bin"
RUN_ID = "12345678-1234-4123-8123-123456789abc"
OMIT = object()


def document(path, *, url="http://127.0.0.1:1/rows", paginate=True,
             template=OMIT, overwrite=OMIT, singular=False):
    sink = {"type": "local", "path": str(path)}
    if template is not OMIT:
        sink["filename_template"] = template
    if overwrite is not OMIT:
        sink["overwrite"] = overwrite
    return {
        "name": "page-pipe",
        "enabled": False,
        "schedule": {"type": "manual"},
        "source": {"type": "rest", "url": url, "paginate": paginate, "page_size": 2},
        "serializer_in": {"type": "json"},
        **({"sink": sink} if singular else {"sinks": [sink]}),
    }


def parse(raw):
    return load_pipeline_from_yaml(yaml.safe_dump(raw))


@pytest.mark.parametrize("singular", [False, True])
@pytest.mark.parametrize("overwrite", [OMIT, True, False])
@pytest.mark.parametrize("template", [OMIT, LEGACY, "chosen.json", "{run_id}_{part}.json"])
def test_resolved_only_when_omitted_and_serialized(tmp_path, singular, overwrite, template):
    raw = document(tmp_path, singular=singular, template=template, overwrite=overwrite)
    cfg = parse(raw)
    expected = RESOLVED if template is OMIT else template
    assert cfg.sinks[0].filename_template == expected
    assert cfg.sinks[0].file_mode == "single"
    assert cfg.sinks[0].overwrite == (True if overwrite is OMIT else overwrite)
    for exclude_unset in (False, True):
        saved = cfg.model_dump(mode="json", exclude_unset=exclude_unset)
        assert saved["sinks"][0]["filename_template"] == expected
        assert parse(saved).sinks[0].filename_template == expected
    if singular:
        assert cfg.sink is cfg.sinks[0]


def test_does_not_mutate_callers_nested_sink(tmp_path):
    original = LocalSinkConfig(type="local", path=str(tmp_path))
    raw = document(tmp_path)
    raw["sinks"] = [original]
    cfg = PipelineConfig.model_validate(raw)
    assert cfg.sinks[0].filename_template == RESOLVED
    assert original.filename_template == LEGACY
    assert original.file_mode == "append"
    assert "filename_template" not in original.model_fields_set


@pytest.mark.parametrize(("global_serializer", "local_serializer", "expected"), [
    (None, None, RESOLVED),
    ("json", None, RESOLVED),
    ("ndjson", "json", RESOLVED),
    ("csv", "json", RESOLVED),
    ("json", "ndjson", LEGACY),
    ("ndjson", None, LEGACY),
    ("csv", None, LEGACY),
])
def test_effective_serializer(tmp_path, global_serializer, local_serializer, expected):
    raw = document(tmp_path)
    if global_serializer:
        raw["serializer_out"] = {"type": global_serializer}
    if local_serializer:
        raw["sinks"][0]["serializer_out"] = {"type": local_serializer}
    assert parse(raw).sinks[0].filename_template == expected


@pytest.mark.parametrize("control", [
    "nonpaginated", "local-source", "explicit-old", "two-locals-same-path",
    "two-locals-different-paths", "local-dlq",
])
def test_unqualified_cases_preserve_legacy(tmp_path, control):
    raw = document(tmp_path)
    if control == "nonpaginated":
        raw["source"]["paginate"] = False
    elif control == "local-source":
        raw["source"] = {"type": "local", "path": str(tmp_path / "in")}
    elif control == "explicit-old":
        raw["sinks"][0]["filename_template"] = LEGACY
    elif control.startswith("two-locals"):
        loc = tmp_path if control.endswith("same-path") else tmp_path / "other"
        raw["sinks"].append({"type": "local", "path": str(loc)})
    elif control == "local-dlq":
        raw["dlq"] = {"type": "local", "path": str(tmp_path)}
    cfg = parse(raw)
    assert all(s.filename_template == LEGACY for s in cfg.sinks)
    findings = [f for f in lint(cfg) if f.rule_id == "L016"]
    expect_warning = control not in ("nonpaginated", "local-source")
    assert bool(findings) == expect_warning
    assert all(f.severity == "warning" for f in findings)


@pytest.mark.parametrize("schedule", [
    {"type": "manual"}, {"type": "interval", "interval_seconds": 60},
    {"type": "cron", "cron": "*/5 * * * *"},
])
def test_batch_schedule_and_nonlocal_fanout(tmp_path, schedule):
    raw = document(tmp_path)
    raw["schedule"] = schedule
    raw["sinks"].append({"type": "sftp", "host": "example.invalid",
                         "remote_path": "/fixture", "username": "fixture",
                         "password": "fixture"})
    cfg = parse(raw)
    assert cfg.sinks[0].filename_template == RESOLVED
    assert cfg.sinks[1].filename_template == LEGACY
    assert not [f for f in lint(cfg) if f.rule_id == "L016"]


@pytest.fixture
def source(monkeypatch):
    """Actual loopback HTTP; change only the filename clock and proxy routing."""
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(file_sink_common, "utc_now", lambda: datetime(2031, 2, 3, 4, 5, 6, tzinfo=UTC))
    requests_seen = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            params = parse_qs(u.query)
            offset = int(params.get("offset", ["0"])[0])
            limit = int(params.get("limit", ["5"])[0])
            seed = int(params.get("seed", ["0"])[0])
            status = 503 if u.path == "/late" and offset == 4 else 200
            data = [{"id": seed+i} for i in range(offset, min(offset+limit, 5))]
            body = json.dumps(data, separators=(",", ":")).encode() if status == 200 else b"unavailable"
            requests_seen.append((offset, status))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", requests_seen
    finally:
        srv.shutdown()
        thread.join(timeout=10)
        srv.server_close()


def read_parts(dest):
    """Independent consumer: decode actual files and group by run, not UUID ordering."""
    groups = {}
    for p in dest.iterdir():
        assert p.suffix == ".bin"
        pipeline, run, part = p.stem.rsplit("_", 2)
        assert pipeline == "page-pipe"
        groups.setdefault(run, []).append((int(part), p.read_bytes()))
    return {run: [(num, [r["id"] for r in json.loads(data)]) for num, data in sorted(parts)]
            for run, parts in groups.items()}


def execute(raw, *, run_id=RUN_ID):
    return PipelineExecutor().batch_run(parse(raw), run_id=run_id)


def test_cli_actual_page_survivors_and_receipt(tmp_path, source, monkeypatch):
    url, trace = source
    target = tmp_path / "out"
    raw = document(target, url=url+"/rows")
    path = tmp_path / "pipe.yml"
    path.write_text(yaml.safe_dump(raw))
    from tram.connectors.local.sink import LocalSink
    original = LocalSink.commit
    receipts = []
    def observe_commit(self, *args, **kwargs):
        receipt = original(self, *args, **kwargs)
        receipts.append(receipt.confirmed)
        return receipt
    monkeypatch.setattr(LocalSink, "commit", observe_commit)
    r = CliRunner().invoke(app, ["run", str(path)])
    assert r.exit_code == 0, r.output
    assert "5 records in, 5 out, 0 skipped" in r.output
    # Assert the consumer payload before the name convention: the tagged
    # baseline reports success but retains only [4].
    contents = [json.loads(p.read_bytes()) for p in target.iterdir()]
    assert sorted(r["id"] for data in contents for r in data) == list(range(5))
    assert list(read_parts(target).values()) == [[(1, [0, 1]), (2, [2, 3]), (3, [4])]]
    assert sum(f.stat().st_size for f in target.iterdir()) == 48
    assert trace == [(0, 200), (2, 200), (4, 200)]
    assert receipts == [True]


@pytest.mark.parametrize("overwrite", [True, False])
@pytest.mark.parametrize("template", [LEGACY, "chosen.json"])
def test_explicit_replacement_and_refusal(tmp_path, source, overwrite, template):
    url, _ = source
    raw = document(tmp_path, url=url+"/rows", template=template, overwrite=overwrite)
    result = execute(raw)
    paths = list(tmp_path.iterdir())
    assert len(paths) == 1
    expected = [4] if overwrite else [0, 1]
    assert [r["id"] for r in json.loads(paths[0].read_bytes())] == expected
    assert result.status.value == ("success" if overwrite else "partial")
    assert result.records_out == (5 if overwrite else 2)


@pytest.mark.parametrize("overwrite", [True, False])
def test_same_run_retry_existing_parts(tmp_path, source, overwrite):
    url, _ = source
    raw = document(tmp_path, url=url+"/rows", overwrite=overwrite)
    assert execute(raw).records_out == 5
    expected = {RUN_ID: [(1, [0, 1]), (2, [2, 3]), (3, [4])]}
    assert read_parts(tmp_path) == expected
    # Different payload under the same run ID proves this is replacement,
    # not deduplication, when overwrite is allowed.
    raw["source"]["params"] = {"seed": "10"}
    result = execute(raw)
    assert result.records_out == (5 if overwrite else 0)
    assert result.status.value == ("success" if overwrite else "partial")
    if overwrite:
        expected = {RUN_ID: [(1, [10, 11]), (2, [12, 13]), (3, [14])]}
    assert read_parts(tmp_path) == expected


def test_late_page_failure_new_run_retry_is_not_exactly_once(tmp_path, source):
    url, _ = source
    raw = document(tmp_path, url=url+"/late")
    first = execute(raw)
    assert first.status.value == "failed"
    assert first.records_out == 4
    assert read_parts(tmp_path) == {RUN_ID: [(1, [0, 1]), (2, [2, 3])]}
    raw["source"]["url"] = url+"/rows"
    second_id = "22345678-1234-4123-8123-123456789abc"
    second = execute(raw, run_id=second_id)
    assert second.status.value == "success"
    assert second.records_out == 5
    assert read_parts(tmp_path) == {
        RUN_ID: [(1, [0, 1]), (2, [2, 3])],
        second_id: [(1, [0, 1]), (2, [2, 3]), (3, [4])],
    }


def test_two_attempts_same_directory_and_clock(tmp_path, source):
    url, _ = source
    raw = document(tmp_path, url=url+"/rows")
    second = document(tmp_path, url=url+"/rows")
    second["source"]["params"] = {"seed": "10"}
    second_id = "22345678-1234-4123-8123-123456789abc"
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(execute, p, run_id=r) for p, r in [(raw, RUN_ID), (second, second_id)]]
        assert [j.result().records_out for j in jobs] == [5, 5]
    assert read_parts(tmp_path) == {
        RUN_ID: [(1, [0, 1]), (2, [2, 3]), (3, [4])],
        second_id: [(1, [10, 11]), (2, [12, 13]), (3, [14])],
    }


def test_nonpaginated_single_json_and_ndjson_unchanged(tmp_path, source):
    url, _ = source
    raw = document(tmp_path/"single", url=url+"/rows", paginate=False)
    assert execute(raw).records_out == 5
    file = tmp_path/"single"/"page-pipe_20310203T040506.bin"
    assert [r["id"] for r in json.loads(file.read_bytes())] == list(range(5))
    raw = document(tmp_path/"ndjson", url=url+"/rows")
    raw["serializer_out"] = {"type": "ndjson"}
    assert execute(raw).records_out == 5
    file = tmp_path/"ndjson"/"page-pipe_20310203T040506.bin"
    assert [json.loads(line)["id"] for line in file.read_text().splitlines()] == list(range(5))


@pytest.mark.parametrize("template", [OMIT, LEGACY])
def test_cli_lint_legacy_data_loss_warning(tmp_path, template):
    path = tmp_path / "pipeline.yaml"
    path.write_text(yaml.safe_dump(document(tmp_path / "dest", template=template)))
    r = CliRunner().invoke(app, ["validate", str(path), "--json"])
    assert r.exit_code == 0, r.output
    warnings = [f for f in json.loads(r.stdout)["findings"] if f["rule_id"] == "L016"]
    assert len(warnings) == int(template == LEGACY)
    if warnings:
        assert warnings[0]["severity"] == "warning"



@pytest.mark.parametrize("knobs", [
    {"pipelined_io": True},
    {"thread_workers": 2},
    {"record_chunk_size": 1},
])
def test_chunk_execution_variants(tmp_path, source, knobs):
    url, _ = source
    raw = document(tmp_path, url=url+"/rows")
    raw.update(knobs)
    result = execute(raw)
    assert result.status.value == "success"
    assert result.records_out == 5
    parts = read_parts(tmp_path)[RUN_ID]
    assert sorted(i for _, group in parts for i in group) == list(range(5))
    assert [n for n, _ in parts] == list(range(1, len(parts)+1))


@pytest.mark.parametrize("template", [OMIT, LEGACY])
def test_dry_run_api_reports_actual_legacy_warning(tmp_path, template):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tram.api.routers.pipelines import router

    api = FastAPI()
    api.include_router(router)
    raw = yaml.safe_dump(document(tmp_path / "unused", template=template))
    with TestClient(api) as client:
        response = client.post("/api/pipelines/dry-run", content=raw,
                               headers={"Content-Type": "text/plain"})
    assert response.status_code == 200, response.text
    assert response.json()["valid"]
    warnings = response.json().get("warnings", [])
    assert any("legacy second-resolution filename" in w for w in warnings) == (template == LEGACY)
