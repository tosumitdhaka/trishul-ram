"""Tests for AMQP source and sink connectors."""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.amqp.sink import AmqpSink
from tram.connectors.amqp.source import AmqpSource
from tram.connectors.bridge import BoundedBridgeQueue
from tram.core.exceptions import SinkError, SourceError
from tram.interfaces.base_sink import DeliveryTier
from tram.interfaces.base_source import AckDisposition


class TestAmqpSource:
    def test_bridge_last_delivery_marks_flush_boundary(self):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        source = AmqpSource({"queue": "q", "prefetch_count": 1})
        source._msg_queue.put_nowait((b"first", {"amqp_delivery_tag": 1}))
        source._msg_queue.put_nowait((b"last", {"amqp_delivery_tag": 2}))
        source.stop()
        with patch.dict(sys.modules, {"pika": mock_pika}):
            records = list(source.read())

        assert [meta["source_batch_end"] for _, meta in records] == [False, True]
        assert [body for body, _ in records] == [b"first", b"last"]
        channel.basic_ack.assert_not_called()

    @pytest.mark.parametrize("prefetch", [0, -1])
    def test_unbounded_prefetch_is_rejected(self, prefetch):
        from pydantic import ValidationError

        from tram.models.pipeline import AmqpSourceConfig

        with pytest.raises(SourceError, match="prefetch_count must be >= 1"):
            AmqpSource({"queue": "q", "prefetch_count": prefetch})
        with pytest.raises(ValidationError):
            AmqpSourceConfig(type="amqp", queue="q", prefetch_count=prefetch)

    @pytest.mark.parametrize("auto_ack", [False, True])
    @pytest.mark.parametrize("payloads", [[b"1234", b"x"], [b"12345"]])
    def test_admission_overflow_is_bounded_and_does_not_block_shutdown(self, auto_ack, payloads):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        with patch.dict(os.environ, {
            "TRAM_SOURCE_BRIDGE_MAX_COUNT": "1", "TRAM_SOURCE_BRIDGE_MAX_BYTES": "4",
        }):
            source = AmqpSource({"queue": "q", "auto_ack": auto_ack})

        consumed = threading.Event()

        def consume():
            callback = channel.basic_consume.call_args.kwargs["on_message_callback"]
            try:
                for tag, body in enumerate(payloads, 1):
                    callback(channel, MagicMock(delivery_tag=tag, routing_key="q"),
                             MagicMock(message_id=str(tag)), body)
            finally:
                consumed.set()

        original_get = source._msg_queue.get

        def get_after_intake(*args, **kwargs):
            assert consumed.wait(timeout=2)
            return original_get(*args, **kwargs)

        channel.start_consuming.side_effect = consume
        with (
            patch.dict(sys.modules, {"pika": mock_pika}),
            patch.object(source._msg_queue, "get", side_effect=get_after_intake),
        ):
            reader = source.read()
            if len(payloads) > 1:
                assert next(reader)[0] == payloads[0]
            message = "cannot be replayed" if auto_ack else "will be requeued"
            with pytest.raises(SourceError, match=message):
                next(reader)

        source.stop()
        connection.close.assert_called_once()
        channel.basic_ack.assert_not_called()
        assert source._msg_queue.qsize() == 0
        assert source._msg_queue._bytes == 0

    def test_queued_delivery_drains_before_consumer_failure(self):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        source = AmqpSource({"queue": "q"})

        def consume_then_fail():
            callback = channel.basic_consume.call_args.kwargs["on_message_callback"]
            method = MagicMock(delivery_tag=1, routing_key="q", redelivered=False)
            callback(channel, method, MagicMock(message_id="input-1"), b"payload")
            raise RuntimeError("broker lost")

        channel.start_consuming.side_effect = consume_then_fail
        with patch.dict(sys.modules, {"pika": mock_pika}):
            reader = source.read()
            body, meta = next(reader)
            assert body == b"payload"
            assert meta["amqp_message_id"] == "input-1"
            with pytest.raises(SourceError, match="broker lost"):
                next(reader)

        channel.basic_ack.assert_not_called()
        channel.basic_nack.assert_not_called()
        connection.close.assert_called_once()

    @pytest.mark.parametrize("failure", [RuntimeError("broker lost"), None])
    def test_consumer_loss_raises_in_reader(self, failure):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        channel.start_consuming.side_effect = failure
        source = AmqpSource({"queue": "q"})

        with patch.dict(sys.modules, {"pika": mock_pika}):
            with pytest.raises(SourceError, match="consumer stopped unexpectedly"):
                next(source.read())

        connection.close.assert_called_once()
        assert source._connection is None
        assert source._channel is None

    def test_import_error_raises_source_error(self):
        with patch.dict(sys.modules, {"pika": None}):
            source = AmqpSource({"queue": "myqueue"})
            with pytest.raises(SourceError, match="pika"):
                list(source.read())

    def test_read_yields_messages(self):
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())

        source = AmqpSource({"queue": "myqueue"})

        def fake_basic_consume(queue, on_message_callback, auto_ack):
            # Simulate a message being delivered
            method = MagicMock()
            method.delivery_tag = 1
            method.routing_key = "myqueue"
            on_message_callback(mock_channel, method, MagicMock(), b'{"x":1}')
            # Then stop consuming
            source._stop_event.set()

        mock_channel.basic_consume.side_effect = fake_basic_consume
        mock_channel.start_consuming.return_value = None

        with patch.dict(sys.modules, {"pika": mock_pika}):
            results = list(source.read())

        assert len(results) >= 1
        assert results[0][0] == b'{"x":1}'

    def test_connection_failure_raises_source_error(self):
        mock_pika = MagicMock()
        mock_pika.BlockingConnection.side_effect = Exception("connection refused")
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())

        with patch.dict(sys.modules, {"pika": mock_pika}):
            source = AmqpSource({"queue": "q"})
            with pytest.raises(SourceError, match="connection refused"):
                list(source.read())

    def test_prefetch_count_set(self):
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())

        source = AmqpSource({"queue": "q", "prefetch_count": 5})
        source._stop_event.set()  # stop immediately

        def fake_basic_consume(queue, on_message_callback, auto_ack):
            pass  # don't call callback, stop_event already set

        mock_channel.basic_consume.side_effect = fake_basic_consume

        with patch.dict(sys.modules, {"pika": mock_pika}):
            list(source.read())

        mock_channel.basic_qos.assert_called_once_with(prefetch_count=5)


