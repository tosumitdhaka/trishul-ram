"""Unit tests for Wave 1 PR 1.1: core executor thread-safety, batch transforms,
threaded stream shutdown, drain finalization, rate-limit outside flush_lock,
bounded PipelineRunContext.errors, CounterDeltaTransform, and WindowAggregateTransform.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from tram.core.context import MAX_CONTEXT_ERRORS, PipelineRunContext, RunResult, RunStatus
from tram.core.exceptions import TransformError
from tram.pipeline.executor import PipelineExecutor, _StreamFlushBuffer
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.serializers.json_serializer import JsonSerializer
from tram.transforms.aggregate import AggregateTransform
from tram.transforms.counter_delta import CounterDeltaTransform
from tram.transforms.deduplicate import DeduplicateTransform
from tram.transforms.inject_meta import InjectMetaTransform
from tram.transforms.limit import LimitTransform
from tram.transforms.sort import SortTransform
from tram.transforms.window_aggregate import WindowAggregateTransform


def _make_pipeline(extra_yaml: str = "") -> object:
    yaml_str = f"""
name: test-w11
source:
  type: local
  path: /tmp/in
serializer_in:
  type: json
serializer_out:
  type: json
sinks:
  - type: local
    path: /tmp/out
{extra_yaml}
"""
    return load_pipeline_from_yaml(yaml_str)


# ── 1. Executor: _meta thread-safety, global batch transforms, shutdown, drain, rate limit, errors ──


class TestExecutorThreadSafetyAndMeta:
    def test_inject_meta_thread_local_no_cross_contamination(self):
        """Concurrent threads applying a shared InjectMetaTransform never mix metadata."""
        executor = PipelineExecutor()
        tf = InjectMetaTransform({"fields": {"source_host": "host"}})
        barrier = threading.Barrier(4)
        mismatches: list[tuple[str, str]] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            host = f"router-{idx}"
            barrier.wait()
            for seq in range(50):
                out = executor._apply_transform(tf, [{"seq": seq}], {"source_host": host})
                if out[0].get("host") != host:
                    with lock:
                        mismatches.append((host, out[0].get("host")))

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_worker, i) for i in range(4)]
            for f in futs:
                f.result()

        assert mismatches == []

    def test_custom_non_thread_safe_meta_transform_serialized(self):
        """A custom transform mutating self._meta without threading.local is serialized."""
        executor = PipelineExecutor()

        class UnsafeMetaTransform:
            def __init__(self) -> None:
                self._meta: dict = {}

            def set_runtime_meta(self, meta: dict) -> None:
                self._meta = dict(meta)

            def apply(self, records: list[dict]) -> list[dict]:
                # Yield to encourage interleaving if not locked
                time.sleep(0.001)
                return [{**r, "host": self._meta.get("source_host")} for r in records]

        tf = UnsafeMetaTransform()
        barrier = threading.Barrier(4)
        mismatches: list[tuple[str, str]] = []
        lock = threading.Lock()

        def _worker(idx: int) -> None:
            host = f"host-{idx}"
            barrier.wait()
            for _ in range(15):
                out = executor._apply_transform(tf, [{"x": 1}], {"source_host": host})
                if out[0]["host"] != host:
                    with lock:
                        mismatches.append((host, out[0]["host"]))

        with ThreadPoolExecutor(max_workers=4) as pool:
            for f in [pool.submit(_worker, i) for i in range(4)]:
                f.result()

        assert mismatches == []


class TestGlobalBatchTransforms:
    def test_global_deduplicate_limit_sort_aggregate_operate_on_full_batch(self):
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="batch-tf")
        records = [
            {"id": "b", "val": 20},
            {"id": "a", "val": 10},
            {"id": "b", "val": 99},
            {"id": "c", "val": 30},
        ]

        dedup = DeduplicateTransform({"fields": ["id"], "keep": "first"})
        sort_tf = SortTransform({"fields": ["id"], "order": "asc"})
        limit_tf = LimitTransform({"count": 2})

        out = executor._apply_global_transforms(
            records, [dedup, sort_tf, limit_tf], {}, ctx, "abort"
        )
        assert [r["id"] for r in out] == ["a", "b"]
        assert out[1]["val"] == 20

        agg = AggregateTransform({"group_by": ["id"], "operations": {"total": "sum:val"}})
        agg_out = executor._apply_global_transforms(records, [agg], {}, ctx, "abort")
        by_id = {r["id"]: r["total"] for r in agg_out}
        assert by_id == {"a": 10, "b": 119, "c": 30}

    def test_global_transform_continue_isolates_bad_record(self):
        """Under on_error='continue', one failing record does not drop valid siblings."""
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="err-iso")

        class FailOnBad:
            def apply(self, records: list[dict]) -> list[dict]:
                out = []
                for r in records:
                    if r.get("bad"):
                        raise TransformError("bad record")
                    out.append({**r, "ok": True})
                return out

        records = [{"id": 1}, {"id": 2, "bad": True}, {"id": 3}]
        out = executor._apply_global_transforms(records, [FailOnBad()], {}, ctx, "continue")
        assert [r["id"] for r in out] == [1, 3]
        assert ctx.records_skipped == 1
        assert len(ctx.errors) == 1


class TestThreadedStreamShutdownAndDrain:
    def test_stream_run_threaded_no_deadlock_on_full_queue_and_worker_error(self):
        """Producer + finally must not deadlock on chunk_q.put / put(None) when workers fail."""
        config = _make_pipeline("thread_workers: 2\nschedule:\n  type: stream\non_error: abort\n")
        executor = PipelineExecutor()
        stop_event = threading.Event()

        def _infinite_source():
            for i in range(1000):
                yield json.dumps([{"i": i}]).encode(), {"source_filename": f"f{i}.json"}

        mock_source = MagicMock()
        mock_source.read.return_value = _infinite_source()
        mock_sink = MagicMock()
        mock_sink.write.side_effect = RuntimeError("sink down")
        ser_in = JsonSerializer({})
        ser_out = JsonSerializer({})

        start = time.monotonic()
        with (
            patch.object(executor, "_build_source", return_value=mock_source),
            patch.object(executor, "_build_sinks", return_value=[(mock_sink, None, [])]),
            patch.object(executor, "_build_serializer_in", return_value=ser_in),
            patch.object(executor, "_build_serializer_out", return_value=ser_out),
            patch.object(executor, "_build_transforms", return_value=[]),
            pytest.raises(Exception),
        ):
            executor.stream_run(config, stop_event)
        elapsed = time.monotonic() - start
        assert elapsed < 5.0, f"Shutdown deadlocked or took too long: {elapsed:.2f}s"

    def test_batch_threaded_mid_file_drain_does_not_finalize_incomplete_file(self):
        """Mid-file drain_stopped must leave the incomplete file unmarked (not finalized/acked)."""
        config = _make_pipeline("thread_workers: 2\n")
        executor = PipelineExecutor()
        stop_event = threading.Event()
        finalized: list[tuple[str, bool]] = []
        acked: list[str] = []

        def _multi_chunk_source():
            # Complete file A (1 chunk)
            yield b'[{"id": 1}]', {"source_path": "/in/a.json", "source_filename": "a.json"}
            # Start file B (chunk 1 of 2), then trigger drain stop before chunk 2
            yield b'[{"id": 2}]', {"source_path": "/in/b.json", "source_filename": "b.json"}
            stop_event.set()
            yield b'[{"id": 3}]', {"source_path": "/in/b.json", "source_filename": "b.json"}

        mock_source = MagicMock()
        mock_source.read.return_value = _multi_chunk_source()
        mock_source.source_unit_id.return_value = None
        mock_source.finalize.side_effect = lambda meta, success=True: finalized.append(
            (meta.get("source_filename"), success)
        )
        mock_source.ack.side_effect = lambda meta, disp: acked.append(meta.get("source_filename"))

        mock_sink = MagicMock()
        ser_in = JsonSerializer({})
        ser_out = JsonSerializer({})

        with (
            patch.object(executor, "_build_source", return_value=mock_source),
            patch.object(executor, "_build_sinks", return_value=[(mock_sink, None, [])]),
            patch.object(executor, "_build_serializer_in", return_value=ser_in),
            patch.object(executor, "_build_serializer_out", return_value=ser_out),
            patch.object(executor, "_build_transforms", return_value=[]),
        ):
            res = executor.batch_run(config, stop_event=stop_event)

        assert res.status == RunStatus.ABORTED
        # File A was fully submitted before file B started -> finalized & acked
        assert ("a.json", True) in finalized
        assert "a.json" in acked
        # File B was interrupted mid-file -> MUST NOT be finalized or acked
        assert ("b.json", True) not in finalized
        assert "b.json" not in acked

    def test_rate_limit_executes_outside_flush_lock(self):
        """Another thread must be able to acquire flush_lock while _rate_limit is running."""
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="rl-lock")
        flush_lock = threading.Lock()
        flush_buf = _StreamFlushBuffer(record_threshold=10, interval_s=60.0)
        flush_buf.append([{"x": 1}], {"serializer_type": "json", "serializer_config": {}})

        lock_was_free_during_rate_limit = False

        def _fake_rate_limit(rps: float) -> None:
            nonlocal lock_was_free_during_rate_limit
            # Try acquiring flush_lock non-blocking: must succeed if not held!
            acquired = flush_lock.acquire(blocking=False)
            if acquired:
                lock_was_free_during_rate_limit = True
                flush_lock.release()

        sink = MagicMock()
        ser_out = JsonSerializer({})
        with patch.object(executor, "_rate_limit", side_effect=_fake_rate_limit):
            executor._flush_stream_buffer(
                flush_buf, ser_out, [(sink, None, [])], ctx, "continue",
                10.0, None, False, None, None, flush_lock=flush_lock,
            )

        assert lock_was_free_during_rate_limit is True
        sink.write.assert_called_once()


class TestBoundedRunContextErrors:
    def test_pipeline_run_context_caps_errors_and_counts_dropped(self):
        ctx = PipelineRunContext(pipeline_name="storm")
        total = MAX_CONTEXT_ERRORS + 125
        for i in range(total):
            ctx.record_error(f"err-{i}")

        assert len(ctx.errors) == MAX_CONTEXT_ERRORS
        assert ctx.errors_dropped == 125
        assert ctx.records_skipped == total
        # Deque keeps the most recent MAX_CONTEXT_ERRORS entries
        assert ctx.errors[0] == "err-125"
        assert ctx.errors[-1] == f"err-{total - 1}"

        result = RunResult.from_context(ctx, RunStatus.PARTIAL)
        assert isinstance(result.errors, list)
        assert len(result.errors) == MAX_CONTEXT_ERRORS


# ── 2. CounterDeltaTransform fixes ───────────────────────────────────────────


def _cd_record(v, index="1", t="2026-09-16T09:00:00+00:00", extra=None) -> dict:
    rec = {"_metrics": {"ifInOctets": v}, "_index": index, "_polled_at": t}
    if extra:
        rec.update(extra)
    return rec


class TestCounterDeltaW11:
    def test_counter64_high_value_reset_not_misclassified_as_wrap(self):
        """Counter64 decrease from > 2^63 must classify as reset, not wrap."""
        tf = CounterDeltaTransform({"fields": ["_metrics.ifInOctets"], "width": 64})
        high_prev = (1 << 63) + 10_000_000  # above 2^63 and 2^53 float precision limit
        tf.apply([_cd_record(high_prev, t="2026-09-16T09:00:00+00:00")])
        out = tf.apply([_cd_record(250, t="2026-09-16T09:05:00+00:00")])
        assert out[0]["_metrics"]["ifInOctets_delta"] == 250
        assert out[0]["_counter_reset"] is True

    def test_elapsed_zero_and_negative_guards(self):
        """elapsed == 0 produces rate=None (no ZeroDivisionError); elapsed < 0 never corrupts state."""
        tf = CounterDeltaTransform({"fields": ["_metrics.ifInOctets"], "width": 32})
        tf.apply([_cd_record(1000, t="2026-09-16T09:05:00+00:00")])

        # Duplicate timestamp (elapsed == 0): delta computed, rate is None
        out_eq = tf.apply([_cd_record(1050, t="2026-09-16T09:05:00+00:00")])
        assert out_eq[0]["_metrics"]["ifInOctets_delta"] == 50
        assert out_eq[0]["_metrics"]["ifInOctets_rate"] is None

        # Out-of-order older sample with smaller value (elapsed < 0): no bogus reset, state preserved
        out_neg = tf.apply([_cd_record(500, t="2026-09-16T09:04:00+00:00")])
        assert out_neg[0]["_metrics"]["ifInOctets_delta"] is None
        assert out_neg[0]["_metrics"]["ifInOctets_rate"] is None
        assert "_counter_reset" not in out_neg[0]

        # Next valid sample computes delta against preserved state (1050 @ 09:05)
        out_next = tf.apply([_cd_record(1350, t="2026-09-16T09:10:00+00:00")])
        assert out_next[0]["_metrics"]["ifInOctets_delta"] == 300
        assert out_next[0]["_metrics"]["ifInOctets_rate"] == pytest.approx(1.0)

    def test_atomic_multi_field_state_commit_on_error(self):
        """Mid-record failure under on_error='raise' or 'keep' must not partially mutate state."""
        for policy in ("raise", "keep"):
            tf = CounterDeltaTransform({
                "fields": ["_metrics.a", "_metrics.b"],
                "on_error": policy,
            })
            tf.apply([{
                "_metrics": {"a": 100, "b": 200},
                "_index": "1",
                "_polled_at": "2026-09-16T09:00:00+00:00",
            }])
            before = tf.get_state()

            bad_rec = {
                "_metrics": {"a": 150, "b": None},
                "_index": "1",
                "_polled_at": "2026-09-16T09:05:00+00:00",
            }
            if policy == "raise":
                with pytest.raises(TransformError):
                    tf.apply([bad_rec])
            else:
                out = tf.apply([bad_rec])
                assert out[0] == bad_rec

            # Field 'a' state must NOT have advanced to 150
            assert tf.get_state() == before

    def test_lru_and_ttl_eviction(self):
        """max_keys evicts LRU entries and state_ttl_seconds evicts expired entries."""
        tf_lru = CounterDeltaTransform({
            "fields": ["_metrics.ifInOctets"],
            "max_keys": 2,
        })
        tf_lru.apply([
            _cd_record(10, index="k1", t="2026-09-16T09:00:00+00:00"),
            _cd_record(20, index="k2", t="2026-09-16T09:00:00+00:00"),
        ])
        assert len(tf_lru.get_state()) == 2
        # Touch k1 so k2 becomes LRU
        tf_lru.apply([_cd_record(15, index="k1", t="2026-09-16T09:01:00+00:00")])
        # Adding k3 evicts k2
        tf_lru.apply([_cd_record(30, index="k3", t="2026-09-16T09:01:00+00:00")])
        keys = set(tf_lru.get_state().keys())
        assert len(keys) == 2
        assert any("_index=k1" in k for k in keys)
        assert any("_index=k3" in k for k in keys)
        assert not any("_index=k2" in k for k in keys)

        tf_ttl = CounterDeltaTransform({
            "fields": ["_metrics.ifInOctets"],
            "state_ttl_seconds": 60,
        })
        tf_ttl.apply([_cd_record(10, index="old", t="2026-09-16T09:00:00+00:00")])
        tf_ttl.apply([_cd_record(20, index="fresh", t="2026-09-16T09:05:00+00:00")])
        ttl_keys = set(tf_ttl.get_state().keys())
        assert len(ttl_keys) == 1
        assert any("_index=fresh" in k for k in ttl_keys)


# ── 3. WindowAggregateTransform fixes ────────────────────────────────────────


class TestWindowAggregateW11:
    def test_future_watermark_skew_guard_prevents_watermark_poisoning(self):
        """A wildly future timestamp must be dropped and never advance _max_ts."""
        tf = WindowAggregateTransform({
            "window_seconds": 900,
            "allowed_lateness_seconds": 60,
            "group_by": ["_index"],
            "operations": {"avg_rate": "avg:rate"},
            "max_future_skew_seconds": 300,
        })
        now = datetime.now(UTC)
        base = now - timedelta(hours=2)
        base_aligned = base.replace(minute=(base.minute // 15) * 15, second=0, microsecond=0)
        t1 = (base_aligned + timedelta(minutes=2)).isoformat()
        t_future = (now + timedelta(days=365)).isoformat()
        t2 = (base_aligned + timedelta(minutes=5)).isoformat()
        t_close = (base_aligned + timedelta(minutes=16, seconds=5)).isoformat()

        assert tf.apply([{"rate": 10.0, "_index": "g1", "_polled_at": t1}]) == []
        # Future-skewed record is dropped and must NOT finalize or poison watermark
        assert tf.apply([{"rate": 9999.0, "_index": "g1", "_polled_at": t_future}]) == []
        assert tf.apply([{"rate": 30.0, "_index": "g1", "_polled_at": t2}]) == []
        out = tf.apply([{"rate": 50.0, "_index": "g1", "_polled_at": t_close}])

        assert len(out) == 1
        assert out[0]["sample_count"] == 2
        assert out[0]["avg_rate"] == pytest.approx(20.0)

    def test_typed_group_key_avoids_type_collisions(self):
        """1 vs '1' and None vs '' must stay in distinct groups."""
        tf = WindowAggregateTransform({
            "window_seconds": 900,
            "allowed_lateness_seconds": 60,
            "group_by": ["g"],
            "operations": {"total": "sum:v"},
        })
        t1 = "2026-09-16T09:10:00+00:00"
        t_close = "2026-09-16T09:16:01+00:00"
        tf.apply([
            {"g": 1, "v": 10, "_polled_at": t1},
            {"g": "1", "v": 20, "_polled_at": t1},
            {"g": None, "v": 30, "_polled_at": t1},
            {"g": "", "v": 40, "_polled_at": t1},
        ])
        out = tf.apply([{"g": "trigger", "v": 0, "_polled_at": t_close}])
        assert len(out) == 4
        by_typed_group = {(type(r["g"]).__name__, r["g"]): r["total"] for r in out}
        assert by_typed_group == {
            ("int", 1): 10,
            ("str", "1"): 20,
            ("NoneType", None): 30,
            ("str", ""): 40,
        }

    def test_event_time_first_and_last_ordering_on_out_of_order_records(self):
        """Out-of-order arrivals within lateness must compute first/last by event time."""
        tf = WindowAggregateTransform({
            "window_seconds": 900,
            "allowed_lateness_seconds": 60,
            "group_by": ["_index"],
            "operations": {"first_v": "first:v", "last_v": "last:v"},
        })
        # Middle arrives first, then latest, then earliest (all in 09:00-09:15)
        tf.apply([
            {"_index": "1", "v": "middle", "_polled_at": "2026-09-16T09:05:00+00:00"},
            {"_index": "1", "v": "latest", "_polled_at": "2026-09-16T09:10:00+00:00"},
            {"_index": "1", "v": "earliest", "_polled_at": "2026-09-16T09:01:00+00:00"},
        ])
        # Roundtrip state to ensure op_ts survives persistence
        blob = tf.get_state()
        tf2 = WindowAggregateTransform({
            "window_seconds": 900,
            "allowed_lateness_seconds": 60,
            "group_by": ["_index"],
            "operations": {"first_v": "first:v", "last_v": "last:v"},
        })
        tf2.set_state(json.loads(json.dumps(blob)))
        out = tf2.apply([
            {"_index": "1", "v": "next", "_polled_at": "2026-09-16T09:16:01+00:00"},
        ])
        assert len(out) == 1
        assert out[0]["first_v"] == "earliest"
        assert out[0]["last_v"] == "latest"

    def test_get_state_returns_deep_copy(self):
        """Mutating the dict returned by get_state() must not mutate internal _windows."""
        tf = WindowAggregateTransform({
            "window_seconds": 900,
            "group_by": ["_index"],
            "operations": {"s": "sum:v"},
        })
        tf.apply([{"_index": "a", "v": 10, "_polled_at": "2026-09-16T09:10:00+00:00"}])
        snap = tf.get_state()
        snap["windows"]["a"].clear()
        assert len(tf.get_state()["windows"]["a"]) == 1
