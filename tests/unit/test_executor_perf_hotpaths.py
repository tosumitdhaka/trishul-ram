"""Phase 2 hot-path performance & lock decoupling regression tests (P1, P2, P9, P10, P17).

Covers:
- P1: Compiled fast-expr conditional sink routing, simpleeval fallback parity,
  error parity, and contributor routing evaluated outside ``delivery._lock`` with
  single batched lock acquisition.
- P2: O(N+M) ``min_pending`` broker frontier advancement and ``flush_lock`` decoupling
  (``_commit_sinks_receipts`` serialized under ``flush_lock``, ``checkpointer.check_unit``
  and ``source.ack`` executed outside ``flush_lock`` under ``broker_decide_lock``).
- P9: Per-sink transform fusion via ``fuse_transforms()`` in ``_build_sinks()`` and
  zero-copy ``records_in`` pass-through when ``not sink_transforms``.
- P10: Per-run bound Prometheus ``.labels()`` handles cached on ``ctx``, batched
  ``ctx``/``stats`` counter increments, and periodic ``STREAM_QUEUE_DEPTH`` sampling.
- P17: Pre-compiled template ``field_paths`` in ``_build_sinks()``, direct tuple/str
  keying in ``_partition_records_for_template``, and in-place ``_flatten_dict``.
"""

from __future__ import annotations

import json
import textwrap
import threading
from unittest.mock import MagicMock, patch

import pytest

from tram.agent.metrics import PipelineStats
from tram.core.context import PipelineRunContext, RunResult, RunStatus
from tram.core.exceptions import TramError
from tram.interfaces.base_sink import DeliveryTier, SinkCommitReceipt
from tram.interfaces.base_source import AckDisposition
from tram.pipeline.executor import (
    _UNIT_KEY_META,
    PipelineExecutor,
    _broker_meta_unit_key,
    _compile_template_paths,
    _ctx_batch_increment,
    _filter_by_condition,
    _get_run_metrics,
    _partition_records_for_template,
    _RunDeliveryAccounting,
    _StreamFlushBuffer,
)
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.pipeline.transform_fusion import FusedTransformStage
from tram.serializers.json_serializer import JsonSerializer
from tram.transforms.flatten import FlattenTransform, _flatten_dict

# ── P1: Fast-expr compiled condition routing & lock-free evaluation ─────────


def test_p1_filter_by_condition_fast_expr_and_simpleeval_fallback():
    """P1: Fast-expr compiles simple comparisons; complex expressions fall back to simpleeval."""
    records = [
        {"amount": 100, "tier": "gold", "tags": ["vip", "eu"]},
        {"amount": 10, "tier": "silver", "tags": ["us"]},
        {"amount": 250, "tier": "gold", "tags": ["vip"]},
    ]

    # Fast-expr path
    cache: dict[str, object] = {}
    fast_out = _filter_by_condition(records, "amount > 50 and tier == 'gold'", _cache=cache)
    assert [r["amount"] for r in fast_out] == [100, 250]
    cached_entry = cache["amount > 50 and tier == 'gold'"]
    assert cached_entry[1] is not None, "expected fast_eval callable to be compiled"

    # Fallback path (membership / list indexing not supported by fast_expr)
    fallback_out = _filter_by_condition(records, "'vip' in tags and len(tags) == 2")
    assert [r["amount"] for r in fallback_out] == [100]

    # Empty batch short-circuit
    assert _filter_by_condition([], "amount > 0") == []

    # Invalid expression still raises TramError with consistent prefix
    with pytest.raises(TramError, match="Condition eval error"):
        _filter_by_condition(records, "undefined_func(amount)")