class TestAmqpSourceTagRetention:
    """V18-01 R2: no early ack — the delivery tag is retained until ack()."""

    def _source_with_mock_channel(self):
        source = AmqpSource({"queue": "myqueue"})
        source._connection = MagicMock()
        source._channel = MagicMock()
        return source

    def test_no_ack_at_intake(self):
        """read() delivers messages but never acks/nacks them (tag retained)."""
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())

        source = AmqpSource({"queue": "myqueue"})

        def fake_basic_consume(queue, on_message_callback, auto_ack):
            method = MagicMock()
            method.delivery_tag = 7
            method.routing_key = "myqueue"
            properties = MagicMock()
            properties.message_id = "mid-1"
            on_message_callback(mock_channel, method, properties, b'{"x":1}')
            source._stop_event.set()

        mock_channel.basic_consume.side_effect = fake_basic_consume

        with patch.dict(sys.modules, {"pika": mock_pika}):
            results = list(source.read())

        mock_channel.basic_ack.assert_not_called()
        mock_channel.basic_nack.assert_not_called()
        assert results[0][1]["amqp_delivery_tag"] == 7
        assert results[0][1]["amqp_message_id"] == "mid-1"

    def test_ack_marshalled_onto_connection_thread(self):
        """ack() schedules basic_ack via add_callback_threadsafe — the channel
        is only touched when the scheduled callback runs on the connection
        thread."""
        source = self._source_with_mock_channel()

        source.ack({"amqp_delivery_tag": 7}, AckDisposition.DELIVERED)

        source._connection.add_callback_threadsafe.assert_called_once()
        # Nothing touches the channel from the executor thread directly.
        source._channel.basic_ack.assert_not_called()
        # Run the callback as the pika connection thread would.
        callback = source._connection.add_callback_threadsafe.call_args[0][0]
        callback()
        source._channel.basic_ack.assert_called_once_with(delivery_tag=7)
        source._channel.basic_nack.assert_not_called()

    def test_ack_disposition_mapping(self):
        """delivered/filtered/dlq → basic_ack; dropped → basic_nack(requeue=False)."""
        for disposition, expected in [
            (AckDisposition.DELIVERED, "ack"),
            (AckDisposition.FILTERED, "ack"),
            (AckDisposition.DLQ, "ack"),
            (AckDisposition.DROPPED, "nack"),
        ]:
            source = self._source_with_mock_channel()
            source.ack({"amqp_delivery_tag": 3}, disposition)
            callback = source._connection.add_callback_threadsafe.call_args[0][0]
            callback()
            if expected == "ack":
                source._channel.basic_ack.assert_called_once_with(delivery_tag=3)
                source._channel.basic_nack.assert_not_called()
            else:
                source._channel.basic_nack.assert_called_once_with(
                    delivery_tag=3, requeue=False
                )
                source._channel.basic_ack.assert_not_called()

    def test_ack_noop_without_tag_or_with_auto_ack(self):
        source = self._source_with_mock_channel()
        source.ack({}, AckDisposition.DELIVERED)
        source._connection.add_callback_threadsafe.assert_not_called()

        source2 = self._source_with_mock_channel()
        source2.auto_ack = True
        source2.ack({"amqp_delivery_tag": 1}, AckDisposition.DELIVERED)
        source2._connection.add_callback_threadsafe.assert_not_called()

    def test_source_unit_id(self):
        """{namespace}/{producer message ID} when present; None otherwise."""
        source = AmqpSource({"queue": "q"})
        assert source.source_unit_id({"amqp_message_id": "abc"}) == "q/abc"
        assert source.source_unit_id({}) is None
        assert source.source_unit_id({"amqp_message_id": ""}) is None
        # The delivery tag is only an ack handle — never part of the identity.
        assert source.source_unit_id({"amqp_delivery_tag": 1}) is None


