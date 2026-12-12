"""Phase 2 stream & batch delivery safety regression tests (Q3, Q4, Q5, Q13).

Covers:
- Q3: Stream micro-batch drain vs source-unit finalization race (both single-threaded
  and threaded stream paths) — ``source.finalize(meta, success=...)`` must never run
  before an in-flight flush drained by ``_interval_flusher`` completes.
- Q4: ``_finalize_batch_source_unit`` gates ``source.finalize(meta, success=...)`` on
  ``commit_ok and checkpoint_ok and (disposition is not None or clean_empty)``.
- Q5: ``_interval_flusher`` exception propagation on fatal errors (abort / DLQ / retry
  loss) and ``delivery.units`` cleanup on flush errors under ``on_error: continue`` so
  broker offset frontiers never deadlock.
- Q13: ``_stop_watcher`` honors ``deadline`` and calls ``source.stop()`` promptly when
  the deadline expires even if ``stop_event`` is never set.
"""

from __future__ import annotations

import json
import textwrap
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from tram.core.context import PipelineRunContext, RunStatus
from tram.core.exceptions import TramError
from tram.pipeline.executor import (
    _UNIT_KEY_META,
    PipelineExecutor,
    _broker_meta_unit_key,
    _RunDeliveryAccounting,
    _source_unit_key,
    _StreamFlushBuffer,
)
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.serializers.json_serializer import JsonSerializer


def _make_config(
    *,
    on_error: str = "abort",
    flush_records: int = 100,
    flush_interval_s: float = 0.05,
    thread_workers: int = 1,
    include_dlq: bool = False,
):
    dlq_block = (
        "  dlq:\n    type: local\n    path: /tmp/unused_dlq\n"
        if include_dlq
        else ""
    )
    yaml_text = textwrap.dedent(f"""
        pipeline:
          name: test-phase2-safety
          on_error: {on_error}
          thread_workers: {thread_workers}
          stream_flush_records: {flush_records}
          stream_flush_interval_s: {flush_interval_s}
          schedule:
            type: stream
          source:
            type: local
            path: /tmp/unused
          serializer_in:
            type: json
          serializer_out:
            type: json
          transforms: []
          sinks:
            - type: local
              path: /tmp/unused_out
    """) + dlq_block
    return load_pipeline_from_yaml(yaml_text)


def _patch_executor_components(source, sink):
    """Patch get_source, get_sink, get_serializer for in-memory stream/batch runs."""
    return (
        patch("tram.pipeline.executor.get_source", return_value=lambda _cfg: source),
        patch("tram.pipeline.executor.get_sink", return_value=lambda _cfg: sink),
        patch("tram.pipeline.executor.get_serializer", return_value=JsonSerializer),
    )


# ── Q3: Stream micro-batch drain vs source-unit finalization race ────────────


class _SlowSinkWithEventLog:
    """Delays the first sink write so the main loop races toward finalize()."""

    def __init__(self, write_delay: float = 0.15) -> None:
        self.write_delay = write_delay
        self.events: list[tuple[str, str]] = []
        self.first_write_started = threading.Event()
        self._lock = threading.Lock()
        self._writes = 0

    def write(self, data: bytes, meta: dict) -> None:
        with self._lock:
            self._writes += 1
            idx = self._writes
        if idx == 1:
            self.first_write_started.set()
            time.sleep(self.write_delay)
        with self._lock:
            self.events.append(("write_done", f"write_{idx}"))

    def close(self) -> None:
        pass


class _FileTransitionSource:
    """Yields file_a, waits until the interval flusher starts writing file_a,
    then yields file_b so the executor attempts to finalize file_a while the
    first flush is still in flight."""

    def __init__(self, sink: _SlowSinkWithEventLog) -> None:
        self._sink = sink
        self.finalized: list[tuple[str, bool]] = []
        self._lock = threading.Lock()

    def read(self):
        yield (
            json.dumps({"id": 1, "file": "a"}).encode(),
            {"source_path": "/in/file_a.json", "source_filename": "file_a.json"},
        )
        # Wait until _interval_flusher has drained file_a and entered sink.write()
        assert self._sink.first_write_started.wait(timeout=3.0), (
            "interval flusher did not drain file_a in time"
        )
        yield (
            json.dumps({"id": 2, "file": "b"}).encode(),
            {"source_path": "/in/file_b.json", "source_filename": "file_b.json"},
        )

    def finalize(self, meta: dict, success: bool = True) -> None:
        unit = meta.get("source_filename", "unknown")
        with self._lock:
            self.finalized.append((unit, success))
        with self._sink._lock:
            self._sink.events.append(("finalize", unit))


