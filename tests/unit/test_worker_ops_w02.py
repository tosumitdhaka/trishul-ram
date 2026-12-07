"""Unit tests for Wave 0 PR 0.2 — worker metrics, readiness, SIGTERM drain, DLQ spool metric, and Helm defaults."""

from __future__ import annotations

import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import yaml
from fastapi.testclient import TestClient

from tram.agent.journal import JournalHealth, WorkerJournal
from tram.agent.server import create_worker_app
from tram.core.context import PipelineRunContext
from tram.daemon.server import serve
from tram.metrics.registry import DLQ_SPOOLED_TOTAL, DLQ_WRITE_FAILED
from tram.pipeline.executor import _spool_dlq_envelope, _write_dlq_envelope

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_worker_app_with_journal(tmp_path: Path, worker_id: str = "w-ops"):
    journal = WorkerJournal(tmp_path / "journal.db")
    return create_worker_app(
        worker_id=worker_id,
        manager_url="http://manager:8765",
        journal=journal,
    )


def _make_worker_config(**overrides):
    from tram.core.config import AppConfig

    defaults = dict(
        host="0.0.0.0",
        port=8765,
        pipeline_dir="./pipelines",
        state_dir=None,
        api_url="http://localhost:8765",
        log_level="INFO",
        log_format="json",
        workers=1,
        reload_on_start=False,
        node_id="worker-0",
        db_url="",
        shutdown_timeout=30,
        api_key="",
        rate_limit=0,
        rate_limit_window=60,
        tls_certfile="",
        tls_keyfile="",
        otel_endpoint="",
        otel_service="tram",
        watch_pipelines=False,
        mib_dir="/mibs",
        schema_dir="/schemas",
        schema_registry_url="",
        schema_registry_username="",
        schema_registry_password="",
        ui_dir="/ui",
        auth_users="",
        templates_dir="/tram-templates",
        tram_mode="worker",
        manager_url="http://manager:8765",
        stats_interval=30,
        worker_urls="",
        worker_replicas=0,
        worker_service="tram-worker",
        worker_namespace="default",
        worker_port=8766,
        worker_ingress_port=8767,
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


# ── Worker /metrics ────────────────────────────────────────────────────────────


class TestWorkerMetricsEndpoint:
    def test_worker_exposes_prometheus_metrics(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "tram_records_in_total" in resp.text or "tram_dlq_spooled_total" in resp.text

    def test_worker_metrics_exempt_even_in_enforce_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_API_KEY", "super-secret")
        monkeypatch.setenv("TRAM_INTERNAL_AUTH_MODE", "enforce")
        app = _make_worker_app_with_journal(tmp_path)
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/metrics")
        assert resp.status_code == 200


# ── Worker /agent/ready and /agent/health ──────────────────────────────────────


class TestWorkerReadyAndHealth:
    def test_ready_returns_200_when_healthy(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=True))
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/ready")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ready"] is True
        assert data["ingress_up"] is True
        assert data["draining"] is False
        assert data["journal_state"] == "ok"

    def test_ready_returns_503_when_draining(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=True))
        app.state.worker.begin_drain(deadline=9999999999.0)
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["ready"] is False
        assert data["draining"] is True

    def test_ready_returns_503_when_journal_corrupt_or_unavailable(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=True))
        app.state.journal.health = MagicMock(
            return_value=JournalHealth(
                state="fatal",
                detail="corrupt sqlite db",
                size_bytes=0,
                quota_bytes=1024,
                headroom_bytes=1024,
            )
        )
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["ready"] is False
        assert data["journal_state"] == "fatal"

    def test_ready_returns_503_when_ingress_dead(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=False))
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["ready"] is False
        assert data["ingress_up"] is False

    def test_health_returns_503_when_ingress_dead(self, tmp_path):
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=False))
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/health")
        assert resp.status_code == 503
        data = resp.json()
        assert data["ok"] is False
        assert data["ingress_up"] is False

    def test_ready_exempt_even_in_enforce_mode(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_API_KEY", "super-secret")
        monkeypatch.setenv("TRAM_INTERNAL_AUTH_MODE", "enforce")
        app = _make_worker_app_with_journal(tmp_path)
        app.state.ingress_thread = MagicMock(is_alive=MagicMock(return_value=True))
        client = TestClient(app, raise_server_exceptions=True)

        resp = client.get("/agent/ready")
        assert resp.status_code == 200


# ── Worker SIGTERM graceful exit signaling ─────────────────────────────────────


class TestWorkerSigtermGracefulExit:
    def test_sigterm_sets_should_exit_on_both_servers_and_uses_non_daemon_threads(self):
        config = _make_worker_config()
        fake_agent_app = MagicMock()
        fake_agent_app.state = SimpleNamespace()
        fake_ingress_app = MagicMock()

        created_servers = []
        created_threads = []
        installed_handlers = {}
        orig_sigterm = MagicMock(name="orig_sigterm")
        orig_sigint = MagicMock(name="orig_sigint")

        class FakeServer:
            def __init__(self, cfg):
                self.config = cfg
                self.should_exit = False
                self.run_called = False
                created_servers.append(self)

            def install_signal_handlers(self):
                raise AssertionError("uvicorn per-thread signal handlers must be disabled")

            def run(self):
                self.run_called = True

        class FakeThread:
            def __init__(self, target=None, name=None, daemon=None):
                self._target = target
                self.name = name
                self.daemon = daemon
                self._alive = False
                self.joined = False
                created_threads.append(self)

            def start(self):
                self._alive = True
                if self._target:
                    self._target()
                # Fire SIGTERM once both servers are started to verify handler behavior
                if len(created_threads) == 2 and signal.SIGTERM in installed_handlers:
                    installed_handlers[signal.SIGTERM](signal.SIGTERM, None)
                self._alive = False

            def join(self, timeout=None):
                self.joined = True

            def is_alive(self):
                return self._alive

        def fake_getsignal(sig):
            return orig_sigterm if sig == signal.SIGTERM else orig_sigint

        def fake_signal(sig, handler):
            installed_handlers[sig] = handler

        with patch("tram.daemon.server.setup_logging"), \
             patch("uvicorn.Config", side_effect=lambda app, **kw: SimpleNamespace(app=app, **kw)), \
             patch("uvicorn.Server", side_effect=FakeServer), \
             patch("tram.agent.server.create_worker_app", return_value=fake_agent_app), \
             patch("tram.agent.server.create_worker_ingress_app", return_value=fake_ingress_app), \
             patch("threading.Thread", side_effect=FakeThread), \
             patch("signal.getsignal", side_effect=fake_getsignal), \
             patch("signal.signal", side_effect=fake_signal):
            serve(config)

        assert len(created_servers) == 2
        assert all(s.run_called for s in created_servers)
        assert all(s.should_exit is True for s in created_servers)
        assert len(created_threads) == 2
        assert all(t.daemon is False for t in created_threads)
        assert all(t.joined is True for t in created_threads)
        # Original signal handlers restored in finally
        assert installed_handlers[signal.SIGTERM] is orig_sigterm
        assert installed_handlers[signal.SIGINT] is orig_sigint


# ── DLQ_SPOOLED_TOTAL metric ───────────────────────────────────────────────────


class TestDlqSpooledMetric:
    def test_dlq_spooled_total_increments_on_disk_spool(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_DLQ_SPOOL_DIR", str(tmp_path))
        pipeline = "dlq_spool_metric_ok_pipe"
        ctx = PipelineRunContext(pipeline_name=pipeline, run_id="run-1")

        before = DLQ_SPOOLED_TOTAL.labels(pipeline=pipeline)._value.get()
        failing_sink = MagicMock()
        failing_sink.write.side_effect = RuntimeError("kafka down")

        ok = _write_dlq_envelope(
            failing_sink,
            ctx,
            stage="sink",
            error="primary failed",
            record={"id": 1},
        )
        after = DLQ_SPOOLED_TOTAL.labels(pipeline=pipeline)._value.get()

        assert ok is True
        assert after - before == 1.0
        assert len(list(tmp_path.glob("*.json"))) == 1

    def test_dlq_spooled_total_not_incremented_when_spool_fails(self, tmp_path, monkeypatch):
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("file")
        monkeypatch.setenv("TRAM_DLQ_SPOOL_DIR", str(blocker))
        pipeline = "dlq_spool_metric_fail_pipe"
        ctx = PipelineRunContext(pipeline_name=pipeline, run_id="run-2")

        spooled_before = DLQ_SPOOLED_TOTAL.labels(pipeline=pipeline)._value.get()
        failed_before = DLQ_WRITE_FAILED.labels(pipeline=pipeline)._value.get()

        res = _spool_dlq_envelope({"record": {"id": 2}}, ctx, error="dlq broken")

        spooled_after = DLQ_SPOOLED_TOTAL.labels(pipeline=pipeline)._value.get()
        failed_after = DLQ_WRITE_FAILED.labels(pipeline=pipeline)._value.get()

        assert res is None
        assert spooled_after == spooled_before
        assert failed_after - failed_before == 1.0


# ── Helm production defaults & template static checks ──────────────────────────


class TestHelmProductionDefaults:
    def test_values_yaml_has_production_defaults(self):
        values = yaml.safe_load((REPO_ROOT / "helm" / "values.yaml").read_text())

        assert values["image"]["registry"] == "ghcr.io"
        assert values["image"]["repository"] == "tosumitdhaka/trishul-ram"
        assert values["image"]["tag"] == ""
        assert values["manager"]["enabled"] is False
        assert values["manager"]["persistence"]["existingClaim"] == ""
        assert values["manager"]["image"]["registry"] == "ghcr.io"
        assert values["manager"]["image"]["repository"] == "tosumitdhaka/trishul-ram-manager"
        assert values["manager"]["image"]["tag"] == ""
        assert values["worker"]["image"]["registry"] == "ghcr.io"
        assert values["worker"]["image"]["repository"] == "tosumitdhaka/trishul-ram-worker"
        assert values["worker"]["image"]["tag"] == ""
        assert values["worker"]["ingressService"]["type"] == "ClusterIP"
        assert values["service"]["type"] == "ClusterIP"
        assert "networkPolicy" in values
        assert values["networkPolicy"]["enabled"] is False

    def test_values_kind_yaml_holds_dev_overrides(self):
        kind_vals = yaml.safe_load((REPO_ROOT / "helm" / "values-kind.yaml").read_text())

        assert kind_vals["image"]["tag"] == "local-20260420-v131"
        assert kind_vals["manager"]["enabled"] is True
        assert kind_vals["manager"]["persistence"]["existingClaim"] == "manager-data-trishul-ram-manager-0"
        assert kind_vals["service"]["type"] == "NodePort"
        assert kind_vals["service"]["nodePort"] == 30001
        assert kind_vals["worker"]["ingressService"]["type"] == "NodePort"
        assert kind_vals["worker"]["ingressService"]["nodePort"] == 30002

    def test_templates_contain_w02_fixes(self):
        netpol = (REPO_ROOT / "helm" / "templates" / "networkpolicy.yaml").read_text()
        assert ".Values.worker.agentPort" not in netpol
        assert ".Values.worker.port" in netpol
        assert ".Values.worker.ingressPort" in netpol

        for tmpl_name in ("statefulset.yaml", "manager-statefulset.yaml"):
            content = (REPO_ROOT / "helm" / "templates" / tmpl_name).read_text()
            assert 'scheme: {{ ternary "HTTPS" "HTTP" .Values.tls.enabled }}' in content

        worker_sts = (REPO_ROOT / "helm" / "templates" / "worker-statefulset.yaml").read_text()
        assert "path: /agent/ready" in worker_sts
        assert "/var/lib/tram/worker/dlq-spool" in worker_sts

        helpers = (REPO_ROOT / "helm" / "templates" / "_helpers.tpl").read_text()
        assert "default .Chart.AppVersion" in helpers