def test_p1_flush_stream_buffer_evaluates_conditions_outside_delivery_lock():
    """P1: Contributor routing evaluates conditions outside delivery._lock and batches updates."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p1-lock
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
              path: /tmp/unused_high
              condition: "amount > 100"
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    delivery = _RunDeliveryAccounting()
    buf = _StreamFlushBuffer(record_threshold=10, interval_s=1.0)

    m1 = {"kafka_topic": "t", "kafka_partition": 0, "kafka_offset": 1}
    m2 = {"kafka_topic": "t", "kafka_partition": 0, "kafka_offset": 2}
    k1 = _broker_meta_unit_key(m1)
    k2 = _broker_meta_unit_key(m2)
    assert k1 is not None and k2 is not None
    m1[_UNIT_KEY_META] = k1
    m2[_UNIT_KEY_META] = k2
    delivery.register_unit(k1, m1)
    delivery.register_unit(k2, m2)
    delivery.record_chunk(k1, records_in=1, delivered=0)
    delivery.record_chunk(k2, records_in=1, delivered=0)
    buf.append([{"amount": 200}], m1)
    buf.append([{"amount": 5}], m2)

    sink_mock = MagicMock()
    sinks = [(sink_mock, "amount > 100", [], cfg.sinks[0], None)]

    lock_held_during_eval: list[bool] = []

    def spying_filter(recs, cond, **kwargs):
        # Non-blocking acquire succeeds ONLY if delivery._lock is NOT currently held
        acquired = delivery._lock.acquire(blocking=False)
        if acquired:
            delivery._lock.release()
        lock_held_during_eval.append(not acquired)
        return _filter_by_condition(recs, cond, **kwargs)

    with patch("tram.pipeline.executor._filter_by_condition", side_effect=spying_filter):
        executor._flush_stream_buffer(
            flush_buffer=buf,
            serializer_out=JsonSerializer({}),
            sinks=sinks,
            ctx=PipelineRunContext(pipeline_name="test-p1-lock"),
            on_error="continue",
            rate_limit_rps=None,
            dlq_sink=None,
            parallel_sinks=False,
            sink_cb_keys=None,
            stats=None,
            delivery=delivery,
            sink_pool=None,
            flush_lock=threading.Lock(),
        )

    assert lock_held_during_eval, "expected _filter_by_condition to be called"
    assert not any(lock_held_during_eval), "condition was evaluated while delivery._lock was held"


# ── P2: O(N+M) frontier scan & flush_lock decoupling ────────────────────────


def test_p2_broker_frontier_out_of_order_and_flush_lock_released_during_checkpoint():
    """P2: Out-of-order frontier holds offset 2 until offset 1 completes; check_unit runs outside flush_lock."""
    executor = PipelineExecutor()
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p2-frontier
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
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    delivery = _RunDeliveryAccounting()
    buf = _StreamFlushBuffer(record_threshold=10, interval_s=1.0)

    m1 = {"kafka_topic": "topic", "kafka_partition": 0, "kafka_offset": 1}
    m2 = {"kafka_topic": "topic", "kafka_partition": 0, "kafka_offset": 2}
    k1 = _broker_meta_unit_key(m1)
    k2 = _broker_meta_unit_key(m2)
    assert k1 is not None and k2 is not None
    m1[_UNIT_KEY_META] = k1
    m2[_UNIT_KEY_META] = k2
    u1 = delivery.register_unit(k1, m1)
    u2 = delivery.register_unit(k2, m2)
    delivery.record_chunk(k1, records_in=1, delivered=1)
    delivery.record_chunk(k2, records_in=1, delivered=1)

    receipt = SinkCommitReceipt(
        sink_key="test-p2-frontier:local:0",
        tier=DeliveryTier.NONE,
        confirmed=True,
        notes="",
    )

    # Mark offset 2 completed while offset 1 is still pending in delivery.units
    buf.complete([(m2, u2)])

    flush_lock = threading.Lock()
    broker_decide_lock = threading.Lock()

    commit_lock_states: list[bool] = []
    checkpoint_lock_states: list[bool] = []
    acked: list[tuple[int, AckDisposition]] = []

    class _FakeSink:
        def commit(self, *, deadline: float | None = None):
            # Must be called WITH flush_lock held
            acquired = flush_lock.acquire(blocking=False)
            if acquired:
                flush_lock.release()
            commit_lock_states.append(not acquired)
            return receipt

    class _FakeSource:
        def ack(self, meta, disposition=AckDisposition.DELIVERED):
            acked.append((meta["kafka_offset"], disposition))

        def finalize(self, meta, success=True):
            pass

    checkpointer = MagicMock()

    def _check_unit(*args, **kwargs):
        # Must be called WITHOUT flush_lock held
        acquired = flush_lock.acquire(blocking=False)
        if acquired:
            flush_lock.release()
        checkpoint_lock_states.append(not acquired)
        return True

    checkpointer.check_unit.side_effect = _check_unit

    sinks = [(_FakeSink(), None, [], cfg.sinks[0], None)]
    source = _FakeSource()
    ctx = PipelineRunContext(pipeline_name="test-p2-frontier")

    # Pass 1: offset 2 is completed, offset 1 is still pending -> NOTHING acked yet
    executor._finalize_stream_broker_units(
        flush_buffer=buf,
        sinks=sinks,
        source=source,
        delivery=delivery,
        ctx=ctx,
        on_error="abort",
        checkpointer=checkpointer,
        flush_lock=flush_lock,
        broker_decide_lock=broker_decide_lock,
    )
    assert acked == [], f"offset 2 acked ahead of pending offset 1: {acked}"

    # Pass 2: offset 1 completes -> both offset 1 and offset 2 advance in order
    buf.complete([(m1, u1)])
    executor._finalize_stream_broker_units(
        flush_buffer=buf,
        sinks=sinks,
        source=source,
        delivery=delivery,
        ctx=ctx,
        on_error="abort",
        checkpointer=checkpointer,
        flush_lock=flush_lock,
        broker_decide_lock=broker_decide_lock,
    )
    assert {off for off, _ in acked} == {1, 2}
    assert commit_lock_states and all(commit_lock_states), (
        "commit must run while flush_lock is held"
    )
    assert checkpoint_lock_states and not any(checkpoint_lock_states), (
        "checkpointer.check_unit must run with flush_lock released"
    )


# ── P9: Per-sink transform fusion & zero-copy when no sink transforms ───────


def test_p9_build_sinks_fuses_per_sink_transforms():
    """P9: Consecutive fusible per-sink transforms are fused into a FusedTransformStage."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p9-fusion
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
              transforms:
                - type: rename
                  fields:
                    old_name: new_name
                - type: drop
                  fields:
                    - secret
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    sinks = executor._build_sinks(cfg)
    assert len(sinks) == 1
    sink_transforms = sinks[0][2]
    assert len(sink_transforms) == 1
    assert isinstance(sink_transforms[0], FusedTransformStage)

    out = sink_transforms[0].apply([{"old_name": "ok", "secret": "hide"}])
    assert out == [{"new_name": "ok"}]


