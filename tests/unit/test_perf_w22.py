"""Wave 2 PR 2.2 — Core, Serializer, RPC & Connector Hot-Path Optimization tests."""

from __future__ import annotations

import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tram.core.exceptions import SinkError

# ── 1. orjson / stdlib JSON & NDJSON parity ───────────────────────────────────


class TestOrjsonSerializers:
    def test_json_orjson_and_stdlib_parity(self, monkeypatch):
        from tram.serializers import json_serializer

        records = [{"a": 1, "b": "hello"}, {"a": 2, "c": [True, None, 3.5]}]
        s_fast = json_serializer.JsonSerializer({})
        fast_bytes = s_fast.serialize(records)
        assert s_fast.parse(fast_bytes) == records

        monkeypatch.setattr(json_serializer, "_orjson", None)
        s_std = json_serializer.JsonSerializer({})
        std_bytes = s_std.serialize(records)
        assert s_std.parse(fast_bytes) == records
        assert s_fast.parse(std_bytes) == records

    def test_json_ensure_ascii_non_ascii_parity(self):
        from tram.serializers.json_serializer import JsonSerializer

        records = [{"city": "München", "emoji": "🚀"}]
        out_ascii = JsonSerializer({"ensure_ascii": True}).serialize(records)
        assert out_ascii.isascii()
        assert JsonSerializer({}).parse(out_ascii) == records

        out_utf8 = JsonSerializer({"ensure_ascii": False}).serialize(records)
        assert b"M\xc3\xbcnchen" in out_utf8
        assert JsonSerializer({}).parse(out_utf8) == records

    def test_ndjson_orjson_and_stdlib_parity(self, monkeypatch):
        from tram.serializers import ndjson_serializer

        records = [{"id": 1, "msg": "ok"}, {"id": 2, "msg": "café"}]
        s_fast = ndjson_serializer.NdjsonSerializer({"ensure_ascii": True})
        fast_bytes = s_fast.serialize(records)
        assert fast_bytes.isascii()
        assert s_fast.parse(fast_bytes) == records

        monkeypatch.setattr(ndjson_serializer, "_orjson", None)
        s_std = ndjson_serializer.NdjsonSerializer({"ensure_ascii": True})
        std_bytes = s_std.serialize(records)
        assert s_std.parse(fast_bytes) == records
        assert s_fast.parse(std_bytes) == records


# ── 2. COW counter_delta & pre-bound metrics ──────────────────────────────────


class TestCounterDeltaCOW:
    def test_cow_clones_only_target_ancestors_and_isolates_input(self):
        from tram.transforms.counter_delta import CounterDeltaTransform

        tx = CounterDeltaTransform({
            "fields": ["metrics.ifInOctets"],
            "key_fields": ["ifIndex"],
            "timestamp_field": ["ts"],
            "_pipeline": {"name": "w22-cow"},
        })
        unrelated_nested = {"tags": ["a", "b"]}
        rec1 = {
            "ifIndex": 1,
            "ts": "2026-12-07T00:00:00+00:00",
            "metrics": {"ifInOctets": 100},
            "meta": unrelated_nested,
        }
        rec2 = {
            "ifIndex": 1,
            "ts": "2026-12-07T00:00:10+00:00",
            "metrics": {"ifInOctets": 250},
            "meta": unrelated_nested,
        }

        out = tx.apply([rec1, rec2])
        assert "ifInOctets_delta" not in rec1["metrics"]
        assert "ifInOctets_delta" not in rec2["metrics"]
        assert out[1]["metrics"]["ifInOctets_delta"] == 150
        assert out[1]["metrics"]["ifInOctets_rate"] == 15.0
        assert out[0]["meta"] is unrelated_nested
        assert out[1]["meta"] is unrelated_nested

    def test_prebound_wrap_and_reset_counters(self):
        import tram.metrics.registry as metrics_reg
        from tram.transforms.counter_delta import CounterDeltaTransform

        wrap_metric = MagicMock()
        reset_metric = MagicMock()

        with (
            patch.object(metrics_reg, "TRANSFORM_COUNTER_WRAPS_TOTAL", wrap_metric),
            patch.object(metrics_reg, "TRANSFORM_COUNTER_RESETS_TOTAL", reset_metric),
        ):
            tx = CounterDeltaTransform({
                "fields": ["octets"],
                "key_fields": ["k"],
                "timestamp_field": ["ts"],
                "width": 32,
                "_pipeline": {"name": "w22-metrics"},
            })
            wrap_metric.labels.assert_called_once_with(pipeline="w22-metrics", field="octets")
            reset_metric.labels.assert_called_once_with(pipeline="w22-metrics", field="octets")

            tx.apply([
                {"k": "a", "ts": 1000, "octets": (1 << 32) - 10},
                {"k": "a", "ts": 1010, "octets": 20},
                {"k": "a", "ts": 1020, "octets": (1 << 32) - 5},
                {"k": "a", "ts": 1030, "octets": 10},
                {"k": "a", "ts": 1040, "octets": 1 << 31},
                {"k": "a", "ts": 1050, "octets": 1},
            ])

            wrap_metric.labels.assert_called_once_with(pipeline="w22-metrics", field="octets")
            reset_metric.labels.assert_called_once_with(pipeline="w22-metrics", field="octets")
            assert wrap_metric.labels.return_value.inc.call_count == 2
            assert reset_metric.labels.return_value.inc.call_count == 1


