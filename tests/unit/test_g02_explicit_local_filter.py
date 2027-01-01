"""Whole-file intentional filtering must not be confused with empty/unfinished input."""
from __future__ import annotations

import csv
import json
import multiprocessing
import os
import threading
from dataclasses import replace

import pytest

import tram.connectors  # noqa: F401
import tram.serializers  # noqa: F401
import tram.transforms  # noqa: F401
from tram.connectors.local.sink import LocalSink
from tram.connectors.local.source import LocalSource
from tram.models.pipeline import PipelineConfig
from tram.persistence.db import TramDB
from tram.persistence.file_tracker import ProcessedFileTracker
from tram.pipeline import process_sharding
from tram.pipeline.executor import PipelineExecutor
from tram.transforms.filter_rows import FilterRowsTransform


def _input(root, n=120, *, threshold=120, workers=1, tracking=False, move=True, **overrides):
    inp = root / "in"
    inp.mkdir()
    payload = b"".join(
        json.dumps({"id": i, "v": "p" * 98}, separators=(",", ":")).encode() + b"\n"
        for i in range(n)
    )
    file = inp / "source.ndjson"
    file.write_bytes(payload)
    cfg = dict(
        name="g02",
        process_workers=workers,
        on_error="abort",
        source=dict(
            type="local",
            path=str(inp),
            file_pattern="*.ndjson",
            skip_processed=tracking,
        ),
        serializer_in={"type": "ndjson"},
        serializer_out={"type": "csv"},
        transforms=[
            {"type": "filter", "condition": f"id >= {threshold}"},
            {"type": "project", "fields": {"id": "id", "payload": "v"}},
        ],
        sinks=[dict(type="local", path=str(root / "out"), filename_template="result.csv")],
    )
    if move:
        cfg["source"]["move_after_read"] = str(root / "done")
    cfg.update(overrides)
    return cfg, file, payload


def _trace(monkeypatch):
    trace = []
    ack = LocalSource.ack
    finalize = LocalSource.finalize
    hook = LocalSink.finalize_source
    commit = LocalSink.commit

    def tracked_ack(self, meta, reason):
        result = ack(self, meta, reason)
        trace.append(("ack", str(reason)))
        return result

    def tracked_finalize(self, meta, *, success):
        result = finalize(self, meta, success=success)
        trace.append(("source-finalize", success))
        return result

    def tracked_hook(self, meta, success):
        result = hook(self, meta, success)
        trace.append(("sink-finalize", success))
        return result

    def tracked_commit(self, **kwargs):
        result = commit(self, **kwargs)
        trace.append(("commit", result.confirmed))
        return result

    monkeypatch.setattr(LocalSource, "ack", tracked_ack)
    monkeypatch.setattr(LocalSource, "finalize", tracked_finalize)
    monkeypatch.setattr(LocalSink, "finalize_source", tracked_hook)
    monkeypatch.setattr(LocalSink, "commit", tracked_commit)
    return trace


def _run(config, **kwargs):
    # A fresh executor for each run, same only where durable storage is selected.
    executor = PipelineExecutor(**kwargs)
    return executor.batch_run(PipelineConfig(**config))


@pytest.fixture(autouse=True)
def _portable_spawn_only_if_requested(monkeypatch):
    # Hosted Linux CI must not set this: its test covers the normal native
    # context. The local restricted executor cannot start forkserver.
    if os.environ.get("G02_TEST_PORTABLE_SPAWN") == "1":
        monkeypatch.setattr(process_sharding, "_get_mp_context", lambda: multiprocessing.get_context("spawn"))


@pytest.mark.parametrize("workers,n", [(1, 120), (2, 120), (1, 1), (2, 1)])
@pytest.mark.parametrize("project", [False, True])
def test_whole_file_filter_consumed_without_output(tmp_path, monkeypatch, workers, n, project):
    cfg, source, raw = _input(tmp_path, n, threshold=n, workers=workers)
    if not project:
        cfg["transforms"].pop()
    trace = _trace(monkeypatch)
    result = _run(cfg)
    assert result.status.value == "success"
    assert (result.records_in, result.records_out) == (n, 0)
    assert trace == [
        ("commit", True), ("sink-finalize", True), ("ack", "filtered"),
        ("source-finalize", True), ("commit", True),
    ]
    assert not source.exists()
    assert (tmp_path / "done" / source.name).read_bytes() == raw
    assert not list((tmp_path / "out").glob("*"))
    trace.clear()
    again = _run(cfg)
    assert again.records_in == again.records_out == 0
    assert not [step for step in trace if step[0] == "ack"]