class TestAmqpSourceRequireMessageId:
    """V18-01 §7 runtime consumption of ``require_message_id``.

    When the config sets it true, a delivery without a usable message_id is
    refused at intake: never enqueued, error-logged, and nacked with requeue
    via the thread-marshalled path (at-least-once). Default false = exactly
    today's behavior.
    """

    def test_require_message_id_read_from_config(self):
        assert AmqpSource({"queue": "q"}).require_message_id is False
        assert AmqpSource({"queue": "q", "require_message_id": True}).require_message_id is True

    def _read_with(self, source, message_id, content=b'{"x":1}'):
        """Run source.read() with one delivered message; return (results, mock_connection)."""
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())

        def fake_basic_consume(queue, on_message_callback, auto_ack):
            method = MagicMock()
            method.delivery_tag = 42
            method.routing_key = "myqueue"
            properties = MagicMock()
            properties.message_id = message_id
            on_message_callback(mock_channel, method, properties, content)
            source._stop_event.set()

        mock_channel.basic_consume.side_effect = fake_basic_consume

        with patch.dict(sys.modules, {"pika": mock_pika}):
            results = list(source.read())
        return results, mock_connection, mock_channel

    def test_refuses_delivery_without_message_id(self, caplog):
        """No message_id under require_message_id: not enqueued, error logged,
        nacked with requeue=True on the connection thread."""
        source = AmqpSource({"queue": "myqueue", "require_message_id": True})

        with caplog.at_level(logging.ERROR, logger="tram.connectors.amqp.source"):
            results, mock_connection, mock_channel = self._read_with(source, message_id=None)

        assert results == []  # refused — never enqueued
        assert "refused" in caplog.text
        assert "require_message_id" in caplog.text
        # Nothing touches the channel from the intake thread.
        mock_channel.basic_ack.assert_not_called()
        mock_channel.basic_nack.assert_not_called()
        # Two callbacks are marshalled onto the connection thread: the refusal
        # nack (requeue) and the shutdown cancel. Both run on the connection
        # thread in production; run them here as that thread would.
        assert mock_connection.add_callback_threadsafe.call_count == 2
        for callback in [
            c[0][0] for c in mock_connection.add_callback_threadsafe.call_args_list
        ]:
            callback()
        mock_channel.basic_nack.assert_called_once_with(delivery_tag=42, requeue=True)
        mock_channel.basic_ack.assert_not_called()

    def test_accepts_delivery_with_message_id(self):
        source = AmqpSource({"queue": "myqueue", "require_message_id": True})
        results, mock_connection, mock_channel = self._read_with(source, message_id="mid-9")
        assert len(results) == 1
        assert results[0][1]["amqp_message_id"] == "mid-9"
        # Only the shutdown cancel is marshalled — no refusal, no ack/nack.
        assert mock_connection.add_callback_threadsafe.call_count == 1
        mock_connection.add_callback_threadsafe.call_args[0][0]()
        mock_channel.basic_ack.assert_not_called()
        mock_channel.basic_nack.assert_not_called()

    def test_default_behavior_unchanged_without_message_id(self):
        """require_message_id absent (default false): a delivery without a
        message_id is processed exactly as today — no refusal, no nack."""
        source = AmqpSource({"queue": "myqueue"})
        results, mock_connection, mock_channel = self._read_with(source, message_id=None)
        assert len(results) == 1
        assert "amqp_message_id" not in results[0][1]
        # Only the shutdown cancel is marshalled — the delivery is untouched.
        assert mock_connection.add_callback_threadsafe.call_count == 1
        mock_connection.add_callback_threadsafe.call_args[0][0]()
        mock_channel.basic_ack.assert_not_called()
        mock_channel.basic_nack.assert_not_called()

    def test_refusal_skips_nack_when_auto_ack(self):
        """auto_ack has already settled the tag broker-side — the delivery is
        still refused (not processed) but nothing is nacked (a nack would be a
        protocol error on a settled tag)."""
        source = AmqpSource({"queue": "myqueue", "require_message_id": True, "auto_ack": True})
        results, mock_connection, _ = self._read_with(source, message_id=None)
        assert results == []
        # Only the shutdown cancel is marshalled — no refusal nack.
        assert mock_connection.add_callback_threadsafe.call_count == 1