def test_p9_multi_sink_no_transforms_skips_list_copy():
    """P9: Multi-sink pipeline without per-sink transforms passes records_in without copying."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p9-nocopy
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
              path: /tmp/out1
            - type: local
              path: /tmp/out2
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    records = [{"id": 1}, {"id": 2}]
    seen_ids: list[int] = []

    class _IdentityCapturingSerializer(JsonSerializer):
        def serialize(self, recs):
            seen_ids.append(id(recs))
            return super().serialize(recs)

    s1 = MagicMock()
    s2 = MagicMock()
    sinks = [
        (s1, None, [], cfg.sinks[0], None),
        (s2, None, [], cfg.sinks[1], None),
    ]
    executor._process_records(
        records=records,
        meta={"source_path": "/in/u1", "source_filename": "u1"},
        transforms=[],
        serializer_out=_IdentityCapturingSerializer({}),
        sinks=sinks,
        ctx=PipelineRunContext(pipeline_name="test-p9-nocopy"),
        on_error="abort",
        rate_limit_rps=None,
        dlq_sink=None,
        parallel_sinks=False,
        sink_cb_keys=None,
        stats=None,
    )
    assert seen_ids == [id(records), id(records)]


# ── P10: Bound Prometheus handles & batched ctx/stats updates ───────────────


def test_p10_run_metrics_bound_once_per_ctx_and_batched_ctx_increments():
    """P10: _get_run_metrics binds .labels() handles once per ctx; _ctx_batch_increment updates atomically."""
    ctx = PipelineRunContext(pipeline_name="test-p10-metrics")
    m1 = _get_run_metrics(ctx)
    m2 = _get_run_metrics(ctx)
    assert m1 is m2

    # Ensure cached attribute does not leak into RunResult / to_dict()
    res = RunResult.from_context(ctx, RunStatus.SUCCESS)
    assert "_tram_run_metrics" not in res.to_dict()

    _ctx_batch_increment(
        ctx,
        records_in=10,
        bytes_in=512,
        records_out=8,
        records_skipped=2,
        bytes_out=400,
    )
    assert ctx.records_in == 10
    assert ctx.bytes_in == 512
    assert ctx.records_out == 8
    assert ctx.records_skipped == 2
    assert ctx.bytes_out == 400


def test_p10_stream_queue_depth_sampled_and_reset_on_exit():
    """P10: Threaded stream_run samples STREAM_QUEUE_DEPTH periodically and resets to 0 on exit."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p10-qdepth
          thread_workers: 2
          stream_flush_records: 50
          stream_flush_interval_s: 0.05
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
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    chunks = [
        (json.dumps({"i": i}).encode(), {"source_path": f"/in/u{i}", "source_filename": f"u{i}"})
        for i in range(40)
    ]

    class _FiniteSrc:
        def read(self):
            yield from chunks

        def finalize(self, meta, success=True):
            pass

    sink = MagicMock()
    stats = PipelineStats(run_id="r1", pipeline_name="test-p10-qdepth", schedule_type="stream")
    set_calls: list[int] = []

    fake_gauge = MagicMock()
    fake_gauge.set.side_effect = lambda v: set_calls.append(v)

    with (
        patch("tram.pipeline.executor.get_source", return_value=lambda _c: _FiniteSrc()),
        patch("tram.pipeline.executor.get_sink", return_value=lambda _c: sink),
        patch("tram.pipeline.executor.get_serializer", return_value=JsonSerializer),
        patch("tram.metrics.registry.STREAM_QUEUE_DEPTH.labels", return_value=fake_gauge),
    ):
        result = PipelineExecutor().stream_run(cfg, threading.Event(), stats=stats)

    assert result.records_in == 40
    assert result.records_out == 40
    assert stats.records_in == 40
    assert stats.records_out == 40
    # Sampled every 16 chunks (for 40 chunks: indices 0, 16, 32 = 3 samples) + final reset to 0
    assert len(set_calls) < 10, f"expected periodic sampling, got {len(set_calls)} gauge.set calls"
    assert set_calls[-1] == 0


