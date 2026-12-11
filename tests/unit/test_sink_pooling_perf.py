"""Regression tests for Phase 5 Group A: Sink pooling, reuse & hot-path perf (P4, P5, P6, P11, P12, P19)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import threading
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tram.connectors.file_sink_common import (
    LocalRollingBackend,
    RollingWriter,
    SftpRollingBackend,
)


class TestSqlSinkPoolingP4:
    def test_reuses_engine_and_reflected_table_and_disposes_on_close(self, monkeypatch):
        from tram.connectors.sql.sink import SqlSink

        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.__exit__.return_value = False
        mock_engine = MagicMock()
        mock_engine.begin.return_value = mock_conn
        mock_engine.dialect.name = "postgresql"

        create_engine_mock = MagicMock(return_value=mock_engine)
        table_obj = MagicMock()
        table_ctor = MagicMock(return_value=table_obj)
        metadata_ctor = MagicMock()

        fake_sa = types.ModuleType("sqlalchemy")
        fake_sa.create_engine = create_engine_mock
        fake_sa.MetaData = metadata_ctor
        fake_sa.Table = table_ctor
        fake_sa.inspect = MagicMock()
        fake_dialects = types.ModuleType("sqlalchemy.dialects")
        fake_pg = types.ModuleType("sqlalchemy.dialects.postgresql")
        fake_pg.insert = MagicMock()
        fake_sqlite = types.ModuleType("sqlalchemy.dialects.sqlite")
        fake_sqlite.insert = MagicMock()
        monkeypatch.setitem(sys.modules, "sqlalchemy", fake_sa)
        monkeypatch.setitem(sys.modules, "sqlalchemy.dialects", fake_dialects)
        monkeypatch.setitem(sys.modules, "sqlalchemy.dialects.postgresql", fake_pg)
        monkeypatch.setitem(sys.modules, "sqlalchemy.dialects.sqlite", fake_sqlite)

        sink = SqlSink({"connection_url": "postgresql://u:p@h/db", "table": "events"})
        payload = json.dumps([{"id": 1, "v": "a"}]).encode()
        sink.write(payload, {"output_record_count": 1})
        sink.write(payload, {"output_record_count": 1})

        assert create_engine_mock.call_count == 1
        assert table_ctor.call_count == 1
        assert mock_engine.dispose.call_count == 0

        sink.close()
        assert mock_engine.dispose.call_count == 1
        # Idempotent close
        sink.close()
        assert mock_engine.dispose.call_count == 1


class TestAmqpSinkPoolingP5:
    def test_reuses_connection_and_channel_and_reconnects_once(self, monkeypatch):
        from tram.connectors.amqp.sink import AmqpSink

        channels = []
        connections = []

        def make_conn(_params):
            ch = MagicMock()
            ch.is_closed = False
            conn = MagicMock()
            conn.is_closed = False
            conn.channel.return_value = ch
            channels.append(ch)
            connections.append(conn)
            return conn

        fake_pika = types.ModuleType("pika")
        fake_pika.URLParameters = MagicMock(side_effect=lambda url: url)
        fake_pika.BlockingConnection = MagicMock(side_effect=make_conn)
        fake_pika.BasicProperties = MagicMock(side_effect=lambda **kw: kw)
        monkeypatch.setitem(sys.modules, "pika", fake_pika)

        sink = AmqpSink(
            {
                "url": "amqp://guest:guest@localhost:5672/",
                "exchange": "events",
                "routing_key": "r.1",
                "declare_exchange": True,
            }
        )
        sink.write(b'{"a":1}', {})
        sink.write(b'{"a":2}', {})

        assert fake_pika.BlockingConnection.call_count == 1
        assert channels[0].exchange_declare.call_count == 1
        assert channels[0].confirm_delivery.call_count == 1
        assert channels[0].basic_publish.call_count == 2

        # Simulate broken connection on 3rd write -> reconnect once and succeed
        channels[0].basic_publish.side_effect = ConnectionResetError("dropped")
        sink.write(b'{"a":3}', {})
        assert fake_pika.BlockingConnection.call_count == 2
        assert channels[1].basic_publish.call_count == 1

        sink.close()
        assert connections[1].close.call_count == 1


class TestOpenSearchAndElasticsearchPoolingP6:
    def test_opensearch_reuses_client_and_closes_only_on_close(self, monkeypatch):
        from tram.connectors.opensearch.sink import OpenSearchSink

        mock_client = MagicMock()
        mock_client.bulk.return_value = {"errors": False}
        os_cls = MagicMock(return_value=mock_client)

        fake_os = types.ModuleType("opensearchpy")
        fake_os.OpenSearch = os_cls
        monkeypatch.setitem(sys.modules, "opensearchpy", fake_os)

        sink = OpenSearchSink({"hosts": ["http://localhost:9200"], "index": "metrics"})
        sink.write(b'[{"id": 1}, {"id": 2}]', {})
        sink.write(b'[{"id": 3}]', {})

        assert os_cls.call_count == 1
        assert mock_client.bulk.call_count == 2
        assert mock_client.close.call_count == 0

        sink.close()
        assert mock_client.close.call_count == 1

    def test_elasticsearch_reuses_client_and_streams_generator(self, monkeypatch):
        from tram.connectors.elasticsearch.sink import ElasticsearchSink

        seen_arg_types = []
        captured_docs = []

        def fake_bulk(_client, actions, **_kwargs):
            seen_arg_types.append(type(actions))
            docs = list(actions)
            captured_docs.extend(docs)
            return len(docs), []

        mock_es_client = MagicMock()
        es_cls = MagicMock(return_value=mock_es_client)
        fake_es_pkg = types.ModuleType("elasticsearch")
        fake_es_pkg.Elasticsearch = es_cls
        fake_helpers = types.ModuleType("elasticsearch.helpers")
        fake_helpers.bulk = fake_bulk
        fake_es_pkg.helpers = fake_helpers
        monkeypatch.setitem(sys.modules, "elasticsearch", fake_es_pkg)
        monkeypatch.setitem(sys.modules, "elasticsearch.helpers", fake_helpers)

        sink = ElasticsearchSink({"hosts": ["http://localhost:9200"], "index_template": "logs"})
        sink.write(b'[{"id": 1}, {"id": 2}]', {})
        sink.write(b'[{"id": 3}]', {})

        assert es_cls.call_count == 1
        assert seen_arg_types == [types.GeneratorType, types.GeneratorType]
        assert len(captured_docs) == 3
        assert mock_es_client.close.call_count == 0

        sink.close()
        assert mock_es_client.close.call_count == 1


class TestKafkaSinglePassP11:
    def test_keyed_batch_within_caps_skips_full_reparse(self):
        from tram.connectors.kafka.sink import KafkaSink

        sink = KafkaSink(
            {
                "brokers": ["localhost:9092"],
                "topic": "t1",
                "key_field": "device_id",
            }
        )
        fake_future = MagicMock()
        fake_future.get.return_value = SimpleNamespace(topic="t1", partition=0, offset=1)
        fake_producer = MagicMock()
        fake_producer.send.return_value = fake_future
        sink._producer = fake_producer

        payload = b'[{"device_id": "router-1", "v": 42}]'
        with patch.object(sink, "_parse_payload", side_effect=AssertionError("should not re-parse")):
            sink.write(payload, {"output_record_count": 1})

        fake_producer.send.assert_called_once()
        _, kwargs = fake_producer.send.call_args
        assert kwargs["key"] == b"router-1"
        assert kwargs["value"] == payload

    def test_chunk_records_respects_ensure_ascii(self):
        from tram.connectors.kafka.sink import _chunk_records_with_payloads
        from tram.serializers.json_serializer import JsonSerializer
        from tram.serializers.ndjson_serializer import NdjsonSerializer

        records = [{"city": "München"}, {"city": "café"}]

        json_chunks = _chunk_records_with_payloads(
            records,
            serializer=JsonSerializer({"ensure_ascii": True}),
            chunk_records=10,
            chunk_bytes=1024 * 1024,
        )
        assert len(json_chunks) == 1
        json_payload = json_chunks[0][1]
        assert json_payload is not None
        assert rb"\u00fc" in json_payload
        assert rb"\u00e9" in json_payload
        assert json.loads(json_payload) == records

        ndjson_chunks = _chunk_records_with_payloads(
            records,
            serializer=NdjsonSerializer({"ensure_ascii": True}),
            chunk_records=10,
            chunk_bytes=1024 * 1024,
        )
        assert len(ndjson_chunks) == 1
        ndjson_payload = ndjson_chunks[0][1]
        assert ndjson_payload is not None
        assert rb"\u00fc" in ndjson_payload
        assert rb"\u00e9" in ndjson_payload


class TestLocalRollingBackendReuseP12:
    def test_reuses_open_handle_across_appends_and_closes_on_roll_and_close(self, tmp_path):
        backend = LocalRollingBackend(tmp_path, overwrite=True)
        assert backend._root_resolved == tmp_path.resolve()

        part_path = str(tmp_path / "part.ndjson")
        final_path = str(tmp_path / "final.ndjson")
        backend.append(None, part_path, b"line1\n")
        assert part_path in backend._open_handles
        fh_first = backend._open_handles[part_path]

        backend.append(None, part_path, b"line2\n")
        assert backend._open_handles[part_path] is fh_first
        assert (tmp_path / "part.ndjson").read_bytes() == b"line1\nline2\n"

        backend.replace(None, part_path, final_path)
        assert part_path not in backend._open_handles
        assert fh_first.closed
        assert (tmp_path / "final.ndjson").read_bytes() == b"line1\nline2\n"

        backend.close_all()

    def test_rolling_writer_close_closes_open_handles(self, tmp_path):
        backend = LocalRollingBackend(tmp_path, overwrite=True)
        writer = RollingWriter(
            filename_template="data_{index}.ndjson",
            file_mode="append",
            max_records=10,
            max_time=None,
            max_bytes=1024 * 1024,
            max_index=100,
            sink_name="local",
            logger=logging.getLogger(__name__),
        )
        writer.write(
            b'{"a":1}\n',
            {"pipeline": "p1", "serializer_type": "ndjson", "output_record_count": 1},
            backend=backend,
            handle=None,
        )
        assert len(backend._open_handles) == 1
        writer.close(backend=backend, handle=None)
        assert len(backend._open_handles) == 0

    def test_append_recovers_after_root_directory_deleted(self, tmp_path):
        root = tmp_path / "out_dir"
        backend = LocalRollingBackend(root, overwrite=True)
        backend.ensure_dir(None)
        assert root.is_dir()

        # Simulate external deletion of the root directory after ensure_dir()
        shutil.rmtree(root)
        assert not root.exists()

        target = str(root / "recovered.ndjson")
        backend.append(None, target, b'{"ok":true}\n')
        assert root.is_dir()
        assert str(root) in backend._ensured_dirs
        backend.close_all()
        assert (root / "recovered.ndjson").read_bytes() == b'{"ok":true}\n'

    def test_sftp_backend_resets_cache_on_reconnect_and_close_all(self):
        backend = SftpRollingBackend("/remote/out")

        def make_sftp_handle():
            h = MagicMock()
            fh = MagicMock()
            fh.closed = False
            fh.__enter__.return_value = fh
            h.open.return_value = fh
            return h, fh

        h1, fh1 = make_sftp_handle()
        backend.ensure_dir(h1)
        backend.ensure_dir(h1)
        assert h1.stat.call_count == 1
        backend.append(h1, "/remote/out/f.ndjson", b"a\n")
        assert h1.open.call_count == 1

        # Reconnect with a new handle without calling close_all(h1) first
        h2, fh2 = make_sftp_handle()
        backend.ensure_dir(h2)
        assert fh1.close.call_count == 1
        assert h2.stat.call_count == 1
        assert backend._active_handle is h2

        backend.append(h2, "/remote/out/f.ndjson", b"b\n")
        assert h2.open.call_count == 1
        assert fh2.write.call_count == 1

        # close_all(h2) must close handles, prune _ensured_dirs, and clear _active_handle
        backend.close_all(h2)
        assert fh2.close.call_count == 1
        assert len(backend._ensured_dirs) == 0
        assert backend._active_handle is None

        # Subsequent ensure_dir re-verifies remote directory even for the same handle object
        backend.ensure_dir(h2)
        assert h2.stat.call_count == 2
        backend.close_all()


class TestSnmpPersistentLoopP19:
    def test_reuses_background_event_loop_and_stops_cleanly_on_close(self):
        from tram.connectors.snmp.sink import SNMPTrapSink

        sink = SNMPTrapSink({"host": "127.0.0.1", "port": 1162})
        loop1 = sink._ensure_loop()
        loop2 = sink._ensure_loop()
        assert loop1 is loop2
        assert sink._loop_thread is not None and sink._loop_thread.is_alive()

        async def _echo(x: int) -> int:
            return x + 1

        assert sink._run_on_loop(_echo(41)) == 42

        sink.close()
        assert sink._loop is None
        assert sink._loop_thread is None
        # Idempotent second close
        sink.close()

    def test_concurrent_write_and_close_serialized_no_notifier_race(self, monkeypatch):
        from tram.connectors.snmp.sink import SNMPTrapSink

        state = {
            "enter_count": 0,
            "exit_count": 0,
            "active_notifiers": 0,
            "max_active_notifiers": 0,
            "sent": 0,
            "send_while_closed": 0,
        }

        class FakeV2cNotifier:
            def __init__(self, **_kwargs):
                self._closed = False

            async def __aenter__(self):
                await asyncio.sleep(0.01)
                state["enter_count"] += 1
                state["active_notifiers"] += 1
                state["max_active_notifiers"] = max(
                    state["max_active_notifiers"], state["active_notifiers"]
                )
                return self

            async def __aexit__(self, *_args):
                await asyncio.sleep(0.005)
                self._closed = True
                state["exit_count"] += 1
                state["active_notifiers"] -= 1

            async def send_trap(self, _oid, varbinds=None, uptime=0):
                if self._closed:
                    state["send_while_closed"] += 1
                    raise RuntimeError("sent on closed notifier")
                await asyncio.sleep(0.01)
                if self._closed:
                    state["send_while_closed"] += 1
                    raise RuntimeError("closed mid-send")
                state["sent"] += 1

        fake_tsnmp = types.ModuleType("trishul_snmp")
        fake_tsnmp.V2cNotifier = FakeV2cNotifier
        monkeypatch.setitem(sys.modules, "trishul_snmp", fake_tsnmp)

        sink = SNMPTrapSink({"host": "127.0.0.1", "port": 1162, "version": "2c"})
        sink._snmp_stack = "trishul"

        errors: list[Exception] = []
        barrier = threading.Barrier(4)

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                sink.write(json.dumps({"1.3.6.1.4.1.1": f"v{idx}"}).encode(), {})
            except Exception as exc:
                errors.append(exc)

        def closer() -> None:
            try:
                barrier.wait(timeout=5.0)
                sink.close()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
        threads.append(threading.Thread(target=closer))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        sink.close()

        assert errors == []
        assert state["sent"] == 3
        assert state["send_while_closed"] == 0
        assert state["max_active_notifiers"] == 1
        assert state["active_notifiers"] == 0
