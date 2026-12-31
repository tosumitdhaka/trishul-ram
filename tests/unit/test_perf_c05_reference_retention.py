"""Multi-file sharding retains ordering and failures while releasing retired work."""
import json
import threading
import weakref
from concurrent.futures import Future
from unittest.mock import Mock

import pytest

import tram.connectors  # noqa: F401
import tram.serializers  # noqa: F401
import tram.transforms  # noqa: F401
from scripts.perf.candidate import case_c05
from tram.connectors.local.sink import LocalSink
from tram.connectors.local.source import LocalSource
from tram.interfaces.base_source import DecodedBatch
from tram.models.pipeline import PipelineConfig
from tram.pipeline import process_sharding as ps
from tram.pipeline.executor import PipelineExecutor


def _run(tmp_path, monkeypatch, *, error=None, mutate=False):
    src, out, moved = (tmp_path / name for name in ("in", "out", "moved"))
    src.mkdir()
    expected = [json.dumps({"id": i}, separators=(",", ":")).encode() for i in range(5)]
    for i, data in enumerate(expected):
        (src / f"{i}.jsonl").write_bytes(data + b"\n")

    config = PipelineConfig(
        name="retention-test",
        process_workers=2,
        on_error="abort",
        source={
            "type": "local", "path": str(src), "file_pattern": "*.jsonl",
            "move_after_read": str(moved), "skip_processed": False,
        },
        serializer_in={"type": "ndjson"},
        serializer_out={"type": "ndjson"},
        transforms=[{"type": "filter", "condition": "id >= 0"}],
        sinks=[{"type": "local", "path": str(out), "filename_template": "{source_filename}.out"}],
    )
    trace, refs, live_at_write = [], [], []
    read, write, ack, finalize = LocalSource.read, LocalSink.write, LocalSource.ack, LocalSource.finalize
    native_commit = LocalSink.commit

    def tracked_read(self):
        for raw, meta in read(self):
            trace.append(("read", meta["source_filename"]))
            # A chunk_index makes the existing worker use the actual captured
            # bytes rather than its existing whole-file path shortcut.
            if mutate:
                meta["chunk_index"] = 0
            yield raw, meta
        trace.append(("scan-ended",))
        if error == "enumerate":
            raise RuntimeError("late enumeration error")
        if mutate:
            for p in src.glob("*.jsonl"):
                p.write_bytes(p.read_bytes().replace(b'"id":', b'"xx":'))

    class Pool:
        def __init__(self, **kwargs):
            assert kwargs["max_workers"] == 2
            trace.append(("pool",))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            trace.append(("pool-exit",))

        def submit(self, fn, task):
            i = len(refs)
            trace.append(("submit", task["meta"]["source_filename"]))
            if error == "submit" and i == 3:
                raise RuntimeError("late submit error")
            fut = Future()
            if error == "worker" and i == 2:
                fut.set_exception(RuntimeError("worker failed"))
            else:
                fut.set_result(fn(task))
            refs.append(weakref.ref(fut))
            return fut

    def tracked_write(self, data, meta):
        # Inline completed futures model deterministic retained references,
        # while using the real executor, worker function and sink.
        live_at_write.append(sum(r() is not None for r in refs))
        trace.append(("write", meta["source_filename"], data))
        return write(self, data, meta)

    def tracked_commit(self, **kwargs):
        receipt = native_commit(self, **kwargs)
        trace.append(("commit", receipt.confirmed))
        return receipt

    def tracked_ack(self, meta, disposition):
        trace.append(("ack", meta["source_filename"]))
        return ack(self, meta, disposition)

    def tracked_finalize(self, meta, *, success):
        trace.append(("finalize", meta["source_filename"], success))
        return finalize(self, meta, success=success)

    for obj, name, replacement in (
        (ps, "ProcessPoolExecutor", Pool),
        (LocalSource, "read", tracked_read),
        (LocalSink, "write", tracked_write),
        (LocalSink, "commit", tracked_commit),
        (LocalSource, "ack", tracked_ack),
        (LocalSource, "finalize", tracked_finalize),
    ):
        monkeypatch.setattr(obj, name, replacement)

    try:
        result = PipelineExecutor().batch_run(config)
    except RuntimeError as exc:
        assert error is not None
        result = exc
    return result, trace, live_at_write, expected, src, out, moved


