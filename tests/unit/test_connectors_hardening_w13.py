"""Wave 1 PR 1.3 hardening tests: connectors, path traversal, SSH, transforms, serializers."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.core.exceptions import SinkError, TransformError


class TestMqttSinkLoopLifecycle:
    def test_loop_start_stop_and_disconnect_called(self):
        from tram.connectors.mqtt.sink import MqttSink

        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_client.publish.return_value = mock_result
        call_order: list[str] = []
        mock_client.connect.side_effect = lambda *a, **kw: call_order.append("connect")
        mock_client.loop_start.side_effect = lambda: call_order.append("loop_start")
        mock_client.publish.side_effect = lambda *a, **kw: (
            call_order.append("publish") or mock_result
        )
        mock_result.wait_for_publish.side_effect = lambda *a, **kw: call_order.append("wait")
        mock_client.loop_stop.side_effect = lambda: call_order.append("loop_stop")
        mock_client.disconnect.side_effect = lambda: call_order.append("disconnect")

        with patch.object(MqttSink, "_get_mqtt_client", return_value=mock_client):
            sink = MqttSink({"host": "broker.example.com", "topic": "t", "qos": 1})
            sink.write(b"payload", {})
            sink.close()

        assert call_order == [
            "connect",
            "loop_start",
            "publish",
            "wait",
            "loop_stop",
            "disconnect",
        ]

    def test_loop_stop_and_disconnect_called_on_publish_error(self):
        from tram.connectors.mqtt.sink import MqttSink

        mock_client = MagicMock()
        mock_result = MagicMock()
        mock_result.wait_for_publish.side_effect = RuntimeError("broker timeout")
        mock_client.publish.return_value = mock_result

        with patch.object(MqttSink, "_get_mqtt_client", return_value=mock_client):
            sink = MqttSink({"host": "broker.example.com", "topic": "t", "qos": 1})
            with pytest.raises(SinkError, match="broker timeout"):
                sink.write(b"payload", {})

        mock_client.loop_start.assert_called_once()
        mock_client.loop_stop.assert_called_once()
        mock_client.disconnect.assert_called_once()


class TestSqlSinkUpsertAndChunking:
    def test_bulk_insert_chunks_large_batches(self, tmp_path):
        import sqlalchemy as sa

        from tram.connectors.sql.sink import SqlSink

        db_path = tmp_path / "chunked.db"
        url = f"sqlite:///{db_path}"
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)"))
        engine.dispose()

        records = [{"id": i, "val": f"v{i}"} for i in range(1200)]
        sink = SqlSink({"connection_url": url, "table": "items", "chunk_size": 500})

        execute_counts = []
        orig_create_engine = sa.create_engine

        def wrapped_create_engine(*args, **kwargs):
            eng = orig_create_engine(*args, **kwargs)
            orig_connect = eng.connect

            def wrapped_connect():
                conn = orig_connect()
                orig_exec = conn.execute

                def counted_exec(*a, **kw):
                    execute_counts.append(1)
                    return orig_exec(*a, **kw)

                conn.execute = counted_exec
                return conn

            eng.connect = wrapped_connect
            return eng

        with patch("sqlalchemy.create_engine", side_effect=wrapped_create_engine):
            sink.write(json.dumps(records).encode(), {})

        assert len(execute_counts) == 3  # 500 + 500 + 200
        verify_eng = sa.create_engine(url)
        with verify_eng.connect() as conn:
            total = conn.execute(sa.text("SELECT COUNT(*) FROM items")).scalar()
        verify_eng.dispose()
        assert total == 1200

    def test_mysql_upsert_uses_on_duplicate_key_update_without_insert_replace_bug(self):
        from sqlalchemy.dialects import mysql

        from tram.connectors.sql.sink import SqlSink

        mock_sa = MagicMock()
        mock_engine = MagicMock()
        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_engine.connect.return_value = mock_conn
        mock_engine.dialect.name = "mysql"

        import sqlalchemy as real_sa

        metadata = real_sa.MetaData()
        real_table = real_sa.Table(
            "metrics",
            metadata,
            real_sa.Column("id", real_sa.Integer, primary_key=True),
            real_sa.Column("val", real_sa.String(32)),
        )
        mock_sa.create_engine.return_value = mock_engine
        mock_sa.MetaData.return_value = metadata
        mock_sa.Table.return_value = real_table

        compiled_sql: list[str] = []

        def capture_execute(stmt):
            compiled_sql.append(str(stmt.compile(dialect=mysql.dialect())))

        mock_conn.execute.side_effect = capture_execute

        with patch.dict(sys.modules, {"sqlalchemy": mock_sa}):
            sink = SqlSink(
                {
                    "connection_url": "mysql+pymysql://u:p@h/db",
                    "table": "metrics",
                    "mode": "upsert",
                    "upsert_keys": ["id"],
                }
            )
            sink.write(b'[{"id": 1, "val": "a"}]', {})

        assert len(compiled_sql) == 1
        sql_text = compiled_sql[0].upper()
        assert "INSERT REPLACE INTO" not in sql_text
        assert "ON DUPLICATE KEY UPDATE" in sql_text


class TestOpenSearchPartialErrorsAndSsl:
    def test_partial_batch_error_raises_sink_error_and_closes_client(self):
        from tram.connectors.opensearch.sink import OpenSearchSink

        mock_client = MagicMock()
        mock_client.bulk.return_value = {
            "errors": True,
            "items": [
                {"index": {"_id": "1", "status": 201}},
                {"index": {"_id": "2", "error": {"type": "mapper_parsing_exception"}}},
            ],
        }
        sink = OpenSearchSink({"hosts": ["http://os.example.com:9200"], "index": "idx"})
        sink._client = mock_client
        with patch.object(sink, "_get_client", return_value=mock_client):
            with pytest.raises(SinkError, match="1 of 2 documents failed"):
                sink.write(b'[{"a": 1}, {"a": 2}]', {})

        # Persistent client is reused across writes and closed on sink.close().
        mock_client.close.assert_not_called()
        sink.close()
        mock_client.close.assert_called_once()

    def test_test_connection_uses_no_redirect_and_respects_verify_ssl(self):
        from tram.connectors.opensearch.sink import OpenSearchSink

        sink = OpenSearchSink(
            {
                "hosts": ["https://os.example.com:9200"],
                "index": "idx",
                "verify_ssl": False,
            }
        )
        fake_resp = MagicMock()
        fake_resp.read.return_value = b'{"name": "node-1", "version": {"number": "2.11.0"}}'
        fake_resp.__enter__ = MagicMock(return_value=fake_resp)
        fake_resp.__exit__ = MagicMock(return_value=False)

        captured_handlers: list = []

        def fake_build_opener(*handlers):
            captured_handlers.extend(handlers)
            opener = MagicMock()
            opener.open.return_value = fake_resp
            return opener

        with patch("urllib.request.build_opener", side_effect=fake_build_opener):
            res = sink.test_connection()

        assert res["ok"] is True
        assert any(hasattr(h, "redirect_request") for h in captured_handlers)
        https_handlers = [h for h in captured_handlers if hasattr(h, "_context")]
        assert https_handlers
        assert https_handlers[0]._context.check_hostname is False


class TestKafkaSinkClose:
    def test_close_flushes_and_closes_producer_idempotently(self):
        from tram.connectors.kafka.sink import KafkaSink

        sink = KafkaSink({"brokers": ["kafka.example.com:9092"], "topic": "t"})
        mock_producer = MagicMock()
        sink._producer = mock_producer

        sink.close()
        mock_producer.flush.assert_called_once_with(timeout=10)
        mock_producer.close.assert_called_once_with(timeout=10)
        assert sink._producer is None

        # Second close is a no-op
        sink.close()
        assert mock_producer.flush.call_count == 1


class TestConnectorsRouterAsyncOffload:
    def test_test_connector_offloads_to_threadpool(self):
        from tram.api.routers.connectors import router

        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)

        main_thread_id = threading.get_ident()
        observed_threads: list[int] = []

        def fake_do_test(conn_type, config):
            observed_threads.append(threading.get_ident())
            return {"ok": True, "latency_ms": 1, "detail": "ok"}

        with (
            patch("tram.api.routers.connectors._reject_forbidden_target"),
            patch("tram.api.routers.connectors._do_test", side_effect=fake_do_test),
        ):
            resp = client.post("/api/connectors/test", json={"type": "kafka", "config": {}})

        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert observed_threads and observed_threads[0] != main_thread_id

    def test_do_test_does_not_block_past_timeout_on_hung_probe(self):
        from tram.api.routers import connectors

        release = threading.Event()

        class HungConnector:
            def test_connection(self):
                release.wait(timeout=5.0)
                return {"ok": True}

        with (
            patch.object(connectors, "_TIMEOUT_S", 0.05),
            patch("tram.registry.registry._sources", {"hung": HungConnector}),
            patch("tram.registry.registry._sinks", {}),
        ):
            t0 = time.monotonic()
            res = connectors._do_test("hung", {})
            elapsed = time.monotonic() - t0

        release.set()
        assert res["ok"] is False
        assert "Timeout" in res["error"]
        assert elapsed < 2.0


class TestPathTraversalAndSymlinkContainment:
    def test_render_filename_sanitizes_traversal_tokens(self):
        from tram.connectors.file_sink_common import render_filename

        name = render_filename(
            "{source_filename}_{field.env}.json",
            opened_at=datetime(2026, 12, 7, tzinfo=UTC),
            part_index=1,
            max_index=1,
            meta={
                "source_filename": "../../etc/passwd",
                "field_values": {"env": "..\\..\\secret"},
            },
        )
        assert "/" not in name
        assert "\\" not in name
        assert ".." not in name

    def test_local_rolling_backend_rejects_traversal_and_symlink_escape(self, tmp_path):
        from tram.connectors.file_sink_common import LocalRollingBackend

        root = tmp_path / "out"
        root.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        link = root / "escape"
        link.symlink_to(outside)

        backend = LocalRollingBackend(root, overwrite=True)
        with pytest.raises(SinkError, match="Path traversal rejected"):
            backend.join_root("../outside/evil.json")
        with pytest.raises(SinkError, match="Path traversal rejected"):
            backend.join_root("escape/evil.json")

    def test_sftp_rolling_backend_rejects_traversal(self):
        from tram.connectors.file_sink_common import SftpRollingBackend

        backend = SftpRollingBackend("/data/out")
        with pytest.raises(SinkError, match="Path traversal rejected"):
            backend.join_root("../etc/passwd")
        with pytest.raises(SinkError, match="Path traversal rejected"):
            backend.join_root("/etc/passwd")
        assert backend.join_root("good.bin") == "/data/out/good.bin"

    def test_ftp_sink_rejects_traversal(self):
        from tram.connectors.ftp.sink import FTPSink

        sink = FTPSink(
            {
                "host": "ftp.example.com",
                "username": "u",
                "password": "p",
                "remote_path": "/upload",
                "filename_template": "../evil.txt",
            }
        )
        mock_ftp = MagicMock()
        with pytest.raises(SinkError, match="Path traversal rejected"):
            sink._write_once(b"data", {}, mock_ftp)

    def test_schemas_safe_join_blocks_symlink_escape_and_closes_file(self, tmp_path, monkeypatch):
        from tram.api.routers import schemas

        schema_dir = tmp_path / "schemas"
        schema_dir.mkdir()
        outside = tmp_path / "secret.proto"
        outside.write_text("secret")
        (schema_dir / "link.proto").symlink_to(outside)

        monkeypatch.setenv("TRAM_SCHEMA_DIR", str(schema_dir))
        app = FastAPI()
        app.include_router(schemas.router)
        client = TestClient(app)

        resp = client.get("/api/schemas/link.proto")
        assert resp.status_code == 400


class TestSftpHostKeyAndKeyTypes:
    def test_strict_host_key_checking_rejects_missing_host(self, tmp_path):
        from tram.connectors.sftp.sink import SFTPSink

        kh = tmp_path / "known_hosts"
        kh.write_text("")
        sink = SFTPSink(
            {
                "host": "unknown.example.com",
                "username": "u",
                "password": "p",
                "remote_path": "/out",
                "known_hosts_path": str(kh),
            }
        )
        with pytest.raises(SinkError, match="not found in"):
            sink._connect()

    def test_ed25519_key_loaded_via_pkey_from_path(self, tmp_path):
        import paramiko

        from tram.connectors.sftp.source import SFTPSource

        key_file = tmp_path / "id_ed25519"
        key_file.write_text("dummy")
        fake_key = MagicMock()
        mock_transport = MagicMock()
        mock_sftp = MagicMock()

        source = SFTPSource(
            {
                "host": "sftp.example.com",
                "username": "u",
                "private_key_path": str(key_file),
                "remote_path": "/in",
            }
        )
        with (
            patch.object(paramiko.PKey, "from_path", return_value=fake_key) as mock_from_path,
            patch("paramiko.Transport", return_value=mock_transport),
            patch.object(paramiko.SFTPClient, "from_transport", return_value=mock_sftp),
        ):
            source._connect()

        mock_from_path.assert_called_once_with(str(key_file))
        mock_transport.connect.assert_called_once()
        assert mock_transport.connect.call_args.kwargs["pkey"] is fake_key


class TestDestructiveSourceFinalize:
    def test_s3_source_closes_body_and_skips_delete_on_unsuccessful_finalize(self):
        from tram.connectors.s3.source import S3Source

        mock_body = MagicMock()
        mock_body.read.return_value = b"data"
        mock_client = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Contents": [{"Key": "a.txt"}]}]
        mock_client.get_paginator.return_value = paginator
        mock_client.get_object.return_value = {"Body": mock_body}
        mock_boto3 = MagicMock()
        mock_boto3.client.return_value = mock_client

        with patch.dict(sys.modules, {"boto3": mock_boto3}):
            source = S3Source({"bucket": "b", "delete_after_read": True})
            results = list(source.read())
            mock_body.close.assert_called_once()
            mock_client.delete_object.assert_not_called()
            source.finalize(results[0][1], success=False)
            mock_client.delete_object.assert_not_called()
            source.close()
            mock_client.close.assert_called_once()

    def test_redis_source_close_and_unsuccessful_finalize(self):
        from tram.connectors.redis.source import RedisSource

        mock_redis = MagicMock()
        mock_client = MagicMock()
        mock_client.lrange.return_value = [b"item"]
        mock_redis.Redis.return_value = mock_client

        with patch.dict(sys.modules, {"redis": mock_redis}):
            source = RedisSource({"key": "k", "delete_after_read": True})
            results = list(source.read())
            source.finalize(results[0][1], success=False)
            mock_client.delete.assert_not_called()
            source.close()
            mock_client.close.assert_called_once()

    def test_redis_source_delete_after_read_via_executor(self, tmp_path):
        from tram.connectors.local.sink import LocalSink
        from tram.core.context import RunStatus
        from tram.pipeline.executor import PipelineExecutor
        from tram.pipeline.loader import load_pipeline_from_yaml

        out_dir = tmp_path / "out"
        config = load_pipeline_from_yaml(
            f"""pipeline:
  name: redis-finalize-test
  on_error: abort
  source:
    type: redis
    mode: list
    key: mylist
    delete_after_read: true
  serializer_in:
    type: json
  serializer_out:
    type: ndjson
  sink:
    type: local
    path: {out_dir}
    file_mode: single
    filename_template: "out.ndjson"
