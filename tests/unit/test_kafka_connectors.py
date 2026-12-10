"""Tests for Kafka source connector and Kafka sink fast-path eligibility."""
from __future__ import annotations

import sys
import threading
import time
from collections import deque
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.kafka.sink import KafkaSink
from tram.connectors.kafka.source import KafkaSource
from tram.core.exceptions import SinkError, SourceError
from tram.interfaces.base_sink import DeliveryTier
from tram.interfaces.base_source import AckDisposition
from tram.serializers.json_serializer import JsonSerializer


class _TopicPartition:
    """Stand-in for kafka.TopicPartition (the connector ignores poll-dict keys).

    Value equality/hashing mirrors kafka's struct so assignment-set diffs and
    ``{TopicPartition} == {TopicPartition}`` assertions work without
    kafka-python installed (CI installs only the dev extra).
    """

    def __init__(self, topic: str, partition: int) -> None:
        self.topic = topic
        self.partition = partition

    def __eq__(self, other) -> bool:
        if not isinstance(other, _TopicPartition):
            return NotImplemented
        return (self.topic, self.partition) == (other.topic, other.partition)

    def __hash__(self) -> int:
        return hash((self.topic, self.partition))


class _OffsetAndMetadata:
    """Stand-in for kafka.OffsetAndMetadata (offset, metadata, leader_epoch)."""

    def __init__(self, offset: int, metadata: str = "", leader_epoch: int = -1) -> None:
        self.offset = offset
        self.metadata = metadata
        self.leader_epoch = leader_epoch


def _mock_kafka_module(consumer: MagicMock | None = None) -> MagicMock:
    """Mock kafka module with the stand-in structs bound, per the file's
    ``patch.dict(sys.modules, ...)`` convention: the connector's internal
    ``from kafka import TopicPartition / OffsetAndMetadata`` resolve to the
    stand-ins so commit offsets can be asserted directly without kafka-python
    installed. ``consumer``, when given, is what ``KafkaConsumer()`` returns."""
    mock_kafka = MagicMock()
    mock_kafka.TopicPartition = _TopicPartition
    mock_kafka.OffsetAndMetadata = _OffsetAndMetadata
    mock_kafka.ConsumerRebalanceListener = type("ConsumerRebalanceListener", (), {})
    if consumer is not None:
        mock_kafka.KafkaConsumer.return_value = consumer
    return mock_kafka


def _make_source(extra: dict | None = None) -> KafkaSource:
    cfg = {"brokers": ["kafka:9092"], "topic": "events"}
    if extra:
        cfg.update(extra)
    return KafkaSource(cfg)


class TestKafkaSourceGroupId:
    def test_default_group_id_uses_pipeline_name(self):
        src = KafkaSource({"brokers": ["b:9092"], "topic": "t", "_pipeline_name": "pm-ingest"})
        assert src.group_id == "pm-ingest"

    def test_explicit_group_id_overrides_pipeline_name(self):
        src = KafkaSource({"brokers": ["b:9092"], "topic": "t",
                           "group_id": "my-group", "_pipeline_name": "pm-ingest"})
        assert src.group_id == "my-group"

    def test_no_pipeline_name_fallback_to_tram(self):
        src = KafkaSource({"brokers": ["b:9092"], "topic": "t"})
        assert src.group_id == "tram"

    def test_none_group_id_falls_back_to_pipeline_name(self):
        # model_dump() returns None when group_id not set by user
        src = KafkaSource({"brokers": ["b:9092"], "topic": "t",
                           "group_id": None, "_pipeline_name": "fm-collect"})
        assert src.group_id == "fm-collect"

    def test_empty_string_group_id_falls_back_to_pipeline_name(self):
        # Empty string is also treated as "not set" since Kafka rejects empty group_id
        src = KafkaSource({"brokers": ["b:9092"], "topic": "t",
                           "group_id": "", "_pipeline_name": "my-pipeline"})
        assert src.group_id == "my-pipeline"


class TestKafkaManagedIntake:
    @pytest.mark.parametrize("ack_last", [False, True])
    def test_exhausted_poll_never_commits_undecided_records(self, ack_last):
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(topic="events", partition=0, offset=i, value=b"{}", key=None)
            for i in range(2)
        ]
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.side_effect = [{tp: messages}, RuntimeError("broker lost")]
        source = _make_source({"_ack_managed": True, "max_reconnect_attempts": 1})

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            next(reader)
            _, last_meta = next(reader)
            if ack_last:
                source.ack(last_meta, AckDisposition.DELIVERED)
            with pytest.raises(SourceError, match="broker lost"):
                next(reader)

        consumer.commit.assert_not_called()

    def test_decided_frontier_commits_on_next_poll(self):
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(topic="events", partition=0, offset=i, value=b"{}", key=None)
            for i in range(2)
        ]
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.side_effect = [{tp: messages}, {}, RuntimeError("broker lost")]
        source = _make_source({"_ack_managed": True, "max_reconnect_attempts": 1})

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            _, first_meta = next(reader)
            _, last_meta = next(reader)
            source.ack(last_meta, AckDisposition.DELIVERED)
            source.ack(first_meta, AckDisposition.DELIVERED)
            with pytest.raises(SourceError, match="broker lost"):
                next(reader)

        consumer.commit.assert_called_once()
        assert consumer.commit.call_args.args[0][tp].offset == 2


