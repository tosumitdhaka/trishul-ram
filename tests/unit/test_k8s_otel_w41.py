"""Tests for Wave 4 PR 4.1: structured log correlation, OTel helpers, and ConfigMap watch."""
from __future__ import annotations

import json
import logging
import sys
import time
from types import ModuleType
from unittest.mock import MagicMock, patch

from tram.core.log_config import JsonFormatter, log_context
from tram.telemetry import tracing
from tram.watcher.pipeline_watcher import PipelineWatcher

_PIPE_YAML = """\
name: {name}
schedule:
  type: manual
source:
  type: local
  path: /tmp/in
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""


class TestJsonFormatterCorrelation:
    def _make_record(self, msg: str = "hello", extra: dict | None = None) -> logging.LogRecord:
        logger = logging.getLogger("tram.test")
        return logger.makeRecord(
            name="tram.test",
            level=logging.INFO,
            fn="test.py",
            lno=1,
            msg=msg,
            args=(),
            exc_info=None,
            extra=extra,
        )

    def test_injects_contextvars_and_cleans_up(self):
        fmt = JsonFormatter()
        with log_context(
            request_id="req-123",
            run_id="run-456",
            pipeline="pm-ingest",
            node_id="tram-worker-0",
        ):
            out = json.loads(fmt.format(self._make_record("inside")))
        assert out["request_id"] == "req-123"
        assert out["run_id"] == "run-456"
        assert out["pipeline"] == "pm-ingest"
        assert out["node_id"] == "tram-worker-0"

        outside = json.loads(fmt.format(self._make_record("outside")))
        assert "request_id" not in outside
        assert "run_id" not in outside
        assert "pipeline" not in outside
        assert "node_id" not in outside

    def test_extra_overrides_contextvar(self):
        fmt = JsonFormatter()
        with log_context(pipeline="ctx-pipe"):
            out = json.loads(fmt.format(self._make_record("msg", extra={"pipeline": "extra-pipe"})))
        assert out["pipeline"] == "extra-pipe"

    def test_injects_active_otel_trace_and_span_ids(self):
        fmt = JsonFormatter()
        fake_ctx = MagicMock()
        fake_ctx.is_valid = True
        fake_ctx.trace_id = 0x1234567890ABCDEF1234567890ABCDEF
        fake_ctx.span_id = 0x1234567890ABCDEF
        fake_span = MagicMock()
        fake_span.get_span_context.return_value = fake_ctx

        fake_trace = ModuleType("opentelemetry.trace")
        fake_trace.get_current_span = MagicMock(return_value=fake_span)
        fake_otel = ModuleType("opentelemetry")
        fake_otel.trace = fake_trace

        with patch.dict(sys.modules, {"opentelemetry": fake_otel, "opentelemetry.trace": fake_trace}):
            out = json.loads(fmt.format(self._make_record("traced")))
        assert out["trace_id"] == "1234567890abcdef1234567890abcdef"
        assert out["span_id"] == "1234567890abcdef"


class TestTracingHelpers:
    def setup_method(self):
        tracing._tracer = None
        tracing._provider = None

    def teardown_method(self):
        tracing._tracer = None
        tracing._provider = None

    def test_init_tracing_http_sets_insecure_true(self):
        captured = {}

        class FakeExporter:
            def __init__(self, endpoint: str, insecure: bool = False):
                captured["endpoint"] = endpoint
                captured["insecure"] = insecure

        class FakeProvider:
            def __init__(self, resource=None):
                self.processors = []

            def add_span_processor(self, proc):
                self.processors.append(proc)

            def force_flush(self, timeout_millis=5000):
                return True

            def shutdown(self):
                pass

        fake_trace = ModuleType("opentelemetry.trace")
        fake_trace.set_tracer_provider = MagicMock()
        fake_trace.get_tracer = MagicMock(return_value="my-tracer")
        fake_otel = ModuleType("opentelemetry")
        fake_otel.trace = fake_trace

        fake_exp_mod = ModuleType("opentelemetry.exporter.otlp.proto.grpc.trace_exporter")
        fake_exp_mod.OTLPSpanExporter = FakeExporter
        fake_res_mod = ModuleType("opentelemetry.sdk.resources")
        fake_res_mod.Resource = MagicMock()
        fake_sdk_trace = ModuleType("opentelemetry.sdk.trace")
        fake_sdk_trace.TracerProvider = FakeProvider
        fake_sdk_export = ModuleType("opentelemetry.sdk.trace.export")
        fake_sdk_export.BatchSpanProcessor = MagicMock()

        with patch.dict(sys.modules, {
            "opentelemetry": fake_otel,
            "opentelemetry.trace": fake_trace,
            "opentelemetry.exporter": ModuleType("opentelemetry.exporter"),
            "opentelemetry.exporter.otlp": ModuleType("opentelemetry.exporter.otlp"),
            "opentelemetry.exporter.otlp.proto": ModuleType("opentelemetry.exporter.otlp.proto"),
            "opentelemetry.exporter.otlp.proto.grpc": ModuleType("opentelemetry.exporter.otlp.proto.grpc"),
            "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": fake_exp_mod,
            "opentelemetry.sdk": ModuleType("opentelemetry.sdk"),
            "opentelemetry.sdk.resources": fake_res_mod,
            "opentelemetry.sdk.trace": fake_sdk_trace,
            "opentelemetry.sdk.trace.export": fake_sdk_export,
        }):
            tracing.init_tracing("tram-test", "http://otel-collector:4317")
            assert captured == {"endpoint": "http://otel-collector:4317", "insecure": True}
            assert tracing.force_flush() is True
            tracing.shutdown_tracing()
            assert tracing._provider is None
            assert tracing._tracer is None

    def test_traceparent_inject_and_extract_roundtrip_mocked(self):
        fake_prop = ModuleType("opentelemetry.propagate")
        fake_prop.inject = lambda carrier: carrier.__setitem__("traceparent", "00-abc-def-01")
        fake_prop.extract = lambda carrier: {"extracted": carrier.get("traceparent")}
        fake_otel = ModuleType("opentelemetry")
        fake_otel.propagate = fake_prop

        with patch.dict(sys.modules, {"opentelemetry": fake_otel, "opentelemetry.propagate": fake_prop}):
            headers = tracing.inject_traceparent({})
            assert headers["traceparent"] == "00-abc-def-01"
            ctx = tracing.extract_traceparent(headers)
            assert ctx == {"extracted": "00-abc-def-01"}

    def test_traceparent_noop_without_otel(self):
        with patch.dict(sys.modules, {"opentelemetry": None, "opentelemetry.propagate": None}):
            assert tracing.inject_traceparent({"a": "1"}) == {"a": "1"}
            assert tracing.extract_traceparent({"traceparent": "00-1-2-01"}) is None


class TestPipelineWatcherConfigMapAndOwnership:
    def _watchdog_mocks(self):
        events_mod = ModuleType("watchdog.events")

        class FileSystemEventHandler:
            pass

        events_mod.FileSystemEventHandler = FileSystemEventHandler
        observers_mod = ModuleType("watchdog.observers")
        observers_mod.Observer = MagicMock()
        watchdog_mod = ModuleType("watchdog")
        return {
            "watchdog": watchdog_mod,
            "watchdog.events": events_mod,
            "watchdog.observers": observers_mod,
        }

    def test_debounce_deduplicates_rapid_identical_modified_events(self, tmp_path):
        ctrl = MagicMock()
        ctrl._db.get_pipeline_source.return_value = "disk"
        ctrl.exists.return_value = True
        yaml_file = tmp_path / "pipe.yaml"
        yaml_file.write_text(_PIPE_YAML.format(name="pipe-a"))

        watcher = PipelineWatcher(str(tmp_path), ctrl, debounce_seconds=5.0, poll_interval_seconds=0)
        with patch.dict(sys.modules, self._watchdog_mocks()):
            watcher.start()
            try:
                ev = MagicMock(src_path=str(yaml_file), is_directory=False)
                watcher._handler.on_modified(ev)
                watcher._handler.on_modified(ev)
                watcher._handler.on_modified(ev)
                assert ctrl.update.call_count == 1
            finally:
                watcher.stop()

    def test_configmap_dotdotdata_on_moved_reloads_symlinked_yaml(self, tmp_path):
        ctrl = MagicMock()
        ctrl._db.get_pipeline_source.return_value = "disk"
        ctrl.exists.return_value = False

        v1_dir = tmp_path / "..2026_12_07_01"
        v1_dir.mkdir()
        (v1_dir / "cm-pipe.yaml").write_text(_PIPE_YAML.format(name="cm-pipe"))
        data_link = tmp_path / "..data"
        data_link.symlink_to(v1_dir)
        (tmp_path / "cm-pipe.yaml").symlink_to(data_link / "cm-pipe.yaml")

        watcher = PipelineWatcher(str(tmp_path), ctrl, debounce_seconds=0.0, poll_interval_seconds=0)
        with patch.dict(sys.modules, self._watchdog_mocks()):
            watcher.start()
            try:
                moved_ev = MagicMock(
                    src_path=str(tmp_path / "..data_tmp"),
                    dest_path=str(data_link),
                    is_directory=True,
                )
                watcher._handler.on_moved(moved_ev)
                ctrl.register.assert_called_once()

                # Now swap ..data to v2_dir with updated content
                ctrl.exists.return_value = True
                v2_dir = tmp_path / "..2026_12_07_02"
                v2_dir.mkdir()
                (v2_dir / "cm-pipe.yaml").write_text(_PIPE_YAML.format(name="cm-pipe") + "description: v2\n")
                data_link.unlink()
                data_link.symlink_to(v2_dir)

                watcher._handler.on_moved(moved_ev)
                ctrl.update.assert_called_once()
                assert "description: v2" in ctrl.update.call_args.args[1]
            finally:
                watcher.stop()

    def test_poll_fallback_detects_new_and_deleted_files(self, tmp_path):
        ctrl = MagicMock()
        ctrl._db.get_pipeline_source.return_value = "disk"
        ctrl.exists.return_value = False
        f = tmp_path / "polled.yaml"
        f.write_text(_PIPE_YAML.format(name="polled-pipe"))

        watcher = PipelineWatcher(str(tmp_path), ctrl, debounce_seconds=0.0, poll_interval_seconds=0.05)
        with patch.dict(sys.modules, self._watchdog_mocks()):
            watcher.start()
            try:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl.register.call_count == 0:
                    time.sleep(0.02)
                assert ctrl.register.call_count == 1

                ctrl.exists.return_value = True
                f.unlink()
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and ctrl.delete.call_count == 0:
                    time.sleep(0.02)
                ctrl.delete.assert_called_once_with("polled-pipe")
            finally:
                watcher.stop()

    def test_api_owned_pipeline_is_not_overwritten_or_deleted(self, tmp_path):
        ctrl = MagicMock()
        ctrl._db.get_pipeline_source.return_value = "api"
        ctrl.exists.return_value = True
        yaml_file = tmp_path / "api-pipe.yaml"
        yaml_file.write_text(_PIPE_YAML.format(name="api-pipe"))

        watcher = PipelineWatcher(str(tmp_path), ctrl, debounce_seconds=0.0, poll_interval_seconds=0)
        with patch.dict(sys.modules, self._watchdog_mocks()):
            watcher.start()
            try:
                watcher._handler.on_modified(MagicMock(src_path=str(yaml_file), is_directory=False))
                ctrl.update.assert_not_called()
                ctrl.register.assert_not_called()

                watcher._handler.on_deleted(MagicMock(src_path=str(yaml_file), is_directory=False))
                ctrl.delete.assert_not_called()
            finally:
                watcher.stop()