"""
        )

        # Case 1: sink failure -> client.delete() must NOT be called
        mock_redis_fail = MagicMock()
        mock_client_fail = MagicMock()
        mock_client_fail.lrange.return_value = [b'{"id": 1}']
        mock_redis_fail.Redis.return_value = mock_client_fail

        executor_fail = PipelineExecutor()
        sink_fail = LocalSink(config.sinks[0].model_dump())
        with (
            patch.dict(sys.modules, {"redis": mock_redis_fail}),
            patch.object(executor_fail, "_build_sinks", return_value=[(sink_fail, None, [])]),
            patch.object(sink_fail, "write", side_effect=SinkError("sink boom")),
        ):
            res_fail = executor_fail.batch_run(config)

        assert res_fail.status == RunStatus.FAILED
        mock_client_fail.delete.assert_not_called()

        # Case 2: sink success -> client.delete("mylist") IS called
        mock_redis_ok = MagicMock()
        mock_client_ok = MagicMock()
        mock_client_ok.lrange.return_value = [b'{"id": 1}']
        mock_redis_ok.Redis.return_value = mock_client_ok

        executor_ok = PipelineExecutor()
        with patch.dict(sys.modules, {"redis": mock_redis_ok}):
            res_ok = executor_ok.batch_run(config)

        assert res_ok.status == RunStatus.SUCCESS
        mock_client_ok.delete.assert_called_once_with("mylist")


class TestTemplateAndSerializerHardening:
    def test_template_blocks_attribute_traversal(self):
        from tram.transforms.template import TemplateTransform

        t = TemplateTransform({"fields": {"leak": "{host.__class__.__init__.__globals__}"}})
        with pytest.raises(TransformError):
            t.apply([{"host": "example.com"}])

    def test_serializers_have_rlock_and_thread_safe_cache(self, tmp_path):
        from tram.serializers import asn1_serializer, protobuf_serializer

        assert isinstance(protobuf_serializer._COMPILE_LOCK, type(threading.RLock()))
        assert isinstance(asn1_serializer._SCHEMA_CACHE_LOCK, type(threading.RLock()))

        schema_file = tmp_path / "test.asn"
        schema_file.write_text("Test DEFINITIONS ::= BEGIN END")
        compiled = MagicMock()
        compiled.decode.return_value = {"ok": 1}
        compile_calls = 0

        def slow_compile(files, encoding):
            nonlocal compile_calls
            compile_calls += 1
            time.sleep(0.02)
            return compiled

        fake_asn1tools = SimpleNamespace(compile_files=slow_compile)
        asn1_serializer._SCHEMA_CACHE.clear()

        def worker():
            s = asn1_serializer.Asn1Serializer(
                {"schema_file": str(schema_file), "message_class": "Foo"}
            )
            return s.parse(b"payload")

        with pytest.MonkeyPatch.context() as mp:
            mp.setitem(sys.modules, "asn1tools", fake_asn1tools)
            with ThreadPoolExecutor(max_workers=4) as ex:
                results = list(ex.map(lambda _: worker(), range(4)))

        assert all(r == [{"ok": 1}] for r in results)
        assert compile_calls == 1