class TestKafkaFailureOwnership:
    def test_managed_stop_keeps_consumer_for_tail_decision_on_reader_thread(self):
        tp = _TopicPartition("events", 0)
        message = MagicMock(topic="events", partition=0, offset=0, value=b"{}", key=None)
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.return_value = {tp: [message]}
        source = _make_source({"_ack_managed": True})
        closed_threads = []
        consumer.close.side_effect = lambda: closed_threads.append(threading.get_ident())
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            _, meta = next(reader)
            watcher = threading.Thread(target=source.stop)
            watcher.start()
            watcher.join(timeout=2)
            reader.close()
            consumer.close.assert_not_called()
            source.ack(meta, AckDisposition.DELIVERED)
            source.close()
            source.close()

        consumer.commit.assert_called_once()
        assert consumer.commit.call_args.args[0][tp].offset == 1
        assert closed_threads == [threading.get_ident()]

    @pytest.mark.parametrize("thread_workers", [1, 2])
    @pytest.mark.parametrize("outcome", [
        "delivered", "filtered", "unconfirmed", "parse_error", "transform_error", "abort_error",
        "delayed_abort",
    ])
    def test_executor_single_partition_stream_commits_each_record_before_stop(
        self, thread_workers, outcome, tmp_path,
    ):
        import json

        from tram.connectors.local.sink import LocalSink
        from tram.core.context import RunStatus
        from tram.interfaces.base_sink import SinkCommitReceipt
        from tram.pipeline.executor import CheckpointResult, PipelineExecutor
        from tram.pipeline.loader import load_pipeline_from_yaml

        config = load_pipeline_from_yaml(json.dumps({"pipeline": {
            "name": "kafka-stream-frontier", "thread_workers": thread_workers,
            "on_error": "abort" if outcome in {"abort_error", "delayed_abort"} else "continue",
            "stream_flush_records": 1 if outcome == "delayed_abort" else 500,
            "schedule": {"type": "stream"},
            "transforms": ([{"type": "filter", "condition": "False"}]
                           if outcome == "filtered" else
                           [{"type": "filter", "condition": "1 / id"}]
                           if outcome == "transform_error" else []),
            "source": {
                "type": "kafka", "brokers": ["unused:9092"], "topic": "events",
            },
            "serializer_in": {"type": "json"}, "serializer_out": {"type": "ndjson"},
            "sink": {
                "type": "local", "path": str(tmp_path),
                "filename_template": "output.jsonl", "file_mode": "append",
            },
        }}))
        tp = _TopicPartition("events", 0)
        messages = [MagicMock(
            topic="events", partition=0, offset=i,
            value=json.dumps([{"id": i}]).encode(), key=None,
        ) for i in range(8 if outcome == "delayed_abort" else 3)]
        if outcome == "delayed_abort":
            for i, message in enumerate(messages):
                message.value = json.dumps([{
                    "id": i, "_polled_at": f"2026-10-13T00:00:{i:02d}Z",
                }]).encode()
        if outcome in {"parse_error", "abort_error"}:
            messages[0].value = b"malformed-json"
        consumer = MagicMock()
        consumer._client.cluster.cluster_id = "fixture-cluster"
        consumer.assignment.return_value = {tp}
        stop = threading.Event()
        polls = 0
        commits = []
        reader_thread = threading.get_ident()

        def poll(**kwargs):
            nonlocal polls
            polls += 1
            if polls == 1:
                return {tp: messages}
            stop.set()
            return {}

        def commit(offsets):
            assert consumer.close.call_count == 0
            frontier = offsets[tp].offset
            if outcome != "filtered":
                records = [json.loads(line) for line in
                           (tmp_path / "output.jsonl").read_text().splitlines()]
                expected = set(range(frontier))
                if outcome in {"parse_error", "transform_error"}:
                    expected.discard(0)
                assert {r["id"] for r in records}.issuperset(expected)
            commits.append((frontier, threading.get_ident()))

        consumer.poll.side_effect = poll
        consumer.commit.side_effect = commit
        checkpoint = MagicMock()
        checkpoint.checkpoint.return_value = CheckpointResult(
            committed=True, already_committed=False, checkpoint_id=1, state_revision=1,
        )
        original_commit = LocalSink.commit

        def sink_commit(sink, **kwargs):
            if outcome == "unconfirmed":
                return SinkCommitReceipt(
                    sink_key="fixture", tier=DeliveryTier.FSYNCED_LOCAL,
                    confirmed=False, notes="publication refused",
                )
            return original_commit(sink, **kwargs)

        with (
            patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}),
            patch.object(LocalSink, "commit", new=sink_commit),
        ):
            executor = PipelineExecutor(checkpoint_client=checkpoint)
            if outcome in {"abort_error", "delayed_abort"}:
                from tram.core.exceptions import TramError

                if outcome == "delayed_abort":
                    from tram.transforms.counter_delta import CounterDeltaTransform

                    released = threading.Event()

                    class DelayedCounter(CounterDeltaTransform):
                        def apply(self, records):
                            if records[0]["id"] == 0:
                                if thread_workers > 1:
                                    released.wait(0.2)
                                raise RuntimeError("earlier input failed")
                            return super().apply(records)

                    def checkpoint_after_gap(**kwargs):
                        released.set()
                        return CheckpointResult(
                            committed=True, already_committed=False,
                            checkpoint_id=1, state_revision=1,
                        )

                    checkpoint.checkpoint.side_effect = checkpoint_after_gap
                    transform = DelayedCounter({
                        "fields": ["id"], "first_sample": "pass", "key_fields": [],
                    })
                    with (
                        patch.object(executor, "_build_transforms", return_value=[transform]),
                        pytest.raises(TramError, match="earlier input failed"),
                    ):
                        executor.stream_run(config, stop)
                else:
                    with pytest.raises(TramError, match="Parse error"):
                        executor.stream_run(config, stop)
                assert commits == []
                checkpoint.checkpoint.assert_not_called()
                consumer.close.assert_called_once()
                return
            result = executor.stream_run(config, stop)

        assert result.status == (
            RunStatus.PARTIAL
            if outcome in {"unconfirmed", "parse_error", "transform_error"}
            else RunStatus.SUCCESS
        )
        if outcome == "filtered":
            assert not (tmp_path / "output.jsonl").exists()
        else:
            records = [json.loads(line) for line in
                       (tmp_path / "output.jsonl").read_text().splitlines()]
            assert sorted(records, key=lambda record: record["id"]) == [
                {"id": i} for i in range(3)
                if i != 0 or outcome not in {"parse_error", "transform_error"}
            ]
        assert commits == ([] if outcome == "unconfirmed" else [(3, reader_thread)])
        consumer.close.assert_called_once()

    def test_retained_partition_ack_survives_other_partition_revocation(self):
        a = _TopicPartition("events", 0)
        b = _TopicPartition("events", 1)
        consumer = MagicMock()
        consumer.assignment.return_value = {a, b}
        source = _make_source({"_ack_managed": True})
        source._consumer = consumer
        source._sync_assignment(consumer)
        epoch = source._assignment_epoch
        source._read_min[("events", 0)] = 0
        source._observed_offsets[("events", 0)] = deque([0, 1])
        consumer.assignment.return_value = {a}
        source._sync_assignment(consumer)
        source.ack({
            "kafka_topic": "events", "kafka_partition": 0,
            "kafka_offset": 0, "kafka_epoch": epoch,
        }, AckDisposition.DELIVERED)
        assert source._pending_commits == {("events", 0): 0}

    def test_same_assignment_callback_fences_old_completion(self):
        tp = _TopicPartition("events", 0)
        consumer = MagicMock()
        source = _make_source({"_ack_managed": True})
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            source._build_consumer()
        listener = consumer.subscribe.call_args.kwargs["listener"]
        source._consumer = consumer
        listener.on_partitions_assigned({tp})
        epoch = source._assignment_epoch
        source._read_min[("events", 0)] = 0
        source._observed_offsets[("events", 0)] = deque([0])
        listener.on_partitions_revoked({tp})
        listener.on_partitions_assigned({tp})
        source._read_min[("events", 0)] = 0
        source._observed_offsets[("events", 0)] = deque([0])
        source.ack({
            "kafka_topic": "events", "kafka_partition": 0,
            "kafka_offset": 0, "kafka_epoch": epoch,
        }, AckDisposition.DELIVERED)
        assert source._pending_commits == {}
        assert source._completed == {}

    @pytest.mark.parametrize("ack_order", [(0, 2), (2, 0)])
    def test_compacted_offset_gap_waits_only_for_observed_payloads(self, ack_order):
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(topic="events", partition=0, offset=i, value=b"{}", key=None)
            for i in (0, 2)
        ]
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.return_value = {tp: messages}
        source = _make_source({"_ack_managed": True})

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            metas: dict[int, dict] = {}
            for _ in range(2):
                _, meta = next(reader)
                metas[meta["kafka_offset"]] = meta
            source.ack(metas[ack_order[0]], AckDisposition.DELIVERED)
            if ack_order[0] == 2:
                assert source._pending_commits == {}
            else:
                assert source._pending_commits == {("events", 0): 0}
            source.ack(metas[ack_order[1]], AckDisposition.DELIVERED)
            reader.close()

        assert consumer.commit.call_args.args[0][tp].offset == 3

    @pytest.mark.parametrize("thread_workers", [1, 2])
    @pytest.mark.parametrize("batch_size", [1, 2])
    def test_executor_batch_boundary_commits_decided_records_before_close(
        self, thread_workers, batch_size
    ):
        import json

        from tram.core.context import RunStatus
        from tram.interfaces.base_sink import SinkCommitReceipt
        from tram.pipeline.executor import PipelineExecutor
        from tram.pipeline.loader import load_pipeline_from_yaml

        config = load_pipeline_from_yaml(f"""
pipeline:
  name: kafka-batch-frontier
  thread_workers: {thread_workers}
  batch_size: {batch_size}
  source:
    type: kafka
    brokers: [unused:9092]
    topic: events
  serializer_in:
    type: json
  serializer_out:
    type: json
  sink:
    type: local
    path: /tmp/unused-kafka-output
""")
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(
                topic="events", partition=0, offset=i,
                value=json.dumps([{"id": i}]).encode(), key=None,
            )
            for i in range(8)
        ]
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.return_value = {tp: messages}
        sink = MagicMock()
        sink.commit.return_value = SinkCommitReceipt(
            sink_key="fixture", tier=DeliveryTier.REMOTE_DURABLE, confirmed=True,
            notes="confirmed fixture write",
        )
        written = []
        sink.write.side_effect = lambda data, meta: written.extend(json.loads(data))
        reader_thread = threading.get_ident()
        commits = []

        def commit(offsets):
            assert consumer.close.call_count == 0
            assert sink.commit.call_count > 0
            commits.append((offsets[tp].offset, threading.get_ident()))

        consumer.commit.side_effect = commit
        executor = PipelineExecutor()
        with (
            patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}),
            patch.object(executor, "_build_sinks", return_value=[(sink, None, [])]),
        ):
            result = executor.batch_run(config)

        assert result.status == RunStatus.SUCCESS
        assert 0 < len(written) < 8
        assert sorted(record["id"] for record in written) == list(range(len(written)))
        assert commits == [(len(written), reader_thread)]
        consumer.close.assert_called_once()

    @pytest.mark.parametrize("change", ["newer_ack", "reset"])
    def test_failed_commit_never_overwrites_newer_or_new_session_state(self, change):
        source = _make_source({"_ack_managed": True})
        consumer = MagicMock()
        source._consumer = consumer
        source._pending_commits = {("events", 0): 4}

        def fail_commit(offsets):
            if change == "reset":
                source._reset_session_state()
            else:
                source.ack({
                    "kafka_topic": "events", "kafka_partition": 0,
                    "kafka_offset": 7, "kafka_epoch": source._assignment_epoch,
                }, AckDisposition.DELIVERED)
            raise RuntimeError("commit timed out")

        consumer.commit.side_effect = fail_commit
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module()}):
            source._drain_pending_commits(consumer)

        expected = {} if change == "reset" else {("events", 0): 7}
        assert source._pending_commits == expected

    @pytest.mark.parametrize("ack_first", [False, True])
    def test_managed_close_drains_only_decided_prefix(self, ack_first):
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(topic="events", partition=0, offset=i, value=b"{}", key=None)
            for i in range(2)
        ]
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.return_value = {tp: messages}
        source = _make_source({"_ack_managed": True})

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            _, meta = next(reader)
            if ack_first:
                source.ack(meta, AckDisposition.DELIVERED)
            reader.close()

        if ack_first:
            consumer.commit.assert_called_once()
            assert consumer.commit.call_args.args[0][tp].offset == 1
        else:
            consumer.commit.assert_not_called()
        consumer.close.assert_called_once()

    def test_failed_pending_commit_is_retried_without_new_ack(self):
        consumer = MagicMock()
        consumer.commit.side_effect = [RuntimeError("commit timed out"), None]
        source = _make_source({"_ack_managed": True})
        source._consumer = consumer
        source._pending_commits = {("events", 0): 4}

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module()}):
            source._drain_pending_commits(consumer)
            assert source._pending_commits == {("events", 0): 4}
            source._drain_pending_commits(consumer)

        assert consumer.commit.call_count == 2
        assert source._pending_commits == {}

    def test_repeated_poll_failure_exhausts_reconnect_budget(self):
        consumers = [MagicMock(), MagicMock()]
        for consumer in consumers:
            consumer.poll.side_effect = RuntimeError("broker lost")
        source = _make_source({"max_reconnect_attempts": 2})
        with (
            patch.object(source, "_build_consumer", side_effect=[
                *consumers, SourceError("unexpected third consumer")
            ]) as build,
            patch.object(source, "_sleep_interruptible", return_value=False),
        ):
            with pytest.raises(SourceError, match="after 2 reconnect attempts"):
                next(source.read())

        assert build.call_count == 2
        for consumer in consumers:
            consumer.close.assert_called_once()

    def test_successful_poll_resets_failure_streak(self):
        consumers = [MagicMock() for _ in range(3)]
        consumers[0].poll.side_effect = RuntimeError("broker lost")
        consumers[1].poll.side_effect = [{}, RuntimeError("broker lost")]
        consumers[2].poll.side_effect = RuntimeError("broker lost")
        source = _make_source({"max_reconnect_attempts": 2})
        with (
            patch.object(source, "_build_consumer", side_effect=consumers) as build,
            patch.object(source, "_sleep_interruptible", return_value=False),
        ):
            with pytest.raises(SourceError, match="after 2 reconnect attempts"):
                next(source.read())

        assert build.call_count == 3

    @pytest.mark.parametrize("first_value,ack_first,expected_offset", [
        (None, False, 2),
        (b"{}", True, 2),
        (b"{}", False, None),
    ])
    def test_managed_tombstones_advance_only_decided_prefix(
        self, first_value, ack_first, expected_offset
    ):
        tp = _TopicPartition("events", 0)
        messages = [
            MagicMock(topic="events", partition=0, offset=0, value=first_value, key=None),
            MagicMock(topic="events", partition=0, offset=1, value=None, key=None),
        ]
        sentinel = MagicMock(topic="events", partition=0, offset=2, value=b"next", key=None)
        consumer = MagicMock()
        consumer.assignment.return_value = {tp}
        consumer.poll.side_effect = [{tp: messages}, {tp: [sentinel]}]
        source = _make_source({"_ack_managed": True})

        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer)}):
            reader = source.read()
            if first_value is not None:
                _, meta = next(reader)
                if ack_first:
                    source.ack(meta, AckDisposition.DELIVERED)
            assert next(reader)[0] == b"next"
            if expected_offset is None:
                consumer.commit.assert_not_called()
                assert source._tombstone_offsets == {("events", 0): {1}}
            else:
                consumer.commit.assert_called_once()
                assert consumer.commit.call_args.args[0][tp].offset == expected_offset
                assert source._tombstone_offsets == {}
            reader.close()