# ── P17: Pre-compiled template paths & in-place _flatten_dict ───────────────


def test_p17_precompiled_template_paths_and_partition_order():
    """P17: _build_sinks pre-compiles template paths; _partition_records_for_template preserves order."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-p17-template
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
              path: /tmp/out
              filename_template: "{field.region}_{field.user.tier}_events.json"
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    executor._build_sinks(cfg)

    template = "{field.region}_{field.user.tier}_events.json"
    assert template in executor._template_paths_cache
    compiled = executor._template_paths_cache[template]
    assert compiled == (("region", "user.tier"), (("region",), ("user", "tier")))

    records = [
        {"region": "us", "user": {"tier": "gold"}, "id": 1},
        {"region": "eu", "user": {"tier": "free"}, "id": 2},
        {"region": "us", "user": {"tier": "gold"}, "id": 3},
        {"region": "ap", "id": 4},  # missing nested user.tier -> "unknown"
    ]
    parts = _partition_records_for_template(records, template, _compiled_paths=compiled)
    assert [(fv, [r["id"] for r in recs]) for fv, recs in parts] == [
        ({"region": "us", "user.tier": "gold"}, [1, 3]),
        ({"region": "eu", "user.tier": "free"}, [2]),
        ({"region": "ap", "user.tier": "unknown"}, [4]),
    ]

    # Single-field fast path
    single_tpl = "{field.region}_events.json"
    single_compiled = _compile_template_paths(single_tpl)
    single_parts = _partition_records_for_template(
        records, single_tpl, _compiled_paths=single_compiled
    )
    assert [(fv, [r["id"] for r in recs]) for fv, recs in single_parts] == [
        ({"region": "us"}, [1, 3]),
        ({"region": "eu"}, [2]),
        ({"region": "ap"}, [4]),
    ]


def test_p17_flatten_dict_in_place_semantics():
    """P17: In-place _flatten_dict matches exact semantics for nested dicts, max_depth, separator, empty."""
    nested = {
        "a": {"b": {"c": 1, "d": 2}},
        "empty": {},
        "list": [1, 2],
        "top": "x",
    }
    assert _flatten_dict(nested, ".", "", 0, 0) == {
        "a.b.c": 1,
        "a.b.d": 2,
        "empty": {},
        "list": [1, 2],
        "top": "x",
    }
    assert _flatten_dict(nested, "_", "", 1, 0) == {
        "a_b": {"c": 1, "d": 2},
        "empty": {},
        "list": [1, 2],
        "top": "x",
    }

    t = FlattenTransform({"separator": ".", "max_depth": 2})
    out = t.apply([{"u": {"p": {"k": 9}}, "x": 1}])
    assert out == [{"u.p.k": 9, "x": 1}]
