"""Phase 4 unit tests — graceful SIGTERM drain & lifespan outbox ordering (M13),
state_store.close() FD hygiene (M14), degradation_notes / final stats / error
window ack (M18), and handshake secret lock+expiry + asset sync/pruning (M19).
"""

from __future__ import annotations

import json
import signal
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import respx
from fastapi.testclient import TestClient

from tram.agent.assets import sync_assets
from tram.agent.auth_tokens import mint_start_authorization
from tram.agent.journal import WorkerJournal
from tram.agent.metrics import PipelineStats
from tram.agent.server import (
    ActiveRun,
    WorkerState,
    _emit_stats_once,
    create_worker_app,
)
from tram.daemon.server import serve

_MINIMAL_YAML = """\
name: test-pipe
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

SECRET = "phase4-shutdown-secret"
_T0_DT = datetime(2026, 6, 1, tzinfo=UTC)
T0 = int(_T0_DT.timestamp())


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._t = start or _T0_DT

    def __call__(self) -> datetime:
        return self._t

    def advance(self, seconds: float) -> None:
        self._t += timedelta(seconds=seconds)


def _mint(app, *, attempt_id="a1", run_id="r1", generation=1, slot_id="s1", secret=SECRET):
    return mint_start_authorization(
        secret=secret,
        run_id=run_id,
        attempt_id=attempt_id,
        generation=generation,
        worker_session=app.state.worker_session,
        slot_id=slot_id,
        issued_at_unix=T0,
        ttl_s=300,
    )


# ── M13: Daemon SIGTERM drain ordering before agent_server.should_exit ─────


class TestM13DaemonSigtermDrainOrder:
    def test_sigterm_drains_worker_before_stopping_agent_server(self):
        events: list[str] = []
        stop_event = threading.Event()
        run_finished = threading.Event()

        def _fake_run_body():
            stop_event.wait(timeout=3.0)
            events.append("run_exited")
            run_finished.set()

        run_thread = threading.Thread(target=_fake_run_body, daemon=True)
        run_thread.start()

        worker_state = WorkerState("w1", "")
        worker_state.add(
            ActiveRun(
                pipeline_name="p1",
                run_id="r1",
                schedule_type="stream",
                started_at="2026-06-01T00:00:00+00:00",
                stop_event=stop_event,
                thread=run_thread,
            )
        )
        orig_begin_drain = worker_state.begin_drain

        def _spy_begin_drain(deadline):
            events.append("begin_drain")
            return orig_begin_drain(deadline)

        worker_state.begin_drain = _spy_begin_drain  # type: ignore[method-assign]

        fake_agent_app = MagicMock()
        fake_agent_app.state = SimpleNamespace(worker=worker_state)
        fake_ingress_app = MagicMock()

        agent_exit_event = threading.Event()
        ingress_exit_event = threading.Event()
        installed_handlers: dict[int, object] = {}

        class _FakeServer:
            def __init__(self, name: str, exit_ev: threading.Event):
                self._name = name
                self._exit_ev = exit_ev
                self._should_exit = False

            @property
            def should_exit(self) -> bool:
                return self._should_exit

            @should_exit.setter
            def should_exit(self, val: bool) -> None:
                if val and not self._should_exit:
                    events.append(f"{self._name}_should_exit")
                    self._exit_ev.set()
                self._should_exit = val

            def run(self) -> None:
                self._exit_ev.wait(timeout=5.0)

        agent_srv = _FakeServer("agent", agent_exit_event)
        ingress_srv = _FakeServer("ingress", ingress_exit_event)
        servers = iter([agent_srv, ingress_srv])

        def _capture_signal(signum, handler):
            installed_handlers[signum] = handler
            return signal.SIG_DFL

        def _fire_sigterm_soon():
            deadline = time.monotonic() + 2.0
            while signal.SIGTERM not in installed_handlers and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)
            handler = installed_handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)

        trigger = threading.Thread(target=_fire_sigterm_soon, daemon=True)
        trigger.start()

        config = SimpleNamespace(
            tram_mode="worker",
            host="127.0.0.1",
            port=8765,
            worker_port=8766,
            worker_ingress_port=8767,
            node_id="w1",
            manager_url="",
            stats_interval=30,
            api_key="",
            tls_certfile="",
            tls_keyfile="",
            otel_endpoint="",
            otel_service="",
            log_level="INFO",
            log_format="text",
            shutdown_timeout=5,
        )

        with (
            patch("tram.daemon.server.setup_logging"),
            patch("uvicorn.Config", side_effect=lambda app, **kw: SimpleNamespace(app=app, kwargs=kw)),
            patch("uvicorn.Server", side_effect=lambda cfg: next(servers)),
            patch("tram.agent.server.create_worker_app", return_value=fake_agent_app),
            patch("tram.agent.server.create_worker_ingress_app", return_value=fake_ingress_app),
            patch("signal.signal", side_effect=_capture_signal),
            patch("signal.getsignal", return_value=signal.SIG_DFL),
        ):
            serve(config)

        assert run_finished.is_set()
        assert events.index("ingress_should_exit") < events.index("agent_should_exit")
        assert events.index("begin_drain") < events.index("agent_should_exit")
        assert events.index("run_exited") < events.index("agent_should_exit")


# ── M14: state_store.close() in batch & stream finally blocks ──────────────


class TestM14StateStoreClose:
    def test_batch_thread_closes_state_store_on_exit(self, tmp_path):
        j = WorkerJournal(tmp_path / "j.db", clock=FakeClock())
        fake_store = MagicMock()
        closed = threading.Event()
        fake_store.close.side_effect = lambda: closed.set()

        try:
            app = create_worker_app(
                worker_id="w0", manager_url="http://manager", journal=j
            )
            client = TestClient(app)

            with (
                patch("tram.pipeline.state_store.HttpTransformStateStore", return_value=fake_store),
                patch("tram.agent.assets.sync_assets"),
                patch(
                    "tram.pipeline.executor.PipelineExecutor.batch_run",
                    side_effect=RuntimeError("boom"),
                ),
            ):
                resp = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r-m14-batch",
                    "schedule_type": "batch",
                })
                assert resp.status_code == 202
                assert closed.wait(timeout=3.0)
                assert fake_store.close.call_count == 1
        finally:
            j.close()

    def test_stream_thread_closes_state_store_on_exit(self, tmp_path):
        j = WorkerJournal(tmp_path / "j.db", clock=FakeClock())
        fake_store = MagicMock()
        closed = threading.Event()
        fake_store.close.side_effect = lambda: closed.set()

        def _quick_stream(*args, **kwargs):
            return None

        try:
            app = create_worker_app(
                worker_id="w0", manager_url="http://manager", journal=j
            )
            client = TestClient(app)

            with (
                patch("tram.pipeline.state_store.HttpTransformStateStore", return_value=fake_store),
                patch("tram.agent.assets.sync_assets"),
                patch(
                    "tram.pipeline.executor.PipelineExecutor.stream_run",
                    side_effect=_quick_stream,
                ),
            ):
                resp = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r-m14-stream",
                    "schedule_type": "stream",
                })
                assert resp.status_code == 202
                assert closed.wait(timeout=3.0)
                assert fake_store.close.call_count == 1
        finally:
            j.close()


# ── M18: degradation_notes, final stats on batch exception, error window ───


class TestM18ObservabilityFixes:
    def test_authorized_batch_appends_degradation_notes_and_emits_final_stats_on_exception(
        self, tmp_path, monkeypatch
    ):
        j = WorkerJournal(tmp_path / "j.db", clock=FakeClock())
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        final_stats_seen = threading.Event()
        posted_stats: list[dict] = []

        def _spy_post_stats(stats_url, payload, **kwargs):
            posted_stats.append(payload)
            if payload.get("is_final") is True:
                final_stats_seen.set()
            return True

        yaml_skip = _MINIMAL_YAML.replace(
            "  path: /tmp/in\n",
            "  path: /tmp/in\n  skip_processed: true\n",
        )

        try:
            app = create_worker_app(
                worker_id="w0", manager_url="", journal=j
            )
            client = TestClient(app)
            tok = _mint(app, attempt_id="a-m18", run_id="r-m18")

            with (
                patch("tram.agent.server._post_stats", side_effect=_spy_post_stats),
                patch(
                    "tram.pipeline.executor.PipelineExecutor.batch_run",
                    side_effect=RuntimeError("connector exploded"),
                ),
            ):
                resp = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": yaml_skip,
                    "run_id": "r-m18",
                    "schedule_type": "batch",
                    "authorization": tok,
                    "callback_url": "http://manager/api/internal/run-complete",
                })
                assert resp.status_code == 202
                assert final_stats_seen.wait(timeout=3.0)

            # Wait briefly for completion commit in journal.
            deadline = time.monotonic() + 3.0
            row = None
            while time.monotonic() < deadline:
                due = j.fetch_due_outbox(limit=10)
                if due:
                    row = due[0]
                    break
                time.sleep(0.02)
            assert row is not None
            payload = json.loads(row.payload_json)
            assert payload["status"] == "error"
            assert any("skip_processed" in e for e in payload["errors"])
            assert any("connector exploded" in e for e in payload["errors"])
        finally:
            j.close()

    def test_errors_last_window_retained_on_post_stats_failure_and_cleared_on_success(self):
        state = WorkerState("w0", "http://manager")
        stats = PipelineStats("r1", "p1", "stream")
        stats.increment(errors=["transient error 1"])
        state.add(
            ActiveRun(
                pipeline_name="p1",
                run_id="r1",
                schedule_type="stream",
                started_at="2026-06-01T00:00:00+00:00",
                started_at_dt=datetime.now(UTC),
                stats_url="http://manager/api/internal/pipeline-stats",
                stop_event=threading.Event(),
                stats=stats,
            )
        )

        # Failed post: errors_last_window MUST NOT be cleared.
        with patch("tram.agent.server._post_stats", return_value=False):
            _emit_stats_once(state)
        assert list(stats.errors_last_window) == ["transient error 1"]

        # Subsequent successful post: errors_last_window IS cleared.
        with patch("tram.agent.server._post_stats", return_value=True):
            _emit_stats_once(state)
        assert list(stats.errors_last_window) == []


# ── M19: Handshake secret overlap expiry & asset sync/pruning ──────────────


class TestM19HandshakeOverlapAndAssets:
    def test_previous_handshake_secret_expires_after_overlap_window(
        self, tmp_path, monkeypatch
    ):
        j = WorkerJournal(tmp_path / "j.db", clock=FakeClock())
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", "initial-secret")
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)

            # Rotate secret via handshake -> "initial-secret" becomes previous.
            r1 = client.post("/agent/handshake", json={"manager_id": "m1"})
            assert r1.status_code == 200

            # Force previous-secret overlap expiry into the past.
            app.state.auth_secret_previous_until = time.monotonic() - 1.0

            # Token signed with expired previous secret must be rejected (401).
            tok_old = _mint(
                app, attempt_id="a-old", run_id="r-old", secret="initial-secret"
            )
            resp = client.post("/agent/run", json={
                "pipeline_name": "test-pipe",
                "yaml_text": _MINIMAL_YAML,
                "run_id": "r-old",
                "schedule_type": "batch",
                "authorization": tok_old,
            })
            assert resp.status_code == 401
        finally:
            j.close()

    @respx.mock
    def test_schema_pruning_removes_deleted_files_and_empty_dirs(self, tmp_path):
        schema_dir = tmp_path / "schemas"
        (schema_dir / "old_vendor").mkdir(parents=True)
        (schema_dir / "old_vendor" / "deleted.proto").write_bytes(b"old")
        (schema_dir / "keep.proto").write_bytes(b"keep-v1")

        respx.get("http://manager/api/schemas").mock(
            return_value=httpx.Response(200, json=[{"path": "keep.proto"}])
        )
        respx.get("http://manager/api/schemas/keep.proto").mock(
            return_value=httpx.Response(200, content=b"keep-v2")
        )

        cfg = SimpleNamespace(source=None, sinks=[])
        sync_assets(cfg, "http://manager", data_dir=str(tmp_path))

        assert (schema_dir / "keep.proto").read_bytes() == b"keep-v2"
        assert not (schema_dir / "old_vendor" / "deleted.proto").exists()
        assert not (schema_dir / "old_vendor").exists()

    @respx.mock
    def test_transitive_mib_imports_and_custom_mib_pruning(self, tmp_path):
        mib_dir = tmp_path / "mibs"
        mib_dir.mkdir(parents=True)
        (mib_dir / "STALE-MIB.py").write_bytes(b"# stale")
        (mib_dir / "STALE-MIB.json").write_bytes(b"{}")

        respx.get("http://manager/api/schemas").mock(
            return_value=httpx.Response(200, json=[])
        )
        # Manager advertises TOP-MIB and BASE-MIB (STALE-MIB was deleted).
        respx.get("http://manager/api/mibs").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"name": "TOP-MIB", "compiled_available": True},
                    {"name": "BASE-MIB", "compiled_available": True},
                ],
            )
        )
        top_py = b'mibBuilder.importSymbols("BASE-MIB", "baseNode")\n'
        base_py = b'mibBuilder.importSymbols("TOP-MIB", "cycleRef")\n'  # cycle test
        top_json = json.dumps({
            "module": "TOP-MIB",
            "objects": {},
            "imports": {"BASE-MIB": ["baseNode"]},
        }).encode()
        base_json = json.dumps({
            "module": "BASE-MIB",
            "objects": {},
            "imports": {"TOP-MIB": ["cycleRef"]},
        }).encode()

        respx.get("http://manager/api/mibs/TOP-MIB", params={"format": "py"}).mock(
            return_value=httpx.Response(200, content=top_py)
        )
        respx.get("http://manager/api/mibs/TOP-MIB", params={"format": "json"}).mock(
            return_value=httpx.Response(200, content=top_json)
        )
        respx.get("http://manager/api/mibs/BASE-MIB", params={"format": "py"}).mock(
            return_value=httpx.Response(200, content=base_py)
        )
        respx.get("http://manager/api/mibs/BASE-MIB", params={"format": "json"}).mock(
            return_value=httpx.Response(200, content=base_json)
        )

        cfg = SimpleNamespace(
            source=SimpleNamespace(mib_modules=["TOP-MIB"]),
            sinks=[],
        )
        sync_assets(cfg, "http://manager", data_dir=str(tmp_path))

        assert (mib_dir / "TOP-MIB.py").is_file()
        assert (mib_dir / "TOP-MIB.json").is_file()
        assert (mib_dir / "BASE-MIB.py").is_file()
        assert (mib_dir / "BASE-MIB.json").is_file()
        assert not (mib_dir / "STALE-MIB.py").exists()
        assert not (mib_dir / "STALE-MIB.json").exists()


class TestM13DrainTimeoutEnvRegression:
    def test_sigterm_respects_tram_drain_timeout_s_env(self, monkeypatch):
        """M13 regression: daemon SIGTERM reads TRAM_DRAIN_TIMEOUT_S via drain_timeout_s()."""
        monkeypatch.setenv("TRAM_DRAIN_TIMEOUT_S", "12")
        recorded_deadlines: list[tuple[float, float]] = []

        worker_state = WorkerState("w1", "")
        orig_begin_drain = worker_state.begin_drain

        def _spy_begin_drain(deadline):
            recorded_deadlines.append((time.monotonic(), deadline))
            return orig_begin_drain(deadline)

        worker_state.begin_drain = _spy_begin_drain  # type: ignore[method-assign]

        fake_agent_app = MagicMock()
        fake_agent_app.state = SimpleNamespace(worker=worker_state)
        fake_ingress_app = MagicMock()

        agent_exit_event = threading.Event()
        ingress_exit_event = threading.Event()
        installed_handlers: dict[int, object] = {}

        class _FakeServer:
            def __init__(self, exit_ev: threading.Event):
                self._exit_ev = exit_ev
                self._should_exit = False

            @property
            def should_exit(self) -> bool:
                return self._should_exit

            @should_exit.setter
            def should_exit(self, val: bool) -> None:
                if val:
                    self._exit_ev.set()
                self._should_exit = val

            def run(self) -> None:
                self._exit_ev.wait(timeout=5.0)

        servers = iter([_FakeServer(agent_exit_event), _FakeServer(ingress_exit_event)])

        def _capture_signal(signum, handler):
            installed_handlers[signum] = handler
            return signal.SIG_DFL

        def _fire_sigterm():
            deadline = time.monotonic() + 2.0
            while signal.SIGTERM not in installed_handlers and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)
            handler = installed_handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)

        threading.Thread(target=_fire_sigterm, daemon=True).start()

        config = SimpleNamespace(
            tram_mode="worker",
            host="127.0.0.1",
            port=8765,
            worker_port=8766,
            worker_ingress_port=8767,
            node_id="w1",
            manager_url="",
            stats_interval=30,
            api_key="",
            tls_certfile="",
            tls_keyfile="",
            otel_endpoint="",
            otel_service="",
            log_level="INFO",
            log_format="text",
            shutdown_timeout=99,  # Must NOT be used when TRAM_DRAIN_TIMEOUT_S=12
        )

        with (
            patch("tram.daemon.server.setup_logging"),
            patch("uvicorn.Config", side_effect=lambda app, **kw: SimpleNamespace(app=app, kwargs=kw)),
            patch("uvicorn.Server", side_effect=lambda cfg: next(servers)),
            patch("tram.agent.server.create_worker_app", return_value=fake_agent_app),
            patch("tram.agent.server.create_worker_ingress_app", return_value=fake_ingress_app),
            patch("signal.signal", side_effect=_capture_signal),
            patch("signal.getsignal", return_value=signal.SIG_DFL),
        ):
            serve(config)

        assert len(recorded_deadlines) == 1
        now_t, dl = recorded_deadlines[0]
        delta = dl - now_t
        assert 10.0 <= delta <= 14.0, f"expected ~12s from TRAM_DRAIN_TIMEOUT_S, got {delta}"