# ── 3. HttpTransformStateStore & WorkerPool pooling ───────────────────────────


class TestPooling:
    def test_http_state_store_reuses_client_and_closes(self):
        from tram.pipeline.state_store import HttpTransformStateStore

        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            if request.method == "GET":
                return httpx.Response(200, json={"state": {"k": 1}, "config_sha256": "s"})
            return httpx.Response(200, json={"ok": True})

        store = HttpTransformStateStore(
            "http://mgr:8765", "k", transport=httpx.MockTransport(handler)
        )
        c1 = store._client()
        store.get("pipe")
        store.put("pipe", {"k": 2})
        c2 = store._client()
        assert c1 is c2
        assert not c1.is_closed
        assert calls == ["GET", "PUT"]

        store.close()
        assert c1.is_closed
        store.close()

    def test_worker_pool_reuses_client_and_executor_and_stops(self):
        from tram.agent.worker_pool import WorkerPool

        pool = WorkerPool(workers=["http://w0:8766", "http://w1:8766"])
        exec1 = pool._get_rpc_executor()
        exec2 = pool._get_rpc_executor()
        assert exec1 is exec2

        with pool._agent_client(5) as lease1:
            client1 = lease1._client
        with pool._agent_client(10) as lease2:
            client2 = lease2._client
        assert client1 is client2
        assert not client1.is_closed

        pool.stop()
        assert client1.is_closed
        assert pool._http_client is None
        assert pool._rpc_executor is None


# ── 4. PrometheusRWSource static descriptor (no protoc) ───────────────────────


class TestPrometheusRWStaticDescriptor:
    def test_decode_without_protoc_subprocess(self):
        pytest.importorskip("google.protobuf")
        from tram.connectors.prometheus_rw.source import (
            PrometheusRWSource,
            _get_write_request_cls,
        )

        WriteRequest = _get_write_request_cls()
        msg = WriteRequest()
        ts = msg.timeseries.add()
        lbl = ts.labels.add()
        lbl.name = "__name__"
        lbl.value = "if_octets"
        smp = ts.samples.add()
        smp.value = 1234.5
        smp.timestamp = 1700000000123
        payload = msg.SerializeToString()

        src = PrometheusRWSource({"path": "prom-w22"})
        with patch("subprocess.run", side_effect=AssertionError("protoc must not run")):
            records = src._decode_write_request(payload)

        assert records == [
            {
                "__name__": "if_octets",
                "__value__": 1234.5,
                "__timestamp_ms__": 1700000000123,
            }
        ]


# ── 5. Pipelined KafkaSink & RedisSink ────────────────────────────────────────


class TestPipelinedKafkaAndRedis:
    def test_kafka_pipelines_sends_before_awaiting_futures(self):
        from tram.connectors.kafka.sink import KafkaSink
        from tram.serializers.json_serializer import JsonSerializer

        order: list[str] = []
        producer = MagicMock()
        producer.partitions_for.return_value = {0}

        def _send(topic, value=None, key=None, partition=None):
            idx = len([x for x in order if x.startswith("send")]) + 1
            order.append(f"send:{idx}")
            fut = MagicMock()
            fut.get.side_effect = lambda timeout=None, i=idx: order.append(f"get:{i}")
            return fut

        producer.send.side_effect = _send
        sink = KafkaSink({"brokers": ["k:9092"], "topic": "t", "chunk_records": 2})
        sink._producer = producer

        data = JsonSerializer({}).serialize([{"seq": i} for i in range(5)])
        sink.write(data, {"serializer_type": "json", "serializer_config": {}})

        assert order == ["send:1", "send:2", "send:3", "get:1", "get:2", "get:3"]
        sink.close()
        producer.close.assert_called_once()

    def test_kafka_avoids_double_serialization_on_json_chunks(self):
        from tram.connectors.kafka.sink import KafkaSink
        from tram.serializers.json_serializer import JsonSerializer

        ser = JsonSerializer({})
        calls = {"n": 0}
        orig_serialize = ser.serialize

        def counting_serialize(recs):
            calls["n"] += 1
            return orig_serialize(recs)

        data = orig_serialize([{"seq": i} for i in range(4)])
        sink = KafkaSink({"brokers": ["k:9092"], "topic": "t", "chunk_records": 2})
        producer = MagicMock()
        producer.partitions_for.return_value = {0}
        sink._producer = producer

        with patch.object(JsonSerializer, "serialize", side_effect=counting_serialize):
            sink.write(data, {"serializer_type": "json", "serializer_config": {}})

        assert calls["n"] == 4

    def test_redis_pipelines_multi_record_batch_and_closes(self):
        from tram.connectors.redis.sink import RedisSink

        mock_redis = MagicMock()
        mock_client = MagicMock()
        mock_pipe = MagicMock()
        mock_client.pipeline.return_value = mock_pipe
        mock_redis.Redis.return_value = mock_client

        with patch.dict(sys.modules, {"redis": mock_redis}):
            sink = RedisSink({"key": "events", "mode": "stream", "max_len": 500})
            payload = json.dumps([{"a": 1}, {"a": 2}, {"a": 3}]).encode()
            sink.write(payload, {})
            sink.write(payload, {})
            sink.close()

        mock_redis.Redis.assert_called_once()
        mock_client.close.assert_called_once()
        assert mock_client.pipeline.call_count == 2
        assert mock_pipe.xadd.call_count == 6
        assert mock_pipe.execute.call_count == 2