class TestKafkaSourceConfig:
    def test_topic_string_wrapped_in_list(self):
        src = _make_source()
        assert src.topics == ["events"]

    def test_topic_list_preserved(self):
        src = KafkaSource({"brokers": ["b:9092"], "topic": ["a", "b"]})
        assert src.topics == ["a", "b"]

    def test_brokers_string_wrapped(self):
        src = KafkaSource({"brokers": "kafka:9092", "topic": "t"})
        assert src.brokers == ["kafka:9092"]

    def test_defaults(self):
        src = _make_source()
        assert src.auto_offset_reset == "latest"
        assert src.enable_auto_commit is False
        assert src.max_poll_records == 500
        assert src.security_protocol == "PLAINTEXT"

    def test_explicit_auto_commit_true_respected(self):
        src = _make_source({"enable_auto_commit": True})
        assert src.enable_auto_commit is True

    def test_consumer_built_with_auto_commit_disabled_by_default(self):
        mock_consumer = MagicMock()
        mock_consumer.poll.return_value = {}
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"_pipeline_name": "my-pipe"})
            src._build_consumer()

        call_kwargs = mock_kafka.KafkaConsumer.call_args[1]
        assert call_kwargs["enable_auto_commit"] is False

    def test_consumer_built_with_auto_commit_true_when_opted_in(self):
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = MagicMock()

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"_pipeline_name": "my-pipe", "enable_auto_commit": True})
            src._build_consumer()

        call_kwargs = mock_kafka.KafkaConsumer.call_args[1]
        assert call_kwargs["enable_auto_commit"] is True


class TestKafkaSourceConfigModel:
    def test_model_default_serializes_to_auto_commit_false(self):
        from tram.models.pipeline import KafkaSourceConfig

        cfg = KafkaSourceConfig(type="kafka", brokers=["b:9092"], topic="t")
        assert cfg.enable_auto_commit is False
        assert cfg.model_dump()["enable_auto_commit"] is False

    def test_model_explicit_auto_commit_true_preserved(self):
        from tram.models.pipeline import KafkaSourceConfig

        cfg = KafkaSourceConfig(
            type="kafka", brokers=["b:9092"], topic="t", enable_auto_commit=True
        )
        assert cfg.model_dump()["enable_auto_commit"] is True


class TestKafkaSourceImportError:
    def test_import_error_raises_source_error(self):
        with patch.dict(sys.modules, {"kafka": None}):
            src = _make_source()
            with pytest.raises(SourceError, match="kafka-python"):
                list(src.read())


class TestKafkaSourceRead:
    @staticmethod
    def _make_msg(value: bytes | None = b'{"x":1}', topic="events", partition=0,
                  offset=0, key: bytes | None = None):
        mock_msg = MagicMock()
        mock_msg.value = value
        mock_msg.topic = topic
        mock_msg.partition = partition
        mock_msg.offset = offset
        mock_msg.key = key
        return mock_msg

    @staticmethod
    def _mock_consumer(batches):
        """Mock kafka-python so ``poll()`` returns the given batches in order."""
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = batches

        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer
        return mock_kafka, mock_consumer

    def test_read_yields_messages(self):
        msg = self._make_msg(offset=42, key=b"mykey")
        sentinel = self._make_msg(value=b"SENTINEL", offset=43)
        mock_kafka, mock_consumer = self._mock_consumer(
            [{_TopicPartition("events", 0): [msg]},
             {_TopicPartition("events", 0): [sentinel]}]
        )

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"_pipeline_name": "pm-ingest"})
            it = src.read()
            results = [next(it)]

            assert len(results) == 1
            payload, meta = results[0]
            assert payload == b'{"x":1}'
            assert meta["kafka_topic"] == "events"
            assert meta["kafka_offset"] == 42
            assert meta["kafka_key"] == "mykey"

            # Pulling the next message resumes the generator past the end of the
            # first poll batch: the batch is now committed and the next one read.
            second = next(it)
            assert second[0] == b"SENTINEL"
            mock_consumer.commit.assert_called_once()
            it.close()

    def test_skips_none_value_messages(self):
        tombstone = self._make_msg(value=None)
        sentinel = self._make_msg(value=b"SENTINEL")
        mock_kafka, mock_consumer = self._mock_consumer(
            [{_TopicPartition("events", 0): [tombstone]},
             {_TopicPartition("events", 0): [sentinel]}]
        )

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source()
            it = src.read()
            # The tombstone batch yields nothing; its offsets are still committed
            # (the record needs no processing) before the next batch is polled.
            result = next(it)

        assert result[0] == b"SENTINEL"
        mock_consumer.commit.assert_called_once()
        it.close()

    def test_commit_called_after_full_batch_consumed(self):
        # Two-message poll batch. Commit must fire only after BOTH messages have
        # been handed to the caller (sink write / DLQ / skip resolved), i.e.
        # when the generator is resumed past the last message of the batch.
        msg1 = self._make_msg(offset=0)
        msg2 = self._make_msg(offset=1)
        sentinel = self._make_msg(value=b"SENTINEL", offset=2)
        mock_kafka, mock_consumer = self._mock_consumer(
            [{_TopicPartition("events", 0): [msg1, msg2]},
             {_TopicPartition("events", 0): [sentinel]}]
        )

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source()
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            mock_consumer.commit.assert_not_called()  # mid-batch: no commit
            assert next(it)[0] == b'{"x":1}'
            mock_consumer.commit.assert_not_called()  # still mid-batch

            # Resume past the batch end → commit fires, then the next batch is polled.
            assert next(it)[0] == b"SENTINEL"
            mock_consumer.commit.assert_called_once()
            it.close()

    def test_no_commit_when_generator_closed_mid_batch(self):
        # A sink error / run abort in the executor closes the generator while
        # the batch is only partially consumed (GeneratorExit at a yield).
        # Nothing may be committed, so the whole batch is re-polled (at-least-once).
        msg1 = self._make_msg(offset=0)
        msg2 = self._make_msg(offset=1)
        mock_kafka, mock_consumer = self._mock_consumer(
            [{_TopicPartition("events", 0): [msg1, msg2]}]
        )

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source()
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            it.close()  # simulates the executor aborting mid-batch

        mock_consumer.commit.assert_not_called()
        mock_consumer.close.assert_called_once()

    def test_commit_persists_before_consumer_error_on_next_batch(self):
        # The consumed batch is committed when the generator resumes past its
        # end, even if the following poll (next batch) then fails. Nothing is
        # committed for the batch that was never handed out.
        msg = self._make_msg(offset=0)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = [
            {_TopicPartition("events", 0): [msg]},
            RuntimeError("conn lost"),
        ]
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"max_reconnect_attempts": 1})
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            with pytest.raises(SourceError, match="Kafka consumer error"):
                next(it)  # resume past batch → commit → poll raises → reconnect exhausted

        mock_consumer.commit.assert_called_once()
        it.close()

    def test_no_explicit_commit_when_auto_commit_enabled(self):
        # Opting back into enable_auto_commit=true restores the legacy
        # at-most-once behavior: the consumer commits on its own ~5s timer and
        # the connector performs no explicit commit.
        msg = self._make_msg(offset=0)
        sentinel = self._make_msg(value=b"SENTINEL", offset=1)
        mock_kafka, mock_consumer = self._mock_consumer(
            [{_TopicPartition("events", 0): [msg]},
             {_TopicPartition("events", 0): [sentinel]}]
        )

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"enable_auto_commit": True})
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            assert next(it)[0] == b"SENTINEL"

        mock_consumer.commit.assert_not_called()
        it.close()

    def test_consumer_uses_correct_group_id(self):
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = MagicMock()

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = KafkaSource({"brokers": ["b:9092"], "topic": "t", "_pipeline_name": "my-pipe"})
            src._build_consumer()

        call_kwargs = mock_kafka.KafkaConsumer.call_args[1]
        assert call_kwargs["group_id"] == "my-pipe"

    def test_consumer_error_raises_source_error(self):
        mock_consumer = MagicMock()
        mock_consumer.poll.side_effect = RuntimeError("conn lost")
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            # max_reconnect_attempts=1 ensures test exits after one retry
            src = _make_source({"max_reconnect_attempts": 1})
            with pytest.raises(SourceError, match="Kafka consumer error"):
                list(src.read())

    def test_consumer_error_never_commits(self):
        # No finally-commit: offsets must not be persisted for a batch that was
        # handed out but not fully consumed when the consumer errors.
        msg = self._make_msg(offset=0)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = [
            {_TopicPartition("events", 0): [msg]},
            RuntimeError("conn lost"),
        ]
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"max_reconnect_attempts": 1})
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            with pytest.raises(SourceError, match="Kafka consumer error"):
                next(it)

        # Commit fired exactly once (for the fully consumed batch) before the
        # error; the partial/next batch is never committed.
        mock_consumer.commit.assert_called_once()
        it.close()