@pytest.mark.parametrize("mutate", [False, True])
def test_retired_futures_release_in_original_order(tmp_path, monkeypatch, mutate):
    result, trace, live, expected, src, out, moved = _run(tmp_path, monkeypatch, mutate=mutate)
    assert result.status.value == "success", result.error
    assert result.records_in == result.records_out == 5
    # All reads, then all submissions, then the first output: unchanged even
    # with captured snapshots whose original source contents changed later.
    assert [evt[0] for evt in trace[:12]] == ["read"] * 5 + ["scan-ended", "pool"] + ["submit"] * 5
    assert [(e[1], e[2]) for e in trace if e[0] == "write"] == [
        (f"{i}.jsonl", data) for i, data in enumerate(expected)
    ]
    assert live == [4, 3, 2, 1, 0], "already consumed futures retained"
    assert [e for e in trace if e[0] == "ack"] == [("ack", f"{i}.jsonl") for i in range(5)]
    assert [e for e in trace if e[0] == "finalize"] == [
        ("finalize", f"{i}.jsonl", True) for i in range(5)
    ]
    assert sorted(p.name for p in moved.iterdir()) == [f"{i}.jsonl" for i in range(5)]
    assert not list(src.iterdir())
    assert [p.read_bytes() for p in sorted(out.iterdir())] == [data + b"\n" for data in expected]


@pytest.mark.parametrize("error", ["enumerate", "submit"])
def test_late_preoutput_error_preserves_no_early_receipts(tmp_path, monkeypatch, error):
    result, trace, _, _, src, out, moved = _run(tmp_path, monkeypatch, error=error)
    assert isinstance(result, RuntimeError)
    assert str(result) == ("late enumeration error" if error == "enumerate" else "late submit error")
    assert not [e for e in trace if e[0] in ("write", "ack", "finalize")]
    assert not list(out.glob("**/*"))
    assert not list(moved.glob("**/*"))
    assert len(list(src.iterdir())) == 5


def test_middle_worker_error_keeps_ordered_commits_and_retains_failed_input(tmp_path, monkeypatch):
    result, trace, live, expected, src, out, moved = _run(tmp_path, monkeypatch, error="worker")
    assert isinstance(result, RuntimeError) and str(result) == "worker failed"
    assert [(e[1], e[2]) for e in trace if e[0] == "write"] == [
        (f"{i}.jsonl", expected[i]) for i in range(2)
    ]
    assert [e for e in trace if e[0] == "ack"] == [("ack", f"{i}.jsonl") for i in range(2)]
    assert ("finalize", "2.jsonl", False) in trace
    assert sorted(p.name for p in moved.iterdir()) == ["0.jsonl", "1.jsonl"]
    assert sorted(p.name for p in src.iterdir()) == ["2.jsonl", "3.jsonl", "4.jsonl"]
    assert live == [4, 3]


def test_late_decoded_fallback_closes_iterator_without_submit_or_write(monkeypatch):
    trace = []

    class Mixed:
        def read(self):
            try:
                yield b'{"x":1}', {}
                yield DecodedBatch(records=[{"x": 2}], raw_bytes_len=1), {}
            finally:
                trace.append("closed")

    pool = Mock(side_effect=AssertionError("must not submit"))
    monkeypatch.setattr(ps, "ProcessPoolExecutor", pool)
    executor, sink = Mock(), Mock()
    handled = ps.run_batch_chunks_multiprocess(
        executor, Mock(), Mixed(), [(sink, None)], Mock(), Mock(), [], None, Mock()
    )
    assert handled is False
    assert trace == ["closed"]
    assert not pool.called
    assert not executor.mock_calls
    assert not sink.mock_calls