class TestSourceBridgeBounds:
    """V18-01 §9: internal source bridge queues bounded by count and bytes."""

    def test_bridge_count_bound_put_nowait_raises_full(self):
        q = BoundedBridgeQueue(max_count=2, max_bytes=0)
        q.put_nowait((b"a", {}))
        q.put_nowait((b"b", {}))
        with pytest.raises(queue.Full):
            q.put_nowait((b"c", {}))
        q.get_nowait()
        q.put_nowait((b"c", {}))  # room freed by the consumer

    def test_bridge_byte_bound(self):
        q = BoundedBridgeQueue(max_count=0, max_bytes=10)
        q.put_nowait((b"12345", {}))  # 5 bytes
        q.put_nowait((b"67890", {}))  # 10 bytes total
        with pytest.raises(queue.Full):
            q.put_nowait((b"x", {}))  # would exceed the byte budget
        q.get_nowait()  # 5 bytes released
        q.put_nowait((b"x", {}))  # 6 bytes — fits again

    def test_bridge_blocking_put_backpressures_until_room(self):
        q = BoundedBridgeQueue(max_count=1, max_bytes=4)
        q.put((b"aaaa", {}))
        put_result = []
        thread = threading.Thread(target=lambda: put_result.append(q.put((b"bb", {}))))
        thread.start()
        time.sleep(0.1)
        assert thread.is_alive()  # still blocked (queue full)
        q.get_nowait()  # consumer drains → producer unblocks
        thread.join(timeout=1.0)
        assert put_result == [None]  # blocking put completed without dropping

    def test_mqtt_queue_bounded_by_env(self):
        from tram.connectors.mqtt.source import MqttSource

        with patch.dict(
            os.environ,
            {"TRAM_SOURCE_BRIDGE_MAX_COUNT": "3", "TRAM_SOURCE_BRIDGE_MAX_BYTES": "12"},
        ):
            source = MqttSource({"host": "h", "topic": "t"})
        assert source._queue.maxsize == 3
        assert source._queue.max_bytes == 12
        source._queue.put_nowait((b"aaaa", {}))
        source._queue.put_nowait((b"bbbb", {}))
        source._queue.put_nowait((b"cccc", {}))
        with pytest.raises(queue.Full):
            source._queue.put_nowait((b"dddd", {}))

    def test_nats_queue_bounded_by_env(self):
        from tram.connectors.nats.source import NatsSource

        with patch.dict(
            os.environ,
            {"TRAM_SOURCE_BRIDGE_MAX_COUNT": "2", "TRAM_SOURCE_BRIDGE_MAX_BYTES": "6"},
        ):
            source = NatsSource({"subject": "events"})
        assert source._msg_queue.maxsize == 2
        assert source._msg_queue.max_bytes == 6
        source._msg_queue.put_nowait((b"aa", {}))
        source._msg_queue.put_nowait((b"bb", {}))
        with pytest.raises(queue.Full):
            source._msg_queue.put_nowait((b"cc", {}))

    def test_defaults_are_10000_and_16_mib(self):
        from tram.core.config import (
            _SOURCE_BRIDGE_MAX_BYTES_DEFAULT,
            _SOURCE_BRIDGE_MAX_COUNT_DEFAULT,
        )

        assert _SOURCE_BRIDGE_MAX_COUNT_DEFAULT == 10000
        assert _SOURCE_BRIDGE_MAX_BYTES_DEFAULT == 16 * 1024 * 1024