@pytest.mark.parametrize("thread_workers", [1, 2])
def test_q3_finalize_waits_for_inflight_interval_flush(thread_workers: int):
    """Q3: source.finalize(file_a) MUST NOT execute before file_a's in-flight flush finishes."""
    sink = _SlowSinkWithEventLog(write_delay=0.18)
    source = _FileTransitionSource(sink)
    cfg = _make_config(
        flush_records=100,
        flush_interval_s=0.02,
        thread_workers=thread_workers,
    )
    p1, p2, p3 = _patch_executor_components(source, sink)
    with p1, p2, p3:
        result = PipelineExecutor().stream_run(cfg, threading.Event())

    assert result.status == RunStatus.SUCCESS
    assert ("file_a.json", True) in source.finalized
    assert ("file_b.json", True) in source.finalized

    # Verify ordering: write_done for write_1 MUST precede finalize of file_a.json
    write1_idx = sink.events.index(("write_done", "write_1"))
    finalize_a_idx = sink.events.index(("finalize", "file_a.json"))
    assert write1_idx < finalize_a_idx, (
        f"finalize(file_a) ran before in-flight flush finished: {sink.events}"
    )


def test_q3_flush_buffer_inflight_tracking_unit():
    """Q3 unit test for _StreamFlushBuffer active-flush counter and wait_inflight_flushes."""
    buf = _StreamFlushBuffer(record_threshold=10, interval_s=1.0)
    buf.append([{"a": 1}], {"source_path": "/in/f1", "source_filename": "f1"})

    assert not buf.is_idle()
    drained = buf.drain(track_inflight=True)
    assert drained is not None
    # Buffer is empty, but an active flush is still in flight -> NOT idle
    assert not buf.is_idle()

    waited = threading.Event()

    def waiter():
        buf.wait_inflight_flushes()
        waited.set()

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    time.sleep(0.05)
    assert not waited.is_set(), "wait_inflight_flushes returned while flush was active"

    buf.end_flush()
    assert waited.wait(timeout=1.0), "wait_inflight_flushes did not unblock after end_flush"
    assert buf.is_idle()


# ── Q4: _finalize_batch_source_unit gates source.finalize on success ────────


class _TrackingFinalizeSource:
    def __init__(self) -> None:
        self.calls: list[tuple[dict, bool]] = []

    def finalize(self, meta: dict, success: bool = True) -> None:
        self.calls.append((dict(meta), success))


def test_q4_finalize_success_false_when_records_failed():
    """Q4: A unit with records_failed > 0 under abort/retry has disposition=None -> success=False."""
    cfg = _make_config(on_error="abort")
    source = _TrackingFinalizeSource()
    delivery = _RunDeliveryAccounting()
    meta = {"source_path": "/in/file_err.json", "source_filename": "file_err.json"}
    key = _source_unit_key(meta)
    assert key is not None
    delivery.register_unit(key, meta)
    delivery.record_chunk(key, records_in=2, delivered=1)
    delivery.record_loss(key, records_failed=1)
    unit = delivery.take_unit(key)

    PipelineExecutor._finalize_batch_source_unit(
        sinks=[(MagicMock(), None, [], cfg.sinks[0], None)],
        source=source,
        delivery=delivery,
        key=key,
        meta=meta,
        unit=unit,
        ctx=PipelineRunContext(pipeline_name="p"),
        on_error="abort",
        finalize_source=True,
        checkpointer=None,
    )
    assert len(source.calls) == 1
    assert source.calls[0][1] is False


def test_q4_finalize_success_false_when_dlq_failed():
    """Q4: A unit with dlq_failed > 0 must pass success=False to source.finalize."""
    cfg = _make_config(on_error="dlq", include_dlq=True)
    source = _TrackingFinalizeSource()
    delivery = _RunDeliveryAccounting()
    meta = {"source_path": "/in/file_dlq_err.json", "source_filename": "file_dlq_err.json"}
    key = _source_unit_key(meta)
    assert key is not None
    delivery.register_unit(key, meta)
    delivery.record_chunk(key, records_in=1, delivered=0)
    delivery.record_loss(key, dlq_failed=1)
    unit = delivery.take_unit(key)

    PipelineExecutor._finalize_batch_source_unit(
        sinks=[(MagicMock(), None, [], cfg.sinks[0], None)],
        source=source,
        delivery=delivery,
        key=key,
        meta=meta,
        unit=unit,
        ctx=PipelineRunContext(pipeline_name="p"),
        on_error="dlq",
        finalize_source=True,
        checkpointer=None,
    )
    assert len(source.calls) == 1
    assert source.calls[0][1] is False