def test_stop_during_source_scan_then_restart_preserves_remaining_units(tmp_path, monkeypatch):
    src, dst, done = (tmp_path / name for name in ("stop-in", "stop-out", "stop-done"))
    src.mkdir()
    for i in range(4):
        (src / f"{i}.jsonl").write_bytes(f'{{"id":{i}}}\n'.encode())
    stop = threading.Event()
    first = True
    native_read, native_ack = LocalSource.read, LocalSource.ack
    acknowledged = []

    def controlled_read(self):
        for raw, meta in native_read(self):
            if first and meta["source_filename"] == "2.jsonl":
                stop.set()
            yield raw, meta

    def tracked_ack(self, meta, disposition):
        acknowledged.append(meta["source_filename"])
        return native_ack(self, meta, disposition)

    class InlinePool:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def submit(self, fn, task):
            future = Future()
            future.set_result(fn(task))
            return future

    monkeypatch.setattr(ps, "ProcessPoolExecutor", InlinePool)
    monkeypatch.setattr(LocalSource, "read", controlled_read)
    monkeypatch.setattr(LocalSource, "ack", tracked_ack)
    cfg = PipelineConfig(
        name="retention-stop-restart", process_workers=2, on_error="abort",
        source={"type": "local", "path": str(src), "file_pattern": "*.jsonl",
                "skip_processed": False, "move_after_read": str(done)},
        serializer_in={"type": "ndjson"}, serializer_out={"type": "ndjson"},
        transforms=[{"type": "filter", "condition": "id >= 0"}],
        sinks=[{"type": "local", "path": str(dst), "filename_template": "{source_filename}.out"}],
    )
    result = PipelineExecutor().batch_run(cfg, stop_event=stop)
    assert result.status.value == "aborted"
    assert acknowledged == ["0.jsonl", "1.jsonl"]
    assert sorted(p.name for p in src.iterdir()) == ["2.jsonl", "3.jsonl"]
    first = False
    stop.clear()
    resumed = PipelineExecutor().batch_run(cfg, stop_event=stop)
    assert resumed.status.value == "success"
    assert acknowledged == [f"{i}.jsonl" for i in range(4)]
    assert not list(src.iterdir())
    assert sorted(p.name for p in done.iterdir()) == [f"{i}.jsonl" for i in range(4)]
    assert [p.read_bytes() for p in sorted(dst.iterdir())] == [
        f'{{"id":{i}}}\n'.encode() for i in range(4)
    ]


@pytest.mark.parametrize("seed", [17, 42, 109])
def test_first_write_samples_real_workers_even_without_periodic_scheduling(tmp_path, monkeypatch, seed):
    # Deliberately deny the periodic sampler an active-pool timeslice, while
    # leaving the actual process pool, PSS reads and local delivery untouched.
    monkeypatch.setattr(case_c05, "_periodic_samples", lambda stopped, take_sample: stopped.wait())
    receipt = case_c05.run("c05", "ordinary", seed, tmp_path)
    assert receipt["oracle_ok"], receipt["failure_witness"]
    assert receipt["metrics"]["periodic_samples"] == 0
    assert receipt["metrics"]["memory_samples"] == 1
    assert receipt["metrics"]["first_write_sampled_workers"] == 2
    assert receipt["metrics"]["sampled_peak_measured_workers"] == 2
    assert receipt["metrics"]["memory_failure_reasons"] == []
    assert receipt["observables"]["worker_count"] == 2
    assert len(receipt["observables"]["acks"]) == 4
    assert len(receipt["observables"]["moved"]) == 4


@pytest.mark.parametrize("fault", ["parent-unavailable", "missing-worker"])
def test_memory_coverage_failure_returns_bounded_diagnostic_not_false_success(
    tmp_path, monkeypatch, fault
):
    monkeypatch.setattr(case_c05, "_periodic_samples", lambda stopped, take_sample: stopped.wait())
    native_memory = case_c05._family_memory

    def inject_sample_failure(pools):
        if fault == "parent-unavailable":
            # Test-only injected observation failure. Its raw details must
            # never appear in the bounded receipt or failure witness.
            raise case_c05._ParentMemoryUnavailable("test-private-detail")
        sample = native_memory(pools)
        sample["measured_workers"] = 1
        return sample

    monkeypatch.setattr(case_c05, "_family_memory", inject_sample_failure)
    receipt = case_c05.run("c05", "ordinary", 42, tmp_path)
    assert not receipt["oracle_ok"]
    witness = receipt["failure_witness"]
    assert witness["kind"] == "c05-memory-coverage"
    assert witness["semantic_ok"] is True
    assert witness["observed_workers"] < 2
    assert "both-workers-not-observed" in witness["reasons"]
    assert witness["reasons"] == receipt["metrics"]["memory_failure_reasons"]
    if fault == "parent-unavailable":
        assert sorted(witness["reasons"]) == [
            "both-workers-not-observed", "no-memory-samples", "parent-pss-unavailable"
        ]
    else:
        assert witness["reasons"] == ["both-workers-not-observed"]
    assert "test-private-detail" not in json.dumps(receipt)