# ── 6. ClickHouseSink max_buffer_rows & client pooling ────────────────────────


class TestClickHouseBackpressureAndPooling:
    def test_max_buffer_rows_enforced(self):
        from tram.connectors.clickhouse.sink import ClickHouseSink

        sink = ClickHouseSink({
            "table": "events",
            "batch_size": 100,
            "batch_timeout_seconds": 0,
            "max_buffer_rows": 3,
        })
        sink.write(json.dumps([{"x": 1}, {"x": 2}]).encode(), {})
        with pytest.raises(SinkError, match="max_buffer_rows"):
            sink.write(json.dumps([{"x": 3}, {"x": 4}]).encode(), {})
        assert len(sink._buffer) == 2
        sink.close()

    def test_clickhouse_reuses_client_and_closes(self):
        from tram.connectors.clickhouse.sink import ClickHouseSink

        mock_module = MagicMock()
        mock_client = MagicMock()
        mock_module.Client.return_value = mock_client

        with patch.dict(sys.modules, {"clickhouse_driver": mock_module}):
            sink = ClickHouseSink({
                "table": "events",
                "batch_size": 1,
                "batch_timeout_seconds": 0,
            })
            sink.write(json.dumps([{"x": 1}]).encode(), {})
            sink.write(json.dumps([{"x": 2}]).encode(), {})
            mock_module.Client.assert_called_once()
            mock_client.disconnect.assert_not_called()
            sink.close()

        mock_client.disconnect.assert_called_once()


# ── 7. Persistent NatsSink & WebSocketSink ────────────────────────────────────


class TestPersistentNatsAndWebSocket:
    def test_nats_reuses_connection_and_reconnects_on_error(self):
        from tram.connectors.nats.sink import NatsSink

        nc1 = AsyncMock()
        nc1.is_closed = False
        nc1.publish.side_effect = [None, ConnectionError("dropped")]
        nc2 = AsyncMock()
        nc2.is_closed = False

        mock_nats = MagicMock()
        mock_nats.connect = AsyncMock(side_effect=[nc1, nc2])

        with patch.dict(sys.modules, {"nats": mock_nats}):
            sink = NatsSink({"subject": "s"})
            sink.write(b"m1", {})
            sink.write(b"m2", {})
            sink.close()

        assert mock_nats.connect.await_count == 2
        nc1.close.assert_awaited_once()
        nc2.publish.assert_awaited_once_with("s", b"m2")
        nc2.close.assert_awaited_once()

    def test_websocket_reconnects_on_error_and_closes(self):
        from tram.connectors.websocket.sink import WebSocketSink

        ws1 = AsyncMock()
        ws1.closed = False
        ws1.send.side_effect = [None, RuntimeError("ws closed")]
        ws2 = AsyncMock()
        ws2.closed = False

        mock_ws = MagicMock()
        mock_ws.connect = AsyncMock(side_effect=[ws1, ws2])

        with patch.dict(sys.modules, {"websockets": mock_ws}):
            sink = WebSocketSink({"url": "ws://example.com"})
            sink.write(b"m1", {})
            sink.write(b"m2", {})
            sink.close()

        assert mock_ws.connect.await_count == 2
        ws1.close.assert_awaited_once()
        ws2.send.assert_awaited_once_with(b"m2")
        ws2.close.assert_awaited_once()