@pytest.mark.parametrize("workers", [1, 2])
def test_filtered_marked_in_persistent_tracker_once(tmp_path, monkeypatch, workers):
    cfg, source, raw = _input(tmp_path, workers=workers, tracking=True, move=False)
    trace = _trace(monkeypatch)
    with_db = "sqlite:///" + str(tmp_path / "ledger.db")
    db = TramDB(with_db)
    try:
        first = _run(cfg, file_tracker=ProcessedFileTracker(db))
        assert first.records_in == 120 and first.records_out == 0
        assert db.is_processed("g02", f"local:{source.parent}", str(source))
    finally:
        db.close()
    # Reinitialize both tracker and storage handle, not simply cached check.
    db = TramDB(with_db)
    try:
        second = _run(cfg, file_tracker=ProcessedFileTracker(db))
        assert second.records_in == second.records_out == 0
    finally:
        db.close()
    assert [step for step in trace if step[0] == "ack"] == [("ack", "filtered")]
    assert source.read_bytes() == raw


@pytest.mark.parametrize("workers", [1, 2])
def test_first_shard_empty_survivors_delivered_once(tmp_path, monkeypatch, workers):
    cfg, source, raw = _input(tmp_path, threshold=90, workers=workers)
    trace = _trace(monkeypatch)
    result = _run(cfg)
    assert (result.records_in, result.records_out) == (120, 30)
    with (tmp_path / "out" / "result.csv").open(newline="") as f:
        assert list(csv.DictReader(f)) == [{"id": str(i), "payload": "p" * 98} for i in range(90, 120)]
    assert [step for step in trace if step[0] == "ack"] == [("ack", "delivered")]
    assert (tmp_path / "done" / source.name).read_bytes() == raw


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("empty_file", [False, True])
def test_real_empty_source_never_acked(tmp_path, monkeypatch, workers, empty_file):
    cfg, source, _ = _input(tmp_path, 0, workers=workers)
    if not empty_file:
        source.unlink()
    trace = _trace(monkeypatch)
    result = _run(cfg)
    assert result.records_in == result.records_out == 0
    assert not [step for step in trace if step[0] == "ack"]
    assert source.exists() is empty_file


@pytest.mark.parametrize("fault", ["unconfirmed", "hook", "parse", "predicate"])
def test_failed_filter_proof_retains_file(tmp_path, monkeypatch, fault):
    cfg, source, raw = _input(tmp_path)
    trace = _trace(monkeypatch)
    if fault == "unconfirmed":
        commit = LocalSink.commit

        def reject(self, **kwargs):
            return replace(commit(self, **kwargs), confirmed=False)

        monkeypatch.setattr(LocalSink, "commit", reject)
    elif fault == "hook":
        def bad_hook(*args, **kwargs):
            raise OSError("injected finalize failure")

        monkeypatch.setattr(LocalSink, "finalize_source", bad_hook)
    elif fault == "parse":
        raw += b"invalid JSON\n"
        source.write_bytes(raw)
    else:
        cfg["transforms"][0]["condition"] = "missing > 0"
    result = _run(cfg)
    assert source.read_bytes() == raw
    assert not [step for step in trace if step[0] == "ack"]
    assert not (tmp_path / "done").exists()
    if fault != "hook":
        assert result.status.value != "success"


@pytest.mark.parametrize("mode", ["batch-limit", "cooperative-stop"])
def test_first_filtered_chunk_does_not_consume_partial_file(tmp_path, monkeypatch, mode):
    cfg, source, raw = _input(tmp_path, threshold=90)
    cfg["source"]["mmap_chunk_bytes"] = 512
    trace = _trace(monkeypatch)
    stop = threading.Event()
    kwargs = {}
    if mode == "batch-limit":
        cfg["batch_size"] = 2
    else:
        read = LocalSource.read

        def controlled(self):
            for i, item in enumerate(read(self)):
                if i == 1:
                    stop.set()
                yield item

        monkeypatch.setattr(LocalSource, "read", controlled)
        kwargs["stop_event"] = stop
    result = PipelineExecutor().batch_run(PipelineConfig(**cfg), **kwargs)
    assert 0 < result.records_in < 90
    assert result.records_out == 0
    assert source.read_bytes() == raw
    assert not [step for step in trace if step[0] == "ack"]


