"""Auto-commit owns no manual frontier; exercise the actual intake and executor paths."""

from __future__ import annotations

import json
import sys
import threading
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.kafka.source import KafkaSource
from tram.core.context import RunStatus
from tram.interfaces.base_source import AckDisposition
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.loader import load_pipeline_from_yaml

TP = namedtuple("TP", "topic partition")
Message = namedtuple("Message", "topic partition offset value key")
TOPIC = "frontier"
PARTITIONS = (TP(TOPIC, 0), TP(TOPIC, 1))


def _source(managed: bool) -> KafkaSource:
    return KafkaSource({
        "brokers": ["unused:9092"], "topic": TOPIC, "group_id": "frontier",
        "cluster_incarnation": "fixture", "enable_auto_commit": True,
        "_ack_managed": managed, "reconnect_delay_seconds": 0,
        "max_reconnect_attempts": 2,
    })


def _batch(start, style):
    return {
        tp: [
            Message(
                TOPIC, tp.partition, o,
                None if style == "tombstones" or (style == "mixed" and i % 3 == 0)
                else json.dumps({"id": 100 * tp.partition + o}).encode(),
                str(o).encode(),
            )
            for i, o in enumerate(range(start, start + 10, 2))
        ]
        for tp in PARTITIONS
    }


def _consumer():
    c = MagicMock()
    c.assignment.return_value = set(PARTITIONS)
    c.end_offsets.return_value = {p: 100 for p in PARTITIONS}
    c.position.return_value = 80
    return c


def _kafka(*consumers):
    sdk = MagicMock()
    sdk.ConsumerRebalanceListener = type("ConsumerRebalanceListener", (), {})
    sdk.TopicPartition = TP
    sdk.KafkaConsumer.side_effect = consumers
    return sdk


def _frontier(src):
    return tuple(
        bool(getattr(src, attr))
        for attr in (
            "_read_min", "_observed_offsets", "_tombstone_offsets",
            "_completed", "_completed_ooo", "_pending_commits",
        )
    )


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("style", ["mixed", "tombstones", "payloads"])
def test_auto_stream_does_not_allocate_manual_frontiers(managed, style):
    src = _source(managed)
    consumer = _consumer()
    sdk = _kafka(consumer)
    batches = [_batch(0, style), {}, _batch(10, style), _batch(20, style)]
    polls = iter(batches)
    snapshots = []

    def poll(**_):
        snapshots.append(_frontier(src))
        try:
            return next(polls)
        except StopIteration:
            src.stop()
            return {}

    consumer.poll.side_effect = poll
    expected = [
        (m.value, m.partition, m.offset, m.key.decode(), i == len(live) - 1)
        for batch in batches
        for live in [[msg for messages in batch.values() for msg in messages
                      if msg.value is not None]]
        for i, m in enumerate(live)
    ]
    actual = []
    with (
        patch.dict(sys.modules, {"kafka": sdk}),
        patch("tram.metrics.registry.KAFKA_LAG") as gauge,
    ):
        for value, meta in src.read():
            snapshots.append(_frontier(src))
            assert meta["kafka_topic"] == TOPIC
            assert meta["kafka_epoch"] == src._partition_epochs[(TOPIC, meta["kafka_partition"])]
            assert src.source_unit_id(meta) == f"fixture/{TOPIC}/{meta['kafka_partition']}"
            actual.append((value, meta["kafka_partition"], meta["kafka_offset"],
                           meta["kafka_key"], meta["source_batch_end"]))
            # A duplicate/delayed ack has no explicit settlement authority in auto mode.
            src.ack(meta, AckDisposition.DELIVERED)
            src.ack(meta, AckDisposition.DELIVERED)
            snapshots.append(_frontier(src))
        src.close()
    assert actual == expected
    assert sdk.KafkaConsumer.call_args.kwargs["enable_auto_commit"] is True
    consumer.commit.assert_not_called()
    assert consumer.end_offsets.call_count == 3
    assert consumer.position.call_count == 6
    assert gauge.labels.return_value.set.call_args_list == [((20,), {})] * 6
    assert src._assigned == set(PARTITIONS)
    snapshots.append(_frontier(src))
    assert snapshots
    assert not any(any(s) for s in snapshots)