class TestAmqpSink:
    def test_import_error_raises_sink_error(self):
        with patch.dict(sys.modules, {"pika": None}):
            sink = AmqpSink({"routing_key": "test"})
            with pytest.raises(SinkError, match="pika"):
                sink.write(b"data", {})

    def test_publish_called(self):
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())
        mock_pika.BasicProperties = MagicMock(return_value=MagicMock())

        with patch.dict(sys.modules, {"pika": mock_pika}):
            sink = AmqpSink({"routing_key": "mykey"})
            sink.write(b'{"x":1}', {})

        mock_channel.basic_publish.assert_called_once()
        call_kwargs = mock_channel.basic_publish.call_args[1]
        assert call_kwargs["routing_key"] == "mykey"
        assert call_kwargs["body"] == b'{"x":1}'

    def test_connection_closed_after_publish(self):
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())
        mock_pika.BasicProperties = MagicMock(return_value=MagicMock())

        with patch.dict(sys.modules, {"pika": mock_pika}):
            sink = AmqpSink({"routing_key": "k"})
            sink.write(b"data", {})
            mock_connection.close.assert_not_called()
            sink.close()

        mock_connection.close.assert_called_once()

    # ── Delivery tier / publisher confirms (V18-01 sections 6 and 12.1) ────

    @staticmethod
    def _make_pika_mock():
        mock_pika = MagicMock()
        mock_channel = MagicMock()
        mock_connection = MagicMock()
        mock_connection.channel.return_value = mock_channel
        mock_pika.BlockingConnection.return_value = mock_connection
        mock_pika.URLParameters = MagicMock(return_value=MagicMock())
        mock_pika.BasicProperties = MagicMock(return_value=MagicMock())
        return mock_pika, mock_channel, mock_connection

    def test_delivery_capability_declared_remote_durable(self):
        cap = AmqpSink.delivery_capability
        assert cap is not None
        assert cap.tier == DeliveryTier.REMOTE_DURABLE
        assert cap.replay_safe is False

    def test_publish_uses_publisher_confirms(self):
        """Audit finding (pending decision 1): pika supports publisher confirms
        via channel.confirm_delivery(); every publish enables them before
        basic_publish, so the synchronous return is broker-confirmed."""
        mock_pika, mock_channel, _ = self._make_pika_mock()

        with patch.dict(sys.modules, {"pika": mock_pika}):
            sink = AmqpSink({"routing_key": "mykey"})
            sink.write(b'{"x":1}', {})

        mock_channel.confirm_delivery.assert_called_once()
        mock_channel.basic_publish.assert_called_once()

    def test_nack_failure_raises_sink_error(self):
        """A broker basic.nack (or unroutable/connection failure) raises — no
        false clean success."""
        mock_pika, mock_channel, connection = self._make_pika_mock()
        mock_channel.basic_publish.side_effect = Exception("NackError: message nacked")

        with patch.dict(sys.modules, {"pika": mock_pika}):
            sink = AmqpSink({"routing_key": "mykey"})
            with pytest.raises(SinkError, match="AMQP publish failed"):
                sink.write(b"data", {})
            sink.close()
        connection.close.assert_called_once()

    def test_publish_requires_routing_and_persistence(self):
        mock_pika, channel, connection = self._make_pika_mock()
        with patch.dict(sys.modules, {"pika": mock_pika}):
            sink = AmqpSink({"routing_key": "key"})
            sink.write(b"data", {})
            sink.close()

        assert channel.basic_publish.call_args.kwargs["mandatory"] is True
        assert mock_pika.BasicProperties.call_args.kwargs["delivery_mode"] == 2
        connection.close.assert_called_once()

    def test_commit_confirms_remote_durable(self):
        sink = AmqpSink({"routing_key": "mykey"})
        receipt = sink.commit()
        assert receipt.tier == DeliveryTier.REMOTE_DURABLE
        assert receipt.confirmed is True
        assert "confirm" in receipt.notes

    def test_latched_error_defaults_to_none(self):
        # pika blocking mode surfaces publish failures synchronously as
        # SinkError; this per-publish connection model buffers no delivery
        # errors. Live-broker confirm behavior is the V18-02 broker-test gate.
        assert AmqpSink({"routing_key": "mykey"}).latched_error() is None