def test_q4_finalize_success_false_when_checkpoint_fails():
    """Q4: When checkpointer.check_unit returns False, source.finalize receives success=False."""
    cfg = _make_config(on_error="continue")
    source = _TrackingFinalizeSource()
    delivery = _RunDeliveryAccounting()
    meta = {"source_path": "/in/file_ckpt.json", "source_filename": "file_ckpt.json"}
    key = _source_unit_key(meta)
    assert key is not None
    delivery.register_unit(key, meta)
    delivery.record_chunk(key, records_in=1, delivered=1)
    unit = delivery.take_unit(key)

    checkpointer = MagicMock()
    checkpointer.check_unit.return_value = False

    PipelineExecutor._finalize_batch_source_unit(
        sinks=[(MagicMock(), None, [], cfg.sinks[0], None)],
        source=source,
        delivery=delivery,
        key=key,
        meta=meta,
        unit=unit,
        ctx=PipelineRunContext(pipeline_name="p"),
        on_error="continue",
        finalize_source=True,
        checkpointer=checkpointer,
    )
    assert len(source.calls) == 1
    assert source.calls[0][1] is False


def test_q4_finalize_success_true_for_clean_empty_unit_and_delivered_unit():
    """Q4: Clean 0-record unit and normal DELIVERED unit both pass success=True."""
    cfg = _make_config(on_error="abort")
    source = _TrackingFinalizeSource()
    delivery = _RunDeliveryAccounting()

    # 1) Clean 0-record empty file
    empty_meta = {"source_path": "/in/empty.json", "source_filename": "empty.json"}
    empty_key = _source_unit_key(empty_meta)
    assert empty_key is not None
    delivery.register_unit(empty_key, empty_meta)
    empty_unit = delivery.take_unit(empty_key)
    PipelineExecutor._finalize_batch_source_unit(
        sinks=[(MagicMock(), None, [], cfg.sinks[0], None)],
        source=source,
        delivery=delivery,
        key=empty_key,
        meta=empty_meta,
        unit=empty_unit,
        ctx=PipelineRunContext(pipeline_name="p"),
        on_error="abort",
        finalize_source=True,
        checkpointer=None,
    )

    # 2) Delivered unit
    ok_meta = {"source_path": "/in/ok.json", "source_filename": "ok.json"}
    ok_key = _source_unit_key(ok_meta)
    assert ok_key is not None
    delivery.register_unit(ok_key, ok_meta)
    delivery.record_chunk(ok_key, records_in=1, delivered=1)
    ok_unit = delivery.take_unit(ok_key)
    PipelineExecutor._finalize_batch_source_unit(
        sinks=[(MagicMock(), None, [], cfg.sinks[0], None)],
        source=source,
        delivery=delivery,
        key=ok_key,
        meta=ok_meta,
        unit=ok_unit,
        ctx=PipelineRunContext(pipeline_name="p"),
        on_error="abort",
        finalize_source=True,
        checkpointer=None,
    )

    assert len(source.calls) == 2
    assert source.calls[0] == (empty_meta, True)
    assert source.calls[1] == (ok_meta, True)


# ── Q5: _interval_flusher exception propagation & delivery.units cleanup ────


class _BoomOnWriteSink:
    def write(self, data: bytes, meta: dict) -> None:
        raise RuntimeError("interval sink explosion")

    def close(self) -> None:
        pass


class _BlockingAfterFirstChunkSource:
    """Yields one chunk, then blocks until stop() is called."""

    def __init__(self) -> None:
        self._stopped = threading.Event()

    def read(self):
        yield (json.dumps({"k": 1}).encode(), {"source_path": "/in/u1", "source_filename": "u1"})
        self._stopped.wait(timeout=3.0)

    def stop(self) -> None:
        self._stopped.set()


