"""Unit tests for v1.10.1 Wave 2 performance optimizations."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.file_sink_common import (
    LocalRollingBackend,
    RollingWriter,
    file_state_key,
    render_filename,
    utc_now,
)
from tram.connectors.local.source import LocalSource
from tram.connectors.prometheus_rw.source import PrometheusRWSource, _get_write_request_cls
from tram.core.config import http_accelerated
from tram.core.context import RunStatus
from tram.interfaces.base_source import BaseSource, DecodedBatch
from tram.models.pipeline import NdjsonSerializerConfig, PipelineConfig
from tram.pipeline import executor as executor_mod
from tram.pipeline.executor import PipelineExecutor
from tram.serializers.ndjson_serializer import NdjsonSerializer


def _make_batch_pipeline(extra_yaml: str = "") -> PipelineConfig:
    import yaml

    raw = f"""
    name: wave2-test
    source:
      type: local
      path: /tmp/in
    serializer_in:
      type: json
    serializer_out:
      type: ndjson
    sinks:
      - type: local
        path: /tmp/out
    {extra_yaml}
    """
    return PipelineConfig.model_validate(yaml.safe_load(raw))


# ── 1. Core orjson dependency, Dockerfiles & NdjsonSerializer default ─────────


class TestPackagingAndNdjsonDefault:
    def test_pyproject_declares_orjson_core_dependency(self):
        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        deps = data["project"]["dependencies"]
        assert any(dep.startswith("orjson>=3.10,<4") for dep in deps)

    def test_dockerfiles_enable_http_acceleration_while_config_defaults_off(self, monkeypatch):
        repo_root = Path(__file__).resolve().parents[2]
        assert "ENV TRAM_HTTP_ACCELERATED=1" in (repo_root / "Dockerfile").read_text(encoding="utf-8")
        assert "ENV TRAM_HTTP_ACCELERATED=1" in (repo_root / "Dockerfile.worker").read_text(encoding="utf-8")
        monkeypatch.delenv("TRAM_HTTP_ACCELERATED", raising=False)
        assert http_accelerated() is False

    def test_ndjson_serializer_defaults_to_ensure_ascii_false(self):
        cfg = NdjsonSerializerConfig(type="ndjson")
        assert cfg.ensure_ascii is False

        ser = NdjsonSerializer({})
        assert ser.ensure_ascii is False
        out = ser.serialize([{"city": "München", "val": 1}])
        assert "München".encode() in out
        assert b"\\u00fc" not in out

    def test_ndjson_serializer_explicit_ensure_ascii_true_escapes_unicode(self):
        ser = NdjsonSerializer({"ensure_ascii": True})
        assert ser.ensure_ascii is True
        out = ser.serialize([{"city": "München", "val": 1}])
        assert out.isascii()
        assert b"\\u00fc" in out
        assert json.loads(out.decode("utf-8")) == {"city": "München", "val": 1}


# ── 2. PrometheusRWSource pre-decoded bypass ──────────────────────────────────


class _PreDecodedTestSource(BaseSource):
    def __init__(self, batches: list[tuple[DecodedBatch, dict]]) -> None:
        super().__init__({})
        self._batches = batches
        self.read_called = False
        self.read_batches_called = False

    def read(self):
        self.read_called = True
        for batch, meta in self._batches:
            yield json.dumps(batch.records).encode("utf-8"), meta

    def read_batches(self):
        self.read_batches_called = True
        yield from self._batches


class TestPrometheusRWBypass:
    def _build_prom_payload(self) -> bytes:
        WriteRequest = _get_write_request_cls()
        wr = WriteRequest()
        ts = wr.timeseries.add()
        lbl = ts.labels.add()
        lbl.name, lbl.value = "__name__", "http_requests_total"
        lbl2 = ts.labels.add()
        lbl2.name, lbl2.value = "env", "prod"
        s = ts.samples.add()
        s.value, s.timestamp = 42.5, 1700000000000
        return wr.SerializeToString()

    def test_prometheus_rw_read_batches_and_read_parity(self, monkeypatch):
        pytest.importorskip("google.protobuf")
        from tram.connectors.webhook.source import _WEBHOOK_REGISTRY

        raw_proto = self._build_prom_payload()
        compressed = b"fake-snappy:" + raw_proto

        src = PrometheusRWSource({"path": "prom-w2-bypass"})
        monkeypatch.setattr(src, "_check_deps", lambda: None)
        monkeypatch.setattr(src, "_decompress", lambda data: data.removeprefix(b"fake-snappy:"))

        # 1) read_batches() yields DecodedBatch directly without json.dumps
        def _push_once():
            while "prom-w2-bypass" not in _WEBHOOK_REGISTRY:
                pass
            _WEBHOOK_REGISTRY["prom-w2-bypass"].put((compressed, {"req_id": "1"}))

        t = threading.Thread(target=_push_once, daemon=True)
        t.start()
        with patch("tram.connectors.prometheus_rw.source.json.dumps") as mock_dumps:
            gen = src.read_batches()
            batch, meta = next(gen)
            src.stop()
            gen.close()
        t.join(timeout=2)

        mock_dumps.assert_not_called()
        assert isinstance(batch, DecodedBatch)
        assert batch.raw_bytes_len == len(compressed)
        assert meta["source"] == "prometheus_rw"
        assert meta["req_id"] == "1"
        assert batch.records == [
            {
                "__name__": "http_requests_total",
                "env": "prod",
                "__value__": 42.5,
                "__timestamp_ms__": 1700000000000,
            }
        ]

        # 2) read() remains backward-compatible yielding JSON bytes
        t2 = threading.Thread(target=_push_once, daemon=True)
        t2.start()
        gen2 = src.read()
        raw_json, meta2 = next(gen2)
        src.stop()
        gen2.close()
        t2.join(timeout=2)

        assert isinstance(raw_json, bytes)
        assert json.loads(raw_json.decode("utf-8")) == batch.records
        assert meta2["source"] == "prometheus_rw"

    def test_executor_bypasses_serializer_in_parse_for_decoded_batch(self):
        config = _make_batch_pipeline()
        executor = PipelineExecutor()
        records = [{"metric": "cpu", "val": 1}, {"metric": "mem", "val": 2}]
        source = _PreDecodedTestSource(
            [(DecodedBatch(records=records, raw_bytes_len=128), {"source": "prometheus_rw"})]
        )
        ser_in = MagicMock()
        ser_in.parse.side_effect = AssertionError("serializer_in.parse should be bypassed")
        written: list[bytes] = []
        sink = MagicMock()
        sink.write.side_effect = lambda data, meta: written.append(data)

        with (
            patch.object(executor, "_build_source", return_value=source),
            patch.object(executor, "_build_sinks", return_value=[(sink, None, [])]),
            patch.object(executor, "_build_serializer_in", return_value=ser_in),
            patch.object(executor, "_build_serializer_out", return_value=NdjsonSerializer({})),
            patch.object(executor, "_build_transforms", return_value=[]),
        ):
            result = executor.batch_run(config)

        assert result.status == RunStatus.SUCCESS
        assert source.read_batches_called is True
        assert source.read_called is False
        assert result.records_in == 2
        assert result.records_out == 2
        assert result.bytes_in == 128
        ser_in.parse.assert_not_called()
        assert len(written) == 1
        assert NdjsonSerializer({}).parse(written[0]) == records

    def test_executor_incremental_chunking_supports_decoded_batch(self):
        config = _make_batch_pipeline("record_chunk_size: 2")
        executor = PipelineExecutor()
        records = [{"i": i} for i in range(5)]
        source = _PreDecodedTestSource(
            [(DecodedBatch(records=records, raw_bytes_len=256), {"source": "prometheus_rw"})]
        )
        ser_in = MagicMock()
        ser_in.parse_chunks.side_effect = AssertionError("parse_chunks should be bypassed")
        written_batches: list[list[dict]] = []
        sink = MagicMock()
        sink.write.side_effect = lambda data, meta: written_batches.append(
            NdjsonSerializer({}).parse(data)
        )

        with (
            patch.object(executor, "_build_source", return_value=source),
            patch.object(executor, "_build_sinks", return_value=[(sink, None, [])]),
            patch.object(executor, "_build_serializer_in", return_value=ser_in),
            patch.object(executor, "_build_serializer_out", return_value=NdjsonSerializer({})),
            patch.object(executor, "_build_transforms", return_value=[]),
        ):
            result = executor.batch_run(config)

        assert result.status == RunStatus.SUCCESS
        assert result.records_in == 5
        assert result.records_out == 5
        assert [len(b) for b in written_batches] == [2, 2, 1]


# ── 3. Lazy LocalSource fingerprinting ────────────────────────────────────────


class TestLazyLocalSourceFingerprint:
    def test_skip_processed_false_defers_hashing_until_source_unit_id(self, tmp_path):
        payload = b'{"id": 1}\n{"id": 2}\n'
        f = tmp_path / "data.ndjson"
        f.write_bytes(payload)
        expected = hashlib.sha256(payload).hexdigest()

        source = LocalSource({"path": str(tmp_path), "skip_processed": False})
        with patch("tram.connectors.local.source.hashlib.sha256", wraps=hashlib.sha256) as spy:
            items = list(source.read())
            assert spy.call_count == 0

        assert len(items) == 1
        content, meta = items[0]
        assert content == payload
        assert "source_fingerprint" not in meta

        # Lazily computed and cached on first source_unit_id() call
        unit_id = source.source_unit_id(meta)
        assert unit_id == f"local:{tmp_path}:{expected}:0"
        assert meta["source_fingerprint"] == expected

        # Cached value reused without re-hashing even if file changes
        f.write_bytes(b"mutated-later")
        with patch("tram.connectors.local.source.hashlib.sha256") as spy2:
            assert source.source_unit_id(meta) == unit_id
            spy2.assert_not_called()

    def test_skip_processed_true_hashes_eagerly_with_parity(self, tmp_path):
        payload = b"eager-fingerprint-test"
        (tmp_path / "a.txt").write_bytes(payload)
        expected = hashlib.sha256(payload).hexdigest()

        source = LocalSource({"path": str(tmp_path), "skip_processed": True})
        _, meta = list(source.read())[0]
        assert meta["source_fingerprint"] == expected
        assert source.source_unit_id(meta) == f"local:{tmp_path}:{expected}:0"

    def test_source_unit_id_returns_none_for_missing_file(self, tmp_path):
        source = LocalSource({"path": str(tmp_path)})
        assert source.source_unit_id({"source_path": str(tmp_path / "missing.txt")}) is None


# ── 4. Conditional _post_batch_cleanup & cached _MALLOC_TRIM ──────────────────


class TestConditionalPostBatchCleanup:
    def test_skips_gc_and_trim_below_threshold(self, monkeypatch):
        config = _make_batch_pipeline()
        monkeypatch.delenv("TRAM_POST_BATCH_TRIM_BYTES", raising=False)
        monkeypatch.delenv("TRAM_POST_BATCH_TRIM_RSS_MB", raising=False)

        with (
            patch("tram.pipeline.executor.gc.collect") as collect,
            patch("tram.pipeline.executor._try_trim_process_heap", return_value=True) as trim,
        ):
            ran = PipelineExecutor._post_batch_cleanup(config, bytes_in=1024)

        assert ran is False
        collect.assert_not_called()
        trim.assert_not_called()

    def test_runs_gc_and_trim_at_or_above_threshold(self, monkeypatch):
        config = _make_batch_pipeline()
        monkeypatch.setenv("TRAM_POST_BATCH_TRIM_BYTES", "4096")
        monkeypatch.delenv("TRAM_POST_BATCH_TRIM_RSS_MB", raising=False)

        with (
            patch("tram.pipeline.executor.gc.collect") as collect,
            patch("tram.pipeline.executor._try_trim_process_heap", return_value=True) as trim,
        ):
            ran = PipelineExecutor._post_batch_cleanup(config, bytes_in=4096)

        assert ran is True
        collect.assert_called_once_with()
        trim.assert_called_once_with()

    def test_force_true_runs_cleanup_even_when_bytes_small(self, monkeypatch):
        config = _make_batch_pipeline()
        monkeypatch.delenv("TRAM_POST_BATCH_TRIM_BYTES", raising=False)
        monkeypatch.delenv("TRAM_POST_BATCH_TRIM_RSS_MB", raising=False)

        with (
            patch("tram.pipeline.executor.gc.collect") as collect,
            patch("tram.pipeline.executor._try_trim_process_heap", return_value=True) as trim,
        ):
            ran = PipelineExecutor._post_batch_cleanup(config, bytes_in=0, force=True)

        assert ran is True
        collect.assert_called_once_with()
        trim.assert_called_once_with()

    def test_rss_threshold_triggers_cleanup_even_for_small_batch(self, monkeypatch):
        config = _make_batch_pipeline()
        monkeypatch.setenv("TRAM_POST_BATCH_TRIM_BYTES", str(1024 * 1024 * 1024))
        monkeypatch.setenv("TRAM_POST_BATCH_TRIM_RSS_MB", "100")

        with (
            patch("tram.pipeline.executor._current_process_rss_mb", return_value=256.0),
            patch("tram.pipeline.executor.gc.collect") as collect,
            patch("tram.pipeline.executor._try_trim_process_heap", return_value=True) as trim,
        ):
            ran = PipelineExecutor._post_batch_cleanup(config, bytes_in=512)

        assert ran is True
        collect.assert_called_once_with()
        trim.assert_called_once_with()

    def test_try_trim_uses_cached_malloc_trim_handle(self, monkeypatch):
        called: list[int] = []
        monkeypatch.setattr(executor_mod, "_MALLOC_TRIM", lambda pad: (called.append(pad) or 1))
        assert executor_mod._try_trim_process_heap() is True
        assert called == [0]


# ── 5. RollingWriter cached template parity ───────────────────────────────────


class TestRollingWriterCachedTemplate:
    def test_static_template_caches_state_key_and_avoids_reparse(self, tmp_path):
        backend = LocalRollingBackend(tmp_path, overwrite=True)
        writer = RollingWriter(
            filename_template="events_{part}.ndjson",
            file_mode="append",
            max_records=2,
            max_time=None,
            max_bytes=None,
            max_index=10,
            sink_name="Local",
            logger=logging.getLogger("test"),
        )
        assert writer._static_state_key == ()

        meta = {"serializer_type": "ndjson", "output_record_count": 2, "pipeline_name": "p1"}
        with patch("tram.connectors.file_sink_common._FORMATTER.parse") as parse_spy:
            p1 = writer.write(b'{"a":1}\n{"a":2}\n', meta, backend=backend, handle=None)
            p2 = writer.write(b'{"a":3}\n', meta, backend=backend, handle=None)
            parse_spy.assert_not_called()

        assert p1 is not None and p1.endswith("events_01.ndjson")
        assert p2 is not None and p2.endswith("events_02.ndjson")
        assert Path(p1).read_bytes() == b'{"a":1}\n{"a":2}\n'
        assert Path(p2).read_bytes() == b'{"a":3}\n'

    def test_dynamic_field_template_parity_with_unparsed_helpers(self, tmp_path):
        template = "{pipeline}_{field.region}_{part}.ndjson"
        backend = LocalRollingBackend(tmp_path, overwrite=True)
        writer = RollingWriter(
            filename_template=template,
            file_mode="append",
            max_records=10,
            max_time=None,
            max_bytes=None,
            max_index=9,
            sink_name="Local",
            logger=logging.getLogger("test"),
        )
        assert writer._static_state_key is None

        meta_eu = {
            "pipeline_name": "telco",
            "serializer_type": "ndjson",
            "output_record_count": 1,
            "field_values": {"region": "eu"},
        }
        meta_us = {
            "pipeline_name": "telco",
            "serializer_type": "ndjson",
            "output_record_count": 1,
            "field_values": {"region": "us"},
        }

        now = utc_now()
        assert file_state_key(template, meta=meta_eu, parsed_template=writer._parsed_template) == file_state_key(template, meta=meta_eu)
        assert render_filename(
            template, opened_at=now, part_index=1, max_index=9, meta=meta_eu, parsed_template=writer._parsed_template
        ) == render_filename(template, opened_at=now, part_index=1, max_index=9, meta=meta_eu)

        with patch("tram.connectors.file_sink_common._FORMATTER.parse") as parse_spy:
            dest_eu = writer.write(b'{"r":"eu"}\n', meta_eu, backend=backend, handle=None)
            dest_us = writer.write(b'{"r":"us"}\n', meta_us, backend=backend, handle=None)
            parse_spy.assert_not_called()

        assert dest_eu is not None and dest_eu.endswith("telco_eu_1.ndjson")
        assert dest_us is not None and dest_us.endswith("telco_us_1.ndjson")