class TestAmqpTopologyDeclarations:
    def test_source_defaults_do_not_declare_or_bind(self):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        source = AmqpSource({"queue": "events"})
        source.stop()

        with patch.dict(sys.modules, {"pika": mock_pika}):
            list(source.read())

        channel.queue_declare.assert_not_called()
        channel.exchange_declare.assert_not_called()
        channel.queue_bind.assert_not_called()

    def test_source_explicit_declare_and_bind(self):
        mock_pika = MagicMock()
        connection = mock_pika.BlockingConnection.return_value
        channel = connection.channel.return_value
        source = AmqpSource({
            "queue": "pm.queue",
            "declare_queue": True,
            "durable": True,
            "exchange": "pm.events",
            "exchange_type": "topic",
            "routing_key": "pm.#",
        })
        source.stop()

        with patch.dict(sys.modules, {"pika": mock_pika}):
            list(source.read())

        channel.queue_declare.assert_called_once_with(queue="pm.queue", durable=True)
        channel.exchange_declare.assert_called_once_with(
            exchange="pm.events", exchange_type="topic", durable=True
        )
        channel.queue_bind.assert_called_once_with(
            queue="pm.queue", exchange="pm.events", routing_key="pm.#"
        )

    def test_sink_default_does_not_declare_exchange(self):
        mock_pika, channel, _ = TestAmqpSink._make_pika_mock()
        with patch.dict(sys.modules, {"pika": mock_pika}):
            AmqpSink({"exchange": "pm.events", "routing_key": "pm.1"}).write(b"data", {})

        channel.exchange_declare.assert_not_called()

    def test_sink_explicit_declare_exchange(self):
        mock_pika, channel, _ = TestAmqpSink._make_pika_mock()
        with patch.dict(sys.modules, {"pika": mock_pika}):
            AmqpSink({
                "exchange": "pm.events",
                "routing_key": "pm.1",
                "declare_exchange": True,
                "exchange_type": "direct",
                "durable": False,
            }).write(b"data", {})

        channel.exchange_declare.assert_called_once_with(
            exchange="pm.events", exchange_type="direct", durable=False
        )