@pytest.mark.parametrize("thread_workers", [1, 2])
def test_q5_interval_flusher_fatal_error_propagates_and_stops_stream(thread_workers: int):
    """Q5: Fatal exception in _interval_flusher sets stop_event and fails stream_run."""
    source = _BlockingAfterFirstChunkSource()
    sink = _BoomOnWriteSink()
    cfg = _make_config(
        on_error="abort",
        flush_records=100,  # force flush via interval flusher, not record threshold
        flush_interval_s=0.03,
        thread_workers=thread_workers,
    )
    p1, p2, p3 = _patch_executor_components(source, sink)
    t0 = time.monotonic()
    with p1, p2, p3, pytest.raises(TramError, match="interval sink explosion"):
        PipelineExecutor().stream_run(cfg, threading.Event())
    elapsed = time.monotonic() - t0
    # Must stop promptly via stop_event rather than waiting for the 3s timeout
    assert elapsed < 1.5, f"stream_run hung for {elapsed:.2f}s instead of stopping promptly"


def test_q5_flush_stream_buffer_cleans_delivery_units_and_unblocks_broker_frontier():
    """Q5: On error during _flush_stream_buffer under on_error=continue, synthetic
    cohort_key is removed from delivery.units and contributors are marked failed so
    broker offset frontiers never deadlock."""
    executor = PipelineExecutor()
    delivery = _RunDeliveryAccounting()
    buf = _StreamFlushBuffer(record_threshold=10, interval_s=1.0)

    broker_meta = {"kafka_topic": "topic", "kafka_partition": 0, "kafka_offset": 42}
    broker_key = _broker_meta_unit_key(broker_meta)
    assert broker_key is not None
    broker_meta[_UNIT_KEY_META] = broker_key
    delivery.register_unit(broker_key, broker_meta)
    delivery.record_chunk(broker_key, records_in=1, delivered=0)
    buf.append([{"x": 1}], broker_meta)

    ctx = PipelineRunContext(pipeline_name="p")
    flush_lock = threading.Lock()

    with patch.object(
        executor, "_process_records", side_effect=RuntimeError("unexpected flush crash")
    ):
        with pytest.raises(RuntimeError, match="unexpected flush crash"):
            executor._flush_stream_buffer(
                flush_buffer=buf,
                serializer_out=JsonSerializer({}),
                sinks=[],
                ctx=ctx,
                on_error="continue",
                rate_limit_rps=None,
                dlq_sink=None,
                parallel_sinks=False,
                sink_cb_keys=None,
                stats=None,
                delivery=delivery,
                sink_pool=None,
                flush_lock=flush_lock,
            )

    # Synthetic cohort_key must NOT remain leaked in delivery.units
    with delivery._lock:
        assert list(delivery.units.keys()) == [broker_key]
        assert delivery.units[broker_key].records_failed == 1

    # Broker unit must be marked completed in flush_buffer so frontier can advance
    completed = buf.take_completed()
    assert len(completed) == 1
    assert _source_unit_key(completed[0][0]) == broker_key
    assert buf.is_idle()


# ── Q13: _stop_watcher respects deadline and calls source.stop() ────────────


class _BlockedForeverSource:
    """Blocks inside read() until source.stop() is invoked."""

    def __init__(self) -> None:
        self.stop_called = threading.Event()
        self.stop_called_at: float | None = None

    def read(self):
        self.stop_called.wait(timeout=5.0)
        return
        yield  # pragma: no cover — make it a generator

    def stop(self) -> None:
        self.stop_called_at = time.monotonic()
        self.stop_called.set()


def test_q13_stop_watcher_calls_source_stop_when_deadline_expires():
    """Q13: _stop_watcher triggers source.stop() when deadline expires even without stop_event."""
    source = _BlockedForeverSource()
    sink = _SlowSinkWithEventLog(write_delay=0.0)
    cfg = _make_config(flush_interval_s=1.0, thread_workers=1)
    stop_event = threading.Event()  # intentionally never set
    t0 = time.monotonic()
    deadline = t0 + 0.15

    p1, p2, p3 = _patch_executor_components(source, sink)
    with p1, p2, p3:
        result = PipelineExecutor().stream_run(
            cfg,
            stop_event=stop_event,
            deadline=deadline,
        )
    elapsed = time.monotonic() - t0

    assert source.stop_called.is_set(), "_stop_watcher did not call source.stop() on deadline"
    assert result.status == RunStatus.ABORTED
    assert elapsed < 1.5, f"stream_run did not exit promptly after deadline: {elapsed:.2f}s"