def test_unrecognized_filter_subclass_does_not_prove_consumption(tmp_path, monkeypatch):
    cfg, source, raw = _input(tmp_path)
    trace = _trace(monkeypatch)

    class UnknownFilter(FilterRowsTransform):
        pass

    executor = PipelineExecutor()
    monkeypatch.setattr(executor, "_build_transforms", lambda _: [UnknownFilter({"condition": "id >= 120"})])
    result = executor.batch_run(PipelineConfig(**cfg))
    assert result.records_in == 120 and result.records_out == 0
    assert source.read_bytes() == raw
    assert not [step for step in trace if step[0] == "ack"]


def test_stateful_delayed_output_not_intentional_filter(tmp_path, monkeypatch):
    cfg, source, _ = _input(tmp_path, 1)
    raw = b'{"id":0,"v":1,"timestamp":"2026-12-01T00:01:00Z"}\n'
    source.write_bytes(raw)
    cfg["transforms"] = [
        {"type": "window_aggregate", "window_seconds": 900, "operations": {"ct": "count:v"},
         "timestamp_field": ["timestamp"], "group_by": [], "flush_on_close": False},
    ]
    trace = _trace(monkeypatch)
    result = _run(cfg)
    assert result.records_in == 1 and result.records_out == 0
    assert source.read_bytes() == raw
    assert not [step for step in trace if step[0] == "ack"]


def test_observed_next_unit_closes_proven_filter_only(tmp_path, monkeypatch):
    cfg, source, raw = _input(tmp_path, n=2, threshold=90)
    second = source.with_name("z.ndjson")
    second_raw = b'{"id":91,"v":"z"}\n'
    second.write_bytes(second_raw)
    trace = _trace(monkeypatch)
    result = _run(cfg)
    assert (result.records_in, result.records_out) == (3, 1)
    assert [step for step in trace if step[0] == "ack"] == [("ack", "filtered"), ("ack", "delivered")]
    assert (tmp_path / "done" / source.name).read_bytes() == raw
    assert (tmp_path / "done" / second.name).read_bytes() == second_raw
    with (tmp_path / "out" / "result.csv").open(newline="") as f:
        assert list(csv.DictReader(f)) == [{"id": "91", "payload": "z"}]


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("minimum", [90, 120])
def test_strict_manager_tracker_and_checkpoint_receipts(tmp_path, monkeypatch, workers, minimum):
    """Real worker clients and manager routes; no remote network or credentials."""
    import sqlite3

    import httpx
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tram.agent.file_tracker_client import HttpFileTracker
    from tram.api.routers.internal import router
    from tram.pipeline.executor import CheckpointClient

    cfg, source, raw = _input(
        tmp_path, threshold=minimum, workers=workers, tracking=True, move=False,
        delivery={"contract": "strict"},
    )
    trace = _trace(monkeypatch)
    db_path = tmp_path / "manager.db"
    calls = []
    for attempt in [1, 2]:
        app = FastAPI()
        app.include_router(router)
        db = TramDB("sqlite:///" + str(db_path))
        app.state.db = db
        with TestClient(app) as client:
            def request_to_asgi(request):
                response = client.request(
                    request.method, request.url.path,
                    content=request.content, headers=dict(request.headers),
                )
                calls.append((request.url.path, response.status_code))
                return httpx.Response(
                    response.status_code, content=response.content,
                    headers=dict(response.headers), request=request,
                )

            tracker = HttpFileTracker(
                "http://isolated-manager.invalid",
                transport=httpx.MockTransport(request_to_asgi),
            )
            cp = CheckpointClient(
                "http://isolated-manager.invalid", generation=1,
                attempt_id=f"attempt-{attempt}", transport=httpx.MockTransport(request_to_asgi),
            )
            try:
                executor = PipelineExecutor(file_tracker=tracker, checkpoint_client=cp)
                result = executor.batch_run(
                    PipelineConfig(**cfg), run_id=f"run-{attempt}", config_sha256="g02-test",
                )
                assert result.status.value == "success"
                assert result.records_in == (120 if attempt == 1 else 0)
                assert result.records_out == (120 - minimum if attempt == 1 else 0)
            finally:
                tracker.close()
                db.close()
        # Inspect the manager's persisted state independently of the client's ACK/cache.
        with sqlite3.connect(db_path) as ledger:
            assert ledger.execute("select count(*) from processed_files").fetchone()[0] == 1
            checkpoints = ledger.execute("select count(*) from delivery_checkpoints").fetchone()[0]
            assert checkpoints == (0 if minimum == 120 else 1)
    assert source.read_bytes() == raw
    assert all(code == 200 for _, code in calls)
    assert [step for step in trace if step[0] == "ack"] == [
        ("ack", "filtered" if minimum == 120 else "delivered")
    ]
    assert sum(path == "/api/internal/checkpoint" for path, _ in calls) == (0 if minimum == 120 else 1)