class TestKafkaSourceLag:
    def test_lag_sampled_once_per_poll_batch(self):
        """B4 regression: the end_offsets broker round-trip runs once per poll
        batch, never per message."""
        tp = _TopicPartition("events", 0)
        msg1 = TestKafkaSourceRead._make_msg(offset=0)
        msg2 = TestKafkaSourceRead._make_msg(offset=1)
        sentinel = TestKafkaSourceRead._make_msg(value=b"SENTINEL", offset=2)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = [tp]
        mock_consumer.end_offsets.return_value = {tp: 100}
        mock_consumer.position.return_value = 90
        mock_consumer.poll.side_effect = [
            {tp: [msg1, msg2]},
            {tp: [sentinel]},
        ]
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with (
            patch.dict(sys.modules, {"kafka": mock_kafka}),
            patch("tram.metrics.registry.KAFKA_LAG") as mock_gauge,
        ):
            src = _make_source({"_pipeline_name": "pm-ingest"})
            it = src.read()
            assert next(it)[0] == b'{"x":1}'   # msg1
            assert next(it)[0] == b'{"x":1}'   # msg2 — same batch
            assert next(it)[0] == b"SENTINEL"  # second poll batch
            it.close()

        # Three messages across two poll batches → exactly two end_offsets
        # calls, and one lag value recorded per batch.
        assert mock_consumer.end_offsets.call_count == 2
        assert mock_consumer.position.call_count == 2
        assert mock_gauge.labels.call_count == 2
        mock_gauge.labels.assert_called_with(
            pipeline="pm-ingest", topic="events", partition="0"
        )
        mock_gauge.labels.return_value.set.assert_called_with(10)


class TestKafkaSourceStop:
    def test_stop_terminates_idle_poll_loop(self):
        """A quiet topic (empty polls forever) must terminate promptly on stop()."""
        started = threading.Event()
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.return_value = {}
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"_pipeline_name": "pm-ingest"})

            def _poll(**kwargs):
                started.set()
                return {}

            mock_consumer.poll.side_effect = _poll
            it = src.read()
            results = []
            reader = threading.Thread(target=lambda: results.append(list(it)))
            reader.start()
            assert started.wait(timeout=2.0)
            src.stop()
            reader.join(timeout=2.0)

        assert results == [[]]
        mock_consumer.close.assert_called()
        mock_consumer.commit.assert_not_called()

    def test_stop_interrupts_reconnect_backoff(self):
        """stop() during a reconnect backoff must exit without retrying."""
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = RuntimeError("conn lost")
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source({"reconnect_delay_seconds": 60})
            it = src.read()
            results = []
            reader = threading.Thread(target=lambda: results.append(list(it)))
            reader.start()
            time.sleep(0.2)  # let the first failure enter the backoff sleep
            src.stop()
            reader.join(timeout=2.0)

        assert results == [[]]
        assert mock_consumer.poll.call_count == 1

    def test_stop_mid_batch_drains_batch_then_commits(self):
        """stop() must not abort an in-flight poll batch: the remaining messages
        are delivered and the batch committed (at-least-once), then the loop
        exits on the stop flag without reconnecting."""
        msg1 = TestKafkaSourceRead._make_msg(offset=0)
        msg2 = TestKafkaSourceRead._make_msg(offset=1)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.return_value = {_TopicPartition("events", 0): [msg1, msg2]}
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = _make_source()
            it = src.read()
            assert next(it)[0] == b'{"x":1}'
            src.stop()  # stop mid-batch
            assert next(it)[0] == b'{"x":1}'  # remaining message still delivered
            with pytest.raises(StopIteration):
                next(it)  # batch committed, then the stop flag ends the loop

        mock_consumer.commit.assert_called_once()
        # Note: this mock's commit() always succeeds, which simplifies the
        # real behavior — in production stop() has already closed the consumer
        # by the time the read loop reaches the per-batch commit, and
        # kafka-python's commit() on a closed consumer raises. That raise lands
        # in the read loop's stop-flag branch, which exits without reconnecting
        # and without committing (safe no-commit direction: the batch is
        # re-polled on restart, preserving at-least-once). The mock here only
        # pins the loop structure, not the closed-consumer failure mode.
        assert mock_consumer.poll.call_count == 1