@pytest.mark.parametrize("managed", [False, True])
def test_auto_midbatch_stop_does_not_retain_unread_offsets(managed):
    src = _source(managed)
    consumer = _consumer()
    consumer.poll.return_value = _batch(0, "mixed")
    with patch.dict(sys.modules, {"kafka": _kafka(consumer)}):
        stream = src.read()
        _, meta = next(stream)
        assert meta["kafka_offset"] == 2
        assert meta["source_batch_end"] is False
        before_stop = _frontier(src)
        src.stop()
        stream.close()
        src.ack(meta, AckDisposition.DELIVERED)
        src.close()
    consumer.commit.assert_not_called()
    assert consumer.poll.call_count == 1
    assert not any(before_stop)
    assert not any(_frontier(src))


@pytest.mark.parametrize("reconnect", [False, True])
def test_auto_delayed_ack_across_new_ownership_does_not_allocate_frontier(reconnect):
    src = _source(True)
    first, second = _consumer(), _consumer()
    sdk = _kafka(first, second)
    single = {PARTITIONS[0]: [Message(TOPIC, 0, 100, b"first", b"k")]}
    first.assignment.return_value = {PARTITIONS[0]}
    second.assignment.return_value = {PARTITIONS[0]}
    first.end_offsets.return_value = {PARTITIONS[0]: 1000}
    second.end_offsets.return_value = {PARTITIONS[0]: 1000}
    first.poll.return_value = single
    second.poll.return_value = single
    with patch.dict(sys.modules, {"kafka": sdk}):
        reader = src.read()
        _, old_meta = next(reader)
        old_state = _frontier(src)
        if reconnect:
            first.poll.side_effect = RuntimeError("synthetic reconnect")
        else:
            listener = first.subscribe.call_args.kwargs["listener"]
            listener.on_partitions_revoked({PARTITIONS[0]})
            listener.on_partitions_assigned({PARTITIONS[0]})
        _, new_meta = next(reader)
        assert old_meta["kafka_epoch"] != new_meta["kafka_epoch"]
        assert src.source_unit_id(old_meta) == src.source_unit_id(new_meta)
        src.ack(old_meta, AckDisposition.DELIVERED)
        src.ack(new_meta, AckDisposition.DELIVERED)
        src.ack(new_meta, AckDisposition.DELIVERED)
        new_state = _frontier(src)
        src.stop()
        reader.close()
        src.close()
    assert sdk.KafkaConsumer.call_count == (2 if reconnect else 1)
    first.commit.assert_not_called()
    second.commit.assert_not_called()
    assert not any(old_state)
    assert not any(new_state)
    assert not any(_frontier(src))


@pytest.mark.parametrize("thread_workers", [1, 2])
def test_auto_configured_executor_writes_actual_local_records(thread_workers, tmp_path):
    config = load_pipeline_from_yaml(json.dumps({
        "pipeline": {
            "name": "auto-frontier-physical",
            "thread_workers": thread_workers,
            "stream_flush_records": 500,
            "on_error": "abort",
            "schedule": {"type": "stream"},
            "source": {
                "type": "kafka", "brokers": ["unused:9092"], "topic": TOPIC,
                "enable_auto_commit": True,
            },
            "serializer_in": {"type": "json"}, "serializer_out": {"type": "ndjson"},
            "sink": {
                "type": "local", "path": str(tmp_path),
                "filename_template": "output.jsonl", "file_mode": "append",
            },
        },
    }))
    consumer = _consumer()
    consumer._client.cluster.cluster_id = "fixture"
    sdk = _kafka(consumer)
    batches = [_batch(0, "mixed"), _batch(10, "tombstones"), _batch(20, "payloads")]
    pending = iter(batches)
    stop = threading.Event()

    def poll(**_):
        try:
            return next(pending)
        except StopIteration:
            stop.set()
            return {}

    consumer.poll.side_effect = poll
    with patch.dict(sys.modules, {"kafka": sdk}):
        result = PipelineExecutor().stream_run(config, stop)
    expected = [json.loads(m.value) for b in batches for msgs in b.values()
                for m in msgs if m.value is not None]
    actual = [json.loads(row) for row in (tmp_path / "output.jsonl").read_text().splitlines()]
    if thread_workers == 1:
        assert actual == expected
    else:
        assert sorted(actual, key=lambda r: r["id"]) == sorted(expected, key=lambda r: r["id"])
    assert result.status is RunStatus.SUCCESS
    assert result.records_out == len(expected)
    assert sdk.KafkaConsumer.call_args.kwargs["enable_auto_commit"] is True
    consumer.commit.assert_not_called()
    assert consumer.end_offsets.call_count == len(batches)