class TestKafkaSourceEpochFrontier:
    """V18-01 §7: per-partition completed frontiers + assignment-epoch fencing.

    The kafka module is mocked via ``sys.modules`` (the file's convention)
    with ``TopicPartition`` bound to the ``_TopicPartition`` stand-in and a
    matching ``_OffsetAndMetadata`` stand-in, so the explicit frontier values
    are asserted directly without kafka-python installed (CI installs only
    the dev extra); the consumer itself stays a MagicMock.
    """

    @pytest.fixture(autouse=True)
    def _kafka_structs(self):
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module()}):
            yield

    @staticmethod
    def _make_source(extra: dict | None = None) -> KafkaSource:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if extra:
            cfg.update(extra)
        return KafkaSource(cfg)

    def test_ack_commits_completed_partition_frontier(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 3

        src.ack(
            {"kafka_topic": "events", "kafka_partition": 0, "kafka_offset": 5,
             "kafka_epoch": 3},
            AckDisposition.DELIVERED,
        )
        # ack() only records the advance — the reader thread's drain commits.
        mock_consumer.commit.assert_not_called()
        assert src._pending_commits == {("events", 0): 5}
        src._drain_pending_commits(mock_consumer)

        offsets = mock_consumer.commit.call_args[0][0]
        assert len(offsets) == 1
        tp = next(iter(offsets))
        assert tp.topic == "events"
        assert tp.partition == 0
        assert offsets[tp].offset == 6  # frontier + 1 = next resume offset
        assert src._completed == {("events", 0): 5}
        assert src._pending_commits == {}

    def test_stale_epoch_ack_cannot_commit(self):
        """A completion read under an old assignment epoch never advances a
        new assignment's frontier and never commits."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 4

        src.ack(
            {"kafka_topic": "events", "kafka_partition": 0, "kafka_offset": 5,
             "kafka_epoch": 3},
            AckDisposition.DELIVERED,
        )

        mock_consumer.commit.assert_not_called()
        assert src._completed == {}
        assert src._pending_commits == {}

    def test_ack_without_active_consumer_skips(self):
        src = self._make_source()
        src._consumer = None
        src._assignment_epoch = 0

        src.ack(
            {"kafka_topic": "events", "kafka_partition": 0, "kafka_offset": 5,
             "kafka_epoch": 0},
            AckDisposition.DELIVERED,
        )

        assert src._completed == {}

    def test_ack_commits_only_completed_partitions(self):
        """Each completion commits exactly its own partition's explicit offset
        — once the reader thread drains the pending set."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1

        src.ack(
            {"kafka_topic": "events", "kafka_partition": 0, "kafka_offset": 9,
             "kafka_epoch": 1},
            AckDisposition.FILTERED,
        )
        src._drain_pending_commits(mock_consumer)
        offsets = mock_consumer.commit.call_args[0][0]
        assert len(offsets) == 1
        assert next(iter(offsets)).partition == 0
        assert next(iter(offsets.values())).offset == 10

        # A different partition commits only its own frontier.
        src.ack(
            {"kafka_topic": "events", "kafka_partition": 2, "kafka_offset": 4,
             "kafka_epoch": 1},
            AckDisposition.DLQ,
        )
        src._drain_pending_commits(mock_consumer)
        offsets2 = mock_consumer.commit.call_args[0][0]
        assert len(offsets2) == 1
        assert next(iter(offsets2)).partition == 2
        assert next(iter(offsets2.values())).offset == 5

    def test_assignment_change_bumps_epoch_and_drops_revoked_frontier(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = [_TopicPartition("events", 1)]
        src._assigned = {_TopicPartition("events", 0)}
        src._completed = {("events", 0): 5, ("events", 1): 3}

        src._sync_assignment(mock_consumer)

        assert src._assignment_epoch == 1
        assert src._assigned == {_TopicPartition("events", 1)}
        # Revoked partition's frontier is dropped; the still-owned one is kept.
        assert src._completed == {("events", 1): 3}

    def test_stale_epoch_batch_commit_skipped(self):
        """A batch consumed across a rebalance is not committed by the legacy
        path — the new owner re-polls from the last committed offsets."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 2

        tp = _TopicPartition("events", 0)
        src._commit_batch(mock_consumer, {tp: 9}, epoch=1)  # stale
        mock_consumer.commit.assert_not_called()

        src._commit_batch(mock_consumer, {tp: 9}, epoch=2)  # current
        mock_consumer.commit.assert_called_once()

    def test_read_meta_carries_epoch_and_ack_commits(self):
        """End-to-end: the read loop tags metas with the assignment epoch and
        acking that meta records the frontier commit, which the reader thread
        drains on the next poll iteration."""
        msg = TestKafkaSourceRead._make_msg(offset=42)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = [
            {_TopicPartition("events", 0): [msg]},
            {_TopicPartition("events", 0): [
                TestKafkaSourceRead._make_msg(value=b"SENTINEL", offset=43)]},
        ]
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = self._make_source()
            it = src.read()
            _payload, meta = next(it)
            assert "kafka_epoch" in meta
            src.ack(meta, AckDisposition.DELIVERED)
            mock_consumer.commit.assert_not_called()  # ack never commits directly
            assert src._pending_commits == {("events", 0): 42}
            # Resuming the generator past the batch polls again: the legacy
            # batch commit fires when the generator resumes past batch 1, then
            # the reader thread drains the pending ack commit before the next
            # batch is yielded — both on the reader thread, never racing.
            assert next(it)[0] == b"SENTINEL"
            assert mock_consumer.commit.call_count == 2
            offsets = mock_consumer.commit.call_args[0][0]
            assert len(offsets) == 1
            assert src._pending_commits == {}
            it.close()

    def test_ack_noop_when_auto_commit_enabled(self):
        src = self._make_source({"enable_auto_commit": True})
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 0

        src.ack(
            {"kafka_topic": "events", "kafka_partition": 0, "kafka_offset": 1,
             "kafka_epoch": 0},
            AckDisposition.DELIVERED,
        )

        mock_consumer.commit.assert_not_called()
        assert src._completed == {}


class TestKafkaSourceGapFrontier:
    """V18-01 §7 / plan C: gap-aware per-partition completed frontiers.

    Per-record ack completion for threaded execution: a partition's committable
    frontier advances only across its contiguous completed prefix — never past
    a queued/in-flight record — and completion order is independent of read
    order. Out-of-order completions sit in a per-partition gap set until the
    missing offsets complete; tombstones (recorded by read()) are bridged by
    the frontier sweep without firing a commit of their own.

    The kafka module is mocked via ``sys.modules`` (the file's convention)
    with the ``_TopicPartition`` / ``_OffsetAndMetadata`` stand-ins bound, so
    the tests run without kafka-python installed.
    """

    @pytest.fixture(autouse=True)
    def _kafka_structs(self):
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module()}):
            yield

    @staticmethod
    def _make_source(extra: dict | None = None) -> KafkaSource:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if extra:
            cfg.update(extra)
        return KafkaSource(cfg)

    @staticmethod
    def _ack(src: KafkaSource, partition: int, offset: int, epoch: int = 1) -> None:
        """Ack one record, then drain the pending commits like the reader
        thread's poll loop does (V18-02: ack() itself never commits)."""
        src.ack(
            {"kafka_topic": "events", "kafka_partition": partition,
             "kafka_offset": offset, "kafka_epoch": epoch},
            AckDisposition.DELIVERED,
        )
        src._drain_pending_commits(src._consumer)

    @staticmethod
    def _committed_offsets(consumer) -> dict[int, int]:
        """Map partition → committed resume offset from the last commit call."""
        offsets = consumer.commit.call_args[0][0]
        return {tp.partition: om.offset for tp, om in offsets.items()}

    def test_out_of_order_completion_never_commits_past_gap(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}  # partition read from offset 5

        # Record 7 completes before 5 and 6: the gap at 5/6 blocks any commit.
        self._ack(src, 0, 7)
        mock_consumer.commit.assert_not_called()
        assert src._completed == {}  # frontier did not advance
        assert src._completed_ooo == {("events", 0): {7}}

        # Record 5 completes; 6 is still queued/in-flight → frontier 5, so the
        # commit (resume 6) never passes the in-flight record 6.
        self._ack(src, 0, 5)
        assert self._committed_offsets(mock_consumer) == {0: 6}
        assert src._completed == {("events", 0): 5}
        assert src._completed_ooo == {("events", 0): {7}}

    def test_closing_gap_advances_frontier_across_it(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}  # partition read from offset 5

        self._ack(src, 0, 7)
        mock_consumer.commit.assert_not_called()
        self._ack(src, 0, 5)
        assert self._committed_offsets(mock_consumer) == {0: 6}

        # Acknowledging 6 closes the gap: the frontier sweeps 6→7 (7 was
        # already completed out of order) and commits resume offset 8.
        self._ack(src, 0, 6)
        assert self._committed_offsets(mock_consumer) == {0: 8}
        assert src._completed == {("events", 0): 7}
        assert src._completed_ooo == {}

    def test_in_flight_record_blocks_the_commit(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}  # partition read from offset 5

        self._ack(src, 0, 5)  # contiguous prefix 5 → commit resume 6
        assert self._committed_offsets(mock_consumer) == {0: 6}

        # Record 8 completes while 6/7 are still queued/in-flight: no advance.
        self._ack(src, 0, 8)
        assert mock_consumer.commit.call_count == 1
        assert src._completed == {("events", 0): 5}
        assert src._completed_ooo == {("events", 0): {8}}

        # Record 6 completes; 7 still in flight → frontier 6 only.
        self._ack(src, 0, 6)
        assert mock_consumer.commit.call_count == 2
        assert self._committed_offsets(mock_consumer) == {0: 7}
        assert src._completed == {("events", 0): 6}
        assert src._completed_ooo == {("events", 0): {8}}

        # Record 7 completes → sweep 6→7→8, commit resume 9.
        self._ack(src, 0, 7)
        assert mock_consumer.commit.call_count == 3
        assert self._committed_offsets(mock_consumer) == {0: 9}
        assert src._completed == {("events", 0): 8}
        assert src._completed_ooo == {}

    def test_revoke_drops_gap_tracking(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = [_TopicPartition("events", 1)]
        src._assigned = {_TopicPartition("events", 0)}
        src._completed = {("events", 0): 4}
        src._completed_ooo = {("events", 0): {7}, ("events", 1): {5}}
        src._tombstone_offsets = {("events", 0): {6}, ("events", 1): {4}}
        src._read_min = {("events", 0): 4, ("events", 1): 5}

        src._sync_assignment(mock_consumer)

        assert src._assignment_epoch == 1
        assert src._assigned == {_TopicPartition("events", 1)}
        # Revoked partition's frontier, out-of-order, tombstone, and read
        # tracking are dropped; the still-owned partition keeps its state.
        assert src._completed == {}
        assert src._completed_ooo == {("events", 1): {5}}
        assert src._tombstone_offsets == {("events", 1): {4}}
        assert src._read_min == {("events", 1): 5}

    def test_stale_epoch_completion_never_touches_gap_state(self):
        """A completion read under an old assignment epoch never advances a new
        assignment's frontier and never touches its gap state."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 4
        src._completed = {("events", 0): 3}
        src._completed_ooo = {("events", 0): {9}}

        self._ack(src, 0, 4, epoch=3)  # stale

        mock_consumer.commit.assert_not_called()
        assert src._completed == {("events", 0): 3}
        assert src._completed_ooo == {("events", 0): {9}}

    def test_tombstone_offset_bridged_without_its_own_commit(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}  # partition read from offset 5
        src._tombstone_offsets = {("events", 0): {6}}  # tombstone read at 6

        # Acknowledging 5 sweeps the tombstone at 6 → frontier 6, commit resume 7.
        self._ack(src, 0, 5)
        assert self._committed_offsets(mock_consumer) == {0: 7}
        assert src._completed == {("events", 0): 6}
        assert src._tombstone_offsets == {}

    def test_tombstone_only_partition_never_commits_via_ack_path(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._tombstone_offsets = {("events", 0): {0, 1, 2}}

        # No payload record is ever acked → the frontier never advances and no
        # ack-path commit fires; a tombstone-only partition is covered only by
        # the legacy batch path.
        assert src._completed == {}
        mock_consumer.commit.assert_not_called()

    def test_multi_partition_interleaved_completion_commits_independently(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5, ("events", 1): 9}

        self._ack(src, 0, 5)  # p0 frontier 5 → commit p0 resume 6
        assert self._committed_offsets(mock_consumer) == {0: 6}
        self._ack(src, 1, 9)  # p1 frontier 9 → commit p1 resume 10
        assert self._committed_offsets(mock_consumer) == {1: 10}
        self._ack(src, 0, 8)  # p0 gap at 6/7 → no commit
        assert mock_consumer.commit.call_count == 2
        assert src._completed_ooo == {("events", 0): {8}}
        self._ack(src, 0, 6)  # p0 frontier 6, gap at 7 → commit p0 resume 7
        assert self._committed_offsets(mock_consumer) == {0: 7}
        self._ack(src, 0, 7)  # p0 sweep 6→7→8 → commit p0 resume 9
        assert self._committed_offsets(mock_consumer) == {0: 9}

        assert src._completed == {("events", 0): 8, ("events", 1): 9}
        assert src._completed_ooo == {}

    def test_duplicate_ack_does_not_recommit(self):
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}

        self._ack(src, 0, 5)
        assert mock_consumer.commit.call_count == 1
        self._ack(src, 0, 5)  # duplicate → ignored, no spurious commit
        assert mock_consumer.commit.call_count == 1
        assert src._completed == {("events", 0): 5}
        self._ack(src, 0, 6)  # sequential completion still advances
        assert mock_consumer.commit.call_count == 2
        assert self._committed_offsets(mock_consumer) == {0: 7}

    def test_legacy_batch_commit_path_unchanged(self):
        """The batch-boundary commit path keeps its exact behavior for
        non-strict/legacy pipelines: epoch-guarded, commits the batch-observed
        frontier, and never touches the per-record gap tracking."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 2
        src._completed = {("events", 0): 3}
        src._completed_ooo = {("events", 0): {8}}
        src._tombstone_offsets = {("events", 0): {6}}
        src._read_min = {("events", 0): 3}

        src._commit_batch(mock_consumer, {_TopicPartition("events", 0): 9}, epoch=1)
        mock_consumer.commit.assert_not_called()  # stale epoch: skipped

        src._commit_batch(mock_consumer, {_TopicPartition("events", 0): 9}, epoch=2)
        assert self._committed_offsets(mock_consumer) == {0: 10}  # resume past 9

        # Gap tracking is untouched by the batch path.
        assert src._completed == {("events", 0): 3}
        assert src._completed_ooo == {("events", 0): {8}}
        assert src._tombstone_offsets == {("events", 0): {6}}
        assert src._read_min == {("events", 0): 3}

    def test_read_records_tombstones_so_ack_can_bridge_them(self):
        """read() records tombstone offsets; a payload ack sweeps across them
        (no per-record completion for the tombstone) and commits the payload
        frontier."""
        tp = _TopicPartition("events", 0)
        tombstone0 = TestKafkaSourceRead._make_msg(value=None, offset=0)
        payload1 = TestKafkaSourceRead._make_msg(offset=1)
        tombstone2 = TestKafkaSourceRead._make_msg(value=None, offset=2)
        payload3 = TestKafkaSourceRead._make_msg(offset=3)
        sentinel = TestKafkaSourceRead._make_msg(value=b"SENTINEL", offset=4)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = [
            {tp: [tombstone0, payload1, tombstone2, payload3]},
            {tp: [sentinel]},
        ]

        # Mock the kafka module with KafkaConsumer returning mock_consumer
        # and the stand-in structs bound, so the source's internal imports
        # resolve without kafka-python installed and the commit offsets are
        # asserted directly (the file's sys.modules convention).
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module(consumer=mock_consumer)}):
            src = self._make_source()
            it = src.read()
            _payload, meta1 = next(it)  # offset 1
            _payload, meta3 = next(it)  # offset 3
            assert src._read_min == {("events", 0): 0}
            assert src._tombstone_offsets == {("events", 0): {0, 2}}
            assert src._completed == {}

            # Out-of-order completion (3 before 1): the sweep bridges tombstone
            # 0 only — record 1 is still queued/in-flight, so the frontier stops
            # at 0 and the commit (resume 1) never passes it. The reader thread
            # drains the recorded pending commit.
            src.ack(meta3, AckDisposition.DELIVERED)
            src._drain_pending_commits(mock_consumer)
            assert self._committed_offsets(mock_consumer) == {0: 1}
            assert src._completed == {("events", 0): 0}
            assert src._completed_ooo == {("events", 0): {3}}
            assert src._tombstone_offsets == {("events", 0): {2}}

            # Closing the gap (1) sweeps record 1, tombstone 2, and the
            # already-completed 3 → frontier 3, commit resume 4.
            src.ack(meta1, AckDisposition.DELIVERED)
            src._drain_pending_commits(mock_consumer)
            assert self._committed_offsets(mock_consumer) == {0: 4}
            assert src._completed == {("events", 0): 3}
            assert src._completed_ooo == {}
            assert src._tombstone_offsets == {}
            it.close()


class TestKafkaCommitSerialization:
    """V18-02: reader-thread-owned commit dispatch.

    ``ack()`` records a frontier advance in a pending-commit set under the lock
    and NEVER calls ``consumer.commit`` — kafka-python consumers are not
    thread-safe for concurrent commits, and racing worker-thread commits could
    land oldest-last (re-processing on restart). The poll loop (reader thread)
    drains the pending set and issues at most one consolidated commit per
    partition per drain, epoch-fenced (revoke/session reset clears pending).

    The kafka module is mocked via ``sys.modules`` (the file's convention)
    with the ``_TopicPartition`` / ``_OffsetAndMetadata`` stand-ins bound, so
    the tests run without kafka-python installed.
    """

    @pytest.fixture(autouse=True)
    def _kafka_structs(self):
        with patch.dict(sys.modules, {"kafka": _mock_kafka_module()}):
            yield

    @staticmethod
    def _make_source(extra: dict | None = None) -> KafkaSource:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if extra:
            cfg.update(extra)
        return KafkaSource(cfg)

    @staticmethod
    def _ack(src: KafkaSource, partition: int, offset: int, epoch: int = 1) -> None:
        src.ack(
            {"kafka_topic": "events", "kafka_partition": partition,
             "kafka_offset": offset, "kafka_epoch": epoch},
            AckDisposition.DELIVERED,
        )

    @staticmethod
    def _committed_offsets(consumer) -> dict[int, int]:
        offsets = consumer.commit.call_args[0][0]
        return {tp.partition: om.offset for tp, om in offsets.items()}

    def test_worker_thread_acks_never_commit_directly(self):
        """Concurrent acks from worker threads only record completion under the
        lock; the reader thread's drain issues exactly one consolidated commit
        for the partition."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 0}

        errors: list[BaseException] = []

        def _worker(offset: int) -> None:
            try:
                self._ack(src, 0, offset)
            except Exception as exc:  # pragma: no cover - failure surface
                errors.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        # All five offsets completed contiguously → frontier 4 recorded, but
        # no thread ever touched the consumer.
        mock_consumer.commit.assert_not_called()
        assert src._completed == {("events", 0): 4}
        assert src._pending_commits == {("events", 0): 4}

        # The reader thread drains: one consolidated commit, resume offset 5.
        src._drain_pending_commits(mock_consumer)
        assert mock_consumer.commit.call_count == 1
        assert self._committed_offsets(mock_consumer) == {0: 5}
        assert src._pending_commits == {}

    def test_concurrent_ack_race_one_commit_per_advance(self):
        """Concurrent acks with an in-flight gap: a drain issues one commit
        only when the frontier actually advances; the gap never commits past
        the queued/in-flight record."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 0}

        # Offset 2 completes while 0/1 are queued/in-flight: no advance.
        self._ack(src, 0, 2)
        assert src._completed == {}
        assert src._pending_commits == {}
        src._drain_pending_commits(mock_consumer)
        mock_consumer.commit.assert_not_called()

        # 0 and 1 complete concurrently → the frontier sweeps 0→1→2; the drain
        # issues exactly one consolidated commit for the partition.
        def _worker(offset: int) -> None:
            self._ack(src, 0, offset)

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in (0, 1)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert src._completed == {("events", 0): 2}
        assert src._pending_commits == {("events", 0): 2}
        src._drain_pending_commits(mock_consumer)
        assert mock_consumer.commit.call_count == 1
        assert self._committed_offsets(mock_consumer) == {0: 3}

    def test_revoke_clears_pending_commits(self):
        """A revoked partition's pending commits are dropped with its frontier
        — the new owner re-polls from the last committed offsets."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}
        self._ack(src, 0, 5)
        assert src._pending_commits == {("events", 0): 5}

        mock_consumer.assignment.return_value = [_TopicPartition("events", 1)]
        src._assigned = {_TopicPartition("events", 0)}
        src._sync_assignment(mock_consumer)

        assert src._assignment_epoch == 2
        assert src._pending_commits == {}  # revoked: never drained, never committed
        src._drain_pending_commits(mock_consumer)
        mock_consumer.commit.assert_not_called()

    def test_session_reset_clears_pending_commits(self):
        """A new consumer session drops every pending commit — in-flight
        completions from the old session can never commit on the new consumer."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}
        self._ack(src, 0, 5)
        assert src._pending_commits == {("events", 0): 5}

        src._reset_session_state()

        assert src._assignment_epoch == 2
        assert src._pending_commits == {}
        assert src._completed == {}
        src._drain_pending_commits(mock_consumer)
        mock_consumer.commit.assert_not_called()

    def test_stale_epoch_ack_records_no_pending_commit(self):
        """A stale-epoch completion never records a pending commit, so a drain
        can never commit it for a new assignment."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 4
        src._read_min = {("events", 0): 0}

        self._ack(src, 0, 5, epoch=3)  # stale

        assert src._pending_commits == {}
        src._drain_pending_commits(mock_consumer)
        mock_consumer.commit.assert_not_called()

    def test_drain_captures_pending_whole_and_clears(self):
        """The drain captures the pending set atomically under the lock; a
        second drain with no new advances commits nothing."""
        src = self._make_source()
        mock_consumer = MagicMock()
        src._consumer = mock_consumer
        src._assignment_epoch = 1
        src._read_min = {("events", 0): 5}
        self._ack(src, 0, 5)

        src._drain_pending_commits(mock_consumer)
        assert mock_consumer.commit.call_count == 1
        src._drain_pending_commits(mock_consumer)
        assert mock_consumer.commit.call_count == 1  # nothing pending
        assert src._pending_commits == {}


class TestKafkaSinkFastPath:
    """Kafka sink single-message fast path (perf follow-up 2026-10-07).

    When the executor already supplied ``output_record_count`` and the payload
    is already-serialized bytes within both caps (and the sink is keyless),
    ``KafkaSink.write`` sends it as ONE message without re-parsing records or
    re-serializing via ``chunk_records_by_caps``. Every ineligibility reason
    falls back to the legacy parse-and-chunk path (parse is invoked).
    """

    _JSON_META = {"serializer_type": "json", "serializer_config": {"type": "json"}}

    @staticmethod
    def _make_sink(config_extra: dict | None = None) -> KafkaSink:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if config_extra:
            cfg.update(config_extra)
        return KafkaSink(cfg)

    @staticmethod
    def _serialized_records(count: int = 2) -> bytes:
        return JsonSerializer({}).serialize([{"seq": i} for i in range(count)])

    def test_fast_path_sends_single_message_without_reparse(self):
        """Eligible batch: no re-parse, no chunk re-serialization, exactly one
        send carrying the exact payload bytes (keyless → no key)."""
        data = self._serialized_records(2)
        sink = self._make_sink()
        producer = MagicMock()
        sink._producer = producer

        with (
            patch.object(sink, "_parse_payload") as mock_parse,
            patch("tram.connectors.kafka.sink.chunk_records_by_caps") as mock_chunk,
        ):
            sink.write(data, dict(self._JSON_META, output_record_count=2))

        mock_parse.assert_not_called()  # no re-parse of the payload
        mock_chunk.assert_not_called()  # no per-record re-serialization
        assert producer.send.call_count == 1
        call = producer.send.call_args
        assert call.kwargs["value"] is data  # exact payload bytes, byte-faithful
        assert call.kwargs["key"] is None  # keyless batch → no key

    @pytest.mark.parametrize(
        ("config_extra", "meta_extra"),
        [
            (None, None),  # count missing
            (None, {"output_record_count": 0}),  # count 0
            ({"chunk_records": 2}, {"output_record_count": 3}),  # count > record cap
            ({"chunk_bytes": 10}, {"output_record_count": 2}),  # payload > byte cap
            ({"key_field": "seq"}, {"output_record_count": 2}),  # key configured
        ],
    )
    def test_fast_path_falls_back_to_legacy_when_ineligible(
        self, config_extra, meta_extra
    ):
        """Each ineligibility reason takes the legacy path: parse is invoked."""
        data = self._serialized_records(2)
        sink = self._make_sink(config_extra)
        producer = MagicMock()
        sink._producer = producer
        meta = dict(self._JSON_META)
        if meta_extra:
            meta.update(meta_extra)

        with patch.object(sink, "_parse_payload", wraps=sink._parse_payload) as mock_parse:
            sink.write(data, meta)

        mock_parse.assert_called_once_with(data, meta)


class TestKafkaSinkDelivery:
    """Kafka sink delivery tier and commit barrier (V18-01 sections 6 and 12.1).

    Audit finding (pending decision 1): the producer default is already
    ``acks=all``, and weaker acks configurations are now rejected at
    construction — no path may restore weaker-ack false success silently.
    Real broker durability (acks=all honored, flush drains) is only provable
    against a live broker (V18-02 broker-test gate).
    """

    @staticmethod
    def _make_sink(config_extra: dict | None = None) -> KafkaSink:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if config_extra:
            cfg.update(config_extra)
        return KafkaSink(cfg)

    def test_delivery_capability_declared_remote_durable(self):
        cap = KafkaSink.delivery_capability
        assert cap is not None
        assert cap.tier == DeliveryTier.REMOTE_DURABLE
        assert cap.replay_safe is False

    def test_default_acks_is_all(self):
        assert self._make_sink().acks == "all"

    def test_producer_built_with_acks_all(self):
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaProducer.return_value = MagicMock()

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            sink = self._make_sink()
            sink._get_producer()

        assert mock_kafka.KafkaProducer.call_args[1]["acks"] == "all"

    @pytest.mark.parametrize("weak", ["0", "1", 0, 1, "none", None])
    def test_weaker_acks_rejected_fail_closed(self, weak):
        with pytest.raises(SinkError, match="acks"):
            self._make_sink({"acks": weak})

    def test_minus_one_acks_accepted(self):
        assert self._make_sink({"acks": "-1"}).acks == "-1"
        assert self._make_sink({"acks": -1}).acks == -1

    def test_commit_confirms_remote_durable_and_flushes(self):
        sink = self._make_sink()
        producer = MagicMock()
        sink._producer = producer

        receipt = sink.commit()

        assert receipt.tier == DeliveryTier.REMOTE_DURABLE
        assert receipt.confirmed is True
        assert "acks=all" in receipt.notes
        producer.flush.assert_called_once()

    def test_commit_without_producer_is_confirmed_barrier(self):
        sink = self._make_sink()
        receipt = sink.commit()
        assert receipt.tier == DeliveryTier.REMOTE_DURABLE
        assert receipt.confirmed is True

    def test_commit_flush_failure_raises_sink_error(self):
        sink = self._make_sink()
        producer = MagicMock()
        producer.flush.side_effect = RuntimeError("broker unreachable")
        sink._producer = producer

        with pytest.raises(SinkError, match="commit flush failed"):
            sink.commit()

    def test_commit_honors_deadline(self):
        sink = self._make_sink()
        producer = MagicMock()
        sink._producer = producer

        with pytest.raises(SinkError, match="deadline"):
            sink.commit(deadline=time.monotonic() - 1)
        producer.flush.assert_not_called()

    def test_latched_error_defaults_to_none(self):
        # kafka-python buffers no delivery errors this path can miss: every
        # send future is awaited in write() (future.get), so failures surface
        # synchronously as SinkError. Only a live broker could prove acks=all
        # is honored end to end (V18-02 broker-test gate).
        assert self._make_sink().latched_error() is None


class TestKafkaSourceUnitIdentity:
    """V18-01 §7 replay identity: ``{cluster_incarnation}/{topic}/{partition}``.

    The incarnation is the component that changes only when committed offsets
    stop being meaningful (a new cluster, or an operator-approved reset), so
    the identity is stable across rebalances, consumer-session resets, and
    worker restarts within one incarnation — checkpoint rows upsert in place
    and the frontier (the per-partition committed offset) advances. The
    offset is never part of the identity: embedding it would mint a new
    checkpoint row per record instead of advancing the partition's frontier.
    """

    @staticmethod
    def _make_source(extra: dict | None = None) -> KafkaSource:
        cfg = {"brokers": ["kafka:9092"], "topic": "events"}
        if extra:
            cfg.update(extra)
        return KafkaSource(cfg)

    @staticmethod
    def _meta(partition: int = 0, offset: int = 42, topic: str = "events") -> dict:
        return {
            "kafka_topic": topic,
            "kafka_partition": partition,
            "kafka_offset": offset,
            "kafka_epoch": 3,
        }

    @staticmethod
    def _consumer_with_cluster(cluster_id: str) -> MagicMock:
        consumer = MagicMock()
        consumer._client.cluster.cluster_id = cluster_id
        return consumer

    def test_identity_format_and_partition_distinctness(self):
        src = self._make_source({"cluster_incarnation": "inc-abc123"})
        assert src.source_unit_id(self._meta(partition=0)) == "inc-abc123/events/0"
        assert src.source_unit_id(self._meta(partition=1)) == "inc-abc123/events/1"
        assert src.source_unit_id(self._meta(topic="orders")) == "inc-abc123/orders/0"
        assert src.source_unit_id(self._meta(partition=0)) != src.source_unit_id(
            self._meta(partition=1)
        )

    def test_source_unit_id_is_an_override(self):
        """The connector declares the identity — the strict-validation override
        detection and the executor's source_unit_id preference both key on
        this (the BaseSource default is None)."""
        from tram.interfaces.base_source import BaseSource

        assert KafkaSource.source_unit_id is not BaseSource.source_unit_id

    def test_source_unit_id_none_without_identity(self):
        src = self._make_source()  # no override, no active consumer
        assert src.source_unit_id(self._meta()) is None
        assert src.source_unit_id({}) is None
        assert src.source_unit_id({"kafka_topic": "t"}) is None
        assert src.source_unit_id({"kafka_partition": 0}) is None

    def test_identity_never_embeds_the_offset(self):
        """The unit is the partition, not the record: different offsets on the
        same partition share one identity, so the (pipeline_name, source_unit)
        checkpoint row upserts in place and the committed-offset frontier
        advances within the identity."""
        src = self._make_source({"cluster_incarnation": "inc-1"})
        assert (
            src.source_unit_id(self._meta(offset=5))
            == src.source_unit_id(self._meta(offset=9))
            == "inc-1/events/0"
        )

    def test_identity_stable_across_rebalance_and_session_reset(self):
        """A rebalance (assignment-epoch bump) or a new consumer session within
        the same cluster keeps the identity — frontiers advance in place. The
        per-message epoch fencing that gates acks is orthogonal to the replay
        identity."""
        src = self._make_source()
        src._consumer = self._consumer_with_cluster("cluster-A")
        identity = src.source_unit_id(self._meta())
        assert identity == "cluster-A/events/0"

        # Rebalance: the partition is revoked and another assigned — the
        # assignment epoch bumps, the identity holds.
        src._assigned = {_TopicPartition("events", 0)}
        src._consumer.assignment.return_value = [_TopicPartition("events", 1)]
        src._sync_assignment(src._consumer)
        assert src._assignment_epoch == 1
        assert src.source_unit_id(self._meta()) == identity

        # New consumer session on the same cluster: epoch bumps again, the
        # identity still holds (committed offsets remain meaningful).
        src._reset_session_state()
        assert src.source_unit_id(self._meta()) == identity

    def test_worker_restart_keeps_identity_within_incarnation(self):
        """A fresh source instance (worker restart) re-captures the same
        broker cluster ID → the same identity → checkpoint rows carry over."""
        src_a = self._make_source()
        src_a._consumer = self._consumer_with_cluster("cluster-A")
        id_a = src_a.source_unit_id(self._meta())
        src_b = self._make_source()
        src_b._consumer = self._consumer_with_cluster("cluster-A")
        assert src_b.source_unit_id(self._meta()) == id_a

    def test_new_cluster_new_identity_no_offset_carryover(self):
        """A new cluster (fresh format → new cluster ID) mints a new identity:
        the old incarnation's checkpoint rows never apply to the new one."""
        src_old = self._make_source()
        src_old._consumer = self._consumer_with_cluster("cluster-old")
        old_id = src_old.source_unit_id(self._meta())
        src_new = self._make_source()
        src_new._consumer = self._consumer_with_cluster("cluster-new")
        new_id = src_new.source_unit_id(self._meta())
        assert new_id != old_id
        assert new_id == "cluster-new/events/0"

    def test_operator_declared_incarnation_overrides_broker_cluster_id(self):
        src = self._make_source({"cluster_incarnation": "op-inc-2"})
        assert src.source_unit_id(self._meta()) == "op-inc-2/events/0"
        # The override wins even with an active consumer on another cluster.
        src._consumer = self._consumer_with_cluster("cluster-A")
        assert src.source_unit_id(self._meta()) == "op-inc-2/events/0"

    def test_read_meta_yields_broker_cluster_identity(self):
        """End-to-end: metas yielded by read() resolve the identity from the
        consumer's broker metadata — the offset-continuity metadata."""
        msg = TestKafkaSourceRead._make_msg(offset=42)
        sentinel = TestKafkaSourceRead._make_msg(value=b"SENTINEL", offset=43)
        mock_consumer = MagicMock()
        mock_consumer.assignment.return_value = []
        mock_consumer.end_offsets.return_value = {}
        mock_consumer.poll.side_effect = [
            {_TopicPartition("events", 0): [msg]},
            {_TopicPartition("events", 0): [sentinel]},
        ]
        mock_consumer._client.cluster.cluster_id = "cluster-A"
        mock_kafka = _mock_kafka_module()
        mock_kafka.KafkaConsumer.return_value = mock_consumer

        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src = self._make_source()
            it = src.read()
            _payload, meta = next(it)
            assert src.source_unit_id(meta) == "cluster-A/events/0"
            it.close()

    def test_frontier_scalar_is_the_committed_offset(self):
        """The checkpoint frontier scalar for a Kafka unit is the per-partition
        committed offset — the ``kafka_offset`` meta key of the ``{ns}_offset``
        family (no change, pinned here)."""
        from tram.pipeline.executor import _checkpoint_frontier

        frontier_json, frontier_seq = _checkpoint_frontier(
            {"kafka_topic": "events", "kafka_partition": 0,
             "kafka_offset": 77, "kafka_epoch": 1}
        )
        assert frontier_json == {"offset": 77}
        assert frontier_seq == 77

    def test_strict_pipeline_with_kafka_source_passes_identity_validation(self):
        """A strict pipeline with a Kafka source passes the identity-existence
        validation — the §7 matrix counts Kafka as identity-present."""
        import textwrap

        from tram.models.pipeline import _source_replay_identity_problem
        from tram.pipeline.loader import load_pipeline_from_yaml

        cfg = load_pipeline_from_yaml(
            textwrap.dedent(
                """\
                pipeline:
                  name: strict-kafka-pipe
                  delivery:
                    contract: strict
                  source:
                    type: kafka
                    brokers: [broker:9092]
                    topic: t
                  serializer_in:
                    type: json
                  serializer_out:
                    type: json
                  sink:
                    type: local
                    path: /tmp/out
                """
            )
        )
        assert cfg.delivery.contract == "strict"
        assert cfg.source.type == "kafka"
        assert _source_replay_identity_problem(cfg) is None


class TestKafkaWave1Hardening:
    def test_on_revoke_commits_pending_offsets_synchronously(self):
        mock_consumer = MagicMock()
        src = KafkaSource({
            "brokers": ["localhost:9092"],
            "topic": "events",
            "group_id": "g1",
            "enable_auto_commit": False,
        })
        src._consumer = mock_consumer
        tp0 = _TopicPartition("events", 0)
        tp1 = _TopicPartition("events", 1)
        src._assigned = {tp0, tp1}
        src._pending_commits = {("events", 0): 41, ("events", 1): 99}

        mock_kafka = MagicMock()
        mock_kafka.OffsetAndMetadata = lambda offset, meta, leader: (offset, meta, leader)
        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src.on_revoke([tp0])

        mock_consumer.commit.assert_called_once()
        committed = mock_consumer.commit.call_args.args[0]
        assert tp0 in committed
        assert committed[tp0][0] == 42  # frontier + 1
        assert tp1 not in committed
        assert ("events", 0) not in src._pending_commits
        assert src._pending_commits == {("events", 1): 99}

    def test_on_assign_and_on_revoke_invoke_callbacks(self):
        assigned_calls = []
        revoked_calls = []
        src = KafkaSource({
            "brokers": ["localhost:9092"],
            "topic": "events",
            "on_assign": assigned_calls.append,
            "on_revoke": revoked_calls.append,
        })
        tp = _TopicPartition("events", 0)
        src.on_assign([tp])
        src.on_revoke([tp])
        assert assigned_calls == [[tp]]
        assert revoked_calls == [[tp]]

    def test_session_timeout_and_max_poll_interval_passed_to_consumer(self):
        mock_kafka = MagicMock()
        src = KafkaSource({
            "brokers": ["localhost:9092"],
            "topic": "events",
            "session.timeout.ms": 45000,
            "max.poll.interval.ms": 600000,
        })
        with patch.dict(sys.modules, {"kafka": mock_kafka}):
            src._build_consumer()

        kwargs = mock_kafka.KafkaConsumer.call_args.kwargs
        assert kwargs["session_timeout_ms"] == 45000
        assert kwargs["max_poll_interval_ms"] == 600000

    def test_kafka_source_model_has_max_poll_interval_ms(self):
        from tram.models.pipeline import KafkaSourceConfig

        cfg = KafkaSourceConfig(
            type="kafka",
            brokers=["localhost:9092"],
            topic="events",
            session_timeout_ms=45000,
            max_poll_interval_ms=600000,
        )
        assert cfg.session_timeout_ms == 45000
        assert cfg.max_poll_interval_ms == 600000

    def test_classify_producer_error_retriable_vs_fatal(self):
        from tram.connectors.kafka.sink import classify_producer_error
        from tram.core.exceptions import SerializerError

        class KafkaTimeoutError(Exception):
            pass

        class MessageSizeTooLargeError(Exception):
            pass

        assert classify_producer_error(KafkaTimeoutError("timed out")) == "retriable"
        assert classify_producer_error(TimeoutError("t")) == "retriable"
        assert classify_producer_error(MessageSizeTooLargeError("too big")) == "fatal"
        assert classify_producer_error(SerializerError("bad json")) == "fatal"

    def test_kafka_sink_retries_retriable_error_and_succeeds(self):
        from tram.connectors.kafka.sink import KafkaSink

        class KafkaTimeoutError(Exception):
            pass

        ok_future = MagicMock()
        ok_future.get.return_value = None
        fail_future = MagicMock()
        fail_future.get.side_effect = KafkaTimeoutError("transient")

        mock_producer = MagicMock()
        mock_producer.send.side_effect = [fail_future, ok_future]

        sink = KafkaSink({
            "brokers": ["localhost:9092"],
            "topic": "out",
            "producer_max_retries": 2,
            "producer_retry_backoff_seconds": 0.0,
        })
        sink._producer = mock_producer
        sink.write(b'[{"a": 1}]', {"output_record_count": 1})
        assert mock_producer.send.call_count == 2

    def test_kafka_sink_fatal_error_not_retried_and_triggers_callback(self):
        from tram.connectors.kafka.sink import KafkaSink

        class MessageSizeTooLargeError(Exception):
            pass

        fail_future = MagicMock()
        fail_future.get.side_effect = MessageSizeTooLargeError("too big")
        mock_producer = MagicMock()
        mock_producer.send.return_value = fail_future

        cb_calls = []
        sink = KafkaSink({
            "brokers": ["localhost:9092"],
            "topic": "out",
            "producer_max_retries": 3,
            "error_callback": lambda exc, cls, payload: cb_calls.append((type(exc).__name__, cls, payload)),
        })
        sink._producer = mock_producer
        with pytest.raises(SinkError, match=r"\[fatal\]"):
            sink.write(b'[{"a": 1}]', {"output_record_count": 1})

        assert mock_producer.send.call_count == 1
        assert sink.last_error_classification == "fatal"
        assert cb_calls == [("MessageSizeTooLargeError", "fatal", b'[{"a": 1}]')]

    def test_kafka_sink_serializer_out_parity(self):
        from tram.models.pipeline import KafkaSinkConfig

        cfg = KafkaSinkConfig(
            type="kafka",
            brokers=["localhost:9092"],
            topic="out",
            serializer_out={"type": "ndjson"},
        )
        assert cfg.serializer_out.type == "ndjson"
