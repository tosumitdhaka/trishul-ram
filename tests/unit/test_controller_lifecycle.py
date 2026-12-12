"""Phase 3 regression tests: K8s Service/Endpoints cleanup & selector patch,
stop/start concurrency & active worker batch stop, M14 transform-state & checkpoint
fencing, M16 atomic rollback, M17 non-blocking internal routes, and M18 late stats guard.

Covers findings: M6, M10, M14 (manager), M16, M17, M18 (manager).
"""

from __future__ import annotations

import inspect
import threading
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from tram.agent.stats_store import StatsStore
from tram.agent.worker_pool import DISPATCH_ACCEPTED, DispatchOutcome
from tram.api.routers import internal as internal_mod
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController, _ActiveBatchRun
from tram.pipeline.k8s_service_manager import KubernetesServiceManager
from tram.pipeline.loader import load_pipeline_from_yaml

_HTTP_STREAM_YAML = """\
name: svc-stream
schedule:
  type: stream
source:
  type: webhook
  path: /ingest
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
kubernetes:
  enabled: true
  service_type: NodePort
  node_port: 30042
"""

_BATCH_YAML_V1 = """\
name: rb-pipe
schedule:
  type: manual
source:
  type: local
  path: /tmp/v1
  file_pattern: "*.json"
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""

_BATCH_YAML_V2 = """\
name: rb-pipe
schedule:
  type: manual
source:
  type: local
  path: /tmp/v2
  file_pattern: "*.json"
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""


class TestM6KubernetesServiceCleanupAndSelectorPatch:
    """M6: K8s Service/Endpoints cleaned up on stop/delete and selector drift cleared."""

    def test_stop_and_delete_deactivate_kubernetes_service(self):
        k8s = MagicMock()
        ctrl = PipelineController(kubernetes_service_manager=k8s)
        cfg = load_pipeline_from_yaml(_HTTP_STREAM_YAML)
        ctrl.manager.register(cfg, yaml_text=_HTTP_STREAM_YAML)

        ctrl.stop_pipeline("svc-stream")
        assert k8s.delete_service.call_count == 1

        ctrl.delete("svc-stream")
        assert k8s.delete_service.call_count == 2

    def test_ensure_service_clears_selector_on_patch_and_deletes_empty_endpoints(self):
        api = MagicMock()
        # Service already exists -> patch branch.
        api.read_namespaced_service.return_value = MagicMock()
        mgr = KubernetesServiceManager(
            namespace="default",
            mode="manager",
            node_id="mgr-0",
            standalone_port=8765,
            worker_ingress_port=8767,
            api=api,
        )
        cfg = load_pipeline_from_yaml(_HTTP_STREAM_YAML)

        # Manual endpoints mode with empty dispatched_worker_ids -> selector=None & delete endpoints.
        mgr.ensure_service(cfg, dispatched_worker_ids=[])

        patch_body = api.patch_namespaced_service.call_args.kwargs["body"]
        assert "selector" in patch_body["spec"]
        assert patch_body["spec"]["selector"] is None
        api.delete_namespaced_endpoints.assert_called_once()

    def test_update_and_rollback_deactivate_old_k8s_service_on_disable_removal_and_rename(
        self, tmp_path
    ):
        """M6: update() and rollback() call delete_service(old_config) on rename, disable, and removal."""
        db = TramDB(f"sqlite:///{tmp_path / 'm6_k8s.db'}")
        k8s = MagicMock()
        wp = MagicMock()
        wp.healthy_workers.return_value = ["http://w0:8766"]
        wp.resolve.return_value = ["http://w0:8766"]
        from tram.agent.worker_pool import BroadcastResult

        wp.multi_dispatch.return_value = BroadcastResult(
            placement_group_id="pg-m6",
            accepted=["http://w0:8766"],
            run_ids=["pg-m6-w0-r0"],
            rejected=[],
            status="running",
            slots=[{
                "worker_index": 0,
                "worker_url": "http://w0:8766",
                "worker_id": "w0",
                "run_id_prefix": "pg-m6-w0",
                "current_run_id": "pg-m6-w0-r0",
                "status": "running",
                "restart_count": 0,
            }],
        )
        wp.stop_pipeline_runs.return_value = 1

        ctrl = PipelineController(db=db, worker_pool=wp, kubernetes_service_manager=k8s)

        yaml_v1 = """\
name: svc-rename
schedule:
  type: stream
source:
  type: webhook
  path: /ingest
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
kubernetes:
  enabled: true
  service_name: svc-alpha
  service_type: NodePort
"""
        yaml_v2_renamed = yaml_v1.replace("service_name: svc-alpha", "service_name: svc-beta")
        yaml_v3_disabled = yaml_v2_renamed.replace("enabled: true", "enabled: false")
        yaml_v4_removed = """\
name: svc-rename
schedule:
  type: stream
source:
  type: webhook
  path: /ingest
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""
        ctrl.register(load_pipeline_from_yaml(yaml_v1), yaml_text=yaml_v1)
        ctrl.manager.set_status("svc-rename", "running")
        k8s.reset_mock()

        # 1. Rename service_name: svc-alpha -> svc-beta must delete old service (svc-alpha).
        ctrl.update("svc-rename", yaml_v2_renamed)
        deleted_names = [
            call.args[0].kubernetes.service_name
            for call in k8s.delete_service.call_args_list
        ]
        assert deleted_names == ["svc-alpha"]
        k8s.reset_mock()

        # 2. Disable kubernetes (enabled: false) must delete svc-beta.
        ctrl.manager.set_status("svc-rename", "running")
        ctrl.update("svc-rename", yaml_v3_disabled)
        deleted_names = [
            call.args[0].kubernetes.service_name
            for call in k8s.delete_service.call_args_list
        ]
        assert deleted_names == ["svc-beta"]
        k8s.reset_mock()

        # 3. Re-enable with svc-beta, then remove kubernetes block completely -> deletes svc-beta.
        ctrl.manager.set_status("svc-rename", "running")
        ctrl.update("svc-rename", yaml_v2_renamed)
        k8s.reset_mock()
        ctrl.manager.set_status("svc-rename", "running")
        ctrl.update("svc-rename", yaml_v4_removed)
        deleted_names = [
            call.args[0].kubernetes.service_name
            for call in k8s.delete_service.call_args_list
        ]
        assert deleted_names == ["svc-beta"]
        k8s.reset_mock()

        # 4. Rollback from active svc-beta back to v1 (svc-alpha) must delete svc-beta.
        ctrl.manager.set_status("svc-rename", "running")
        ctrl.update("svc-rename", yaml_v2_renamed)
        k8s.reset_mock()
        ctrl.manager.set_status("svc-rename", "running")
        ctrl.rollback("svc-rename", 1)
        deleted_names = [
            call.args[0].kubernetes.service_name
            for call in k8s.delete_service.call_args_list
        ]
        assert deleted_names == ["svc-beta"]


class TestM10StopStartRaceAndBatchWorkerStop:
    """M10: stop/start race issues compensating stop; active worker batch runs stopped."""

    def test_concurrent_stop_during_start_stream_triggers_compensating_stop(self):
        wp = MagicMock()
        ctrl = PipelineController(worker_pool=wp, single_stream_placements=False)
        cfg = load_pipeline_from_yaml("""\
name: race-stream
schedule:
  type: stream
source:
  type: kafka
  topic: t
  brokers: [localhost:9092]
  group_id: g
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
""")
        ctrl.manager.register(cfg, yaml_text="name: race-stream")

        entered = threading.Event()
        release = threading.Event()

        def _slow_dispatch(**kwargs):
            entered.set()
            release.wait(timeout=5)
            return DispatchOutcome(outcome=DISPATCH_ACCEPTED, worker_url="http://w0:8766")

        wp.dispatch_with_result.side_effect = _slow_dispatch

        t = threading.Thread(target=ctrl._start_stream, args=(cfg,))
        t.start()
        assert entered.wait(timeout=5)

        # Operator calls stop_pipeline while dispatch is in flight.
        ctrl.stop_pipeline("race-stream")
        release.set()
        t.join(timeout=5)

        # Phase 3 CAS must fail and issue compensating stop_run; stream stays stopped.
        assert wp.stop_run.call_count >= 1
        assert "race-stream" not in ctrl._stream_run_ids
        assert ctrl.manager.get("race-stream").status == "stopped"

    def test_stop_and_delete_stop_active_remote_worker_batch_run(self):
        wp = MagicMock()
        ctrl = PipelineController(worker_pool=wp)
        cfg = load_pipeline_from_yaml(_BATCH_YAML_V1)
        ctrl.manager.register(cfg, yaml_text=_BATCH_YAML_V1)
        ctrl._active_batch_runs["rb-pipe"] = _ActiveBatchRun(
            run_id="batch-run-99",
            pipeline_name="rb-pipe",
            worker_url="http://w2:8766",
            schedule_type="manual",
            started_at=datetime.now(UTC),
        )

        ctrl.stop_pipeline("rb-pipe")

        assert "rb-pipe" not in ctrl._active_batch_runs
        wp.stop_run.assert_called_once_with("batch-run-99", "rb-pipe", worker_url="http://w2:8766")


class TestM14TransformStateFencingAndCheckpointErrors:
    """M14: PUT /transform-state generation fence + checkpoint 409 vs 503."""

    def _make_client(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'm14.db'}")
        app = FastAPI()
        app.include_router(internal_mod.router)
        ctrl = MagicMock()
        ctrl.is_leader = True
        app.state.controller = ctrl
        app.state.stats_store = StatsStore(interval=10)
        app.state.db = db
        app.state.stateful_transforms = True
        return TestClient(app), db

    def test_put_transform_state_fences_stale_generation_and_allows_legacy(self, tmp_path):
        client, _ = self._make_client(tmp_path)

        # Write gen=2 succeeds.
        r1 = client.put(
            "/api/internal/transform-state/pipe-f",
            json={"state": {"k": "v2"}, "generation": 2},
        )
        assert r1.status_code == 200

        # Stale gen=1 rejected with 409 Conflict.
        r2 = client.put(
            "/api/internal/transform-state/pipe-f",
            json={"state": {"k": "stale"}, "generation": 1},
        )
        assert r2.status_code == 409

        # Forward gen=3 succeeds.
        r3 = client.put(
            "/api/internal/transform-state/pipe-f",
            json={"state": {"k": "v3"}, "generation": 3},
        )
        assert r3.status_code == 200

        # Legacy v1.13 worker omitting generation remains rolling-upgrade compatible.
        r4 = client.put(
            "/api/internal/transform-state/pipe-f",
            json={"state": {"k": "legacy"}},
        )
        assert r4.status_code == 200

    def test_checkpoint_transient_operational_error_returns_503(self, tmp_path):
        client, _ = self._make_client(tmp_path)
        with patch.object(
            internal_mod,
            "_commit_atomic_checkpoint",
            side_effect=OperationalError("stmt", {}, Exception("database is locked")),
        ):
            resp = client.post(
                "/api/internal/checkpoint",
                json={
                    "pipeline_name": "pipe-f",
                    "generation": 1,
                    "attempt_id": "att-1",
                    "run_id": "run-1",
                    "source_unit": "u1",
                    "frontier": {"offset": 10},
                    "frontier_seq": 10,
                    "state": {},
                    "config_sha256": "abc",
                },
            )
        assert resp.status_code == 503
        assert resp.headers.get("Retry-After") == "1"


class TestM16AtomicRollback:
    """M16: controller.rollback() bumps generation, cancels queued runs, clears transform state."""

    def test_rollback_bumps_generation_cancels_queue_and_clears_transform_state(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'm16.db'}")
        wp = MagicMock()
        wp.healthy_workers.return_value = []
        ctrl = PipelineController(db=db, worker_pool=wp, queue_manual_runs=True)

        ctrl.register(load_pipeline_from_yaml(_BATCH_YAML_V1), yaml_text=_BATCH_YAML_V1)
        ctrl.update("rb-pipe", _BATCH_YAML_V2)
        gen_before = ctrl._pipeline_generation("rb-pipe")

        # Seed transform state and a queued manual run prior to rollback.
        db.save_transform_state("rb-pipe", {"count": 42}, "sha-v2", generation=gen_before)
        trig = ctrl.trigger_run("rb-pipe")
        assert trig.disposition == "queued"
        assert len(db.get_active_queued_runs()) == 1

        # Roll back to version 1.
        cfg = ctrl.rollback("rb-pipe", 1)
        assert cfg.source.path == "/tmp/v1"
        assert ctrl._pipeline_generation("rb-pipe") == gen_before + 1
        assert db.get_active_queued_runs() == []
        assert db.load_transform_state("rb-pipe") is None

    def test_rollback_nonexistent_version_leaves_active_state_scheduler_and_alerts_untouched(
        self, tmp_path
    ):
        """M16: failed rollback (missing version) must not tear down placements, jobs, or alerts."""
        db = TramDB(f"sqlite:///{tmp_path / 'm16_safe.db'}")
        wp = MagicMock()
        wp.stop_pipeline_runs.return_value = 0
        wp.stop_run.return_value = False
        ctrl = PipelineController(db=db, worker_pool=wp)
        ctrl.start()
        ctrl._scheduler.pause()
        try:
            interval_yaml = """\
name: rb-safe
schedule:
  type: interval
  interval_seconds: 60
source:
  type: local
  path: /tmp/v1
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""
            ctrl.register(load_pipeline_from_yaml(interval_yaml), yaml_text=interval_yaml)
            ctrl.manager.set_status("rb-safe", "scheduled")
            ctrl._broadcast_placements["pg-safe"] = {
                "placement_group_id": "pg-safe",
                "pipeline_name": "rb-safe",
                "slots": [],
                "status": "running",
            }
            ctrl._active_placement_group["rb-safe"] = "pg-safe"
            ctrl._alert_job_ids["rb-safe"] = ["alert-rb-safe-0"]
            ctrl._scheduler.add_job(
                lambda: None, "interval", seconds=3600, id="alert-rb-safe-0"
            )

            with pytest.raises(KeyError):
                ctrl.rollback("rb-safe", 999)

            assert ctrl.manager.get("rb-safe").status == "scheduled"
            assert ctrl._active_placement_group.get("rb-safe") == "pg-safe"
            assert "pg-safe" in ctrl._broadcast_placements
            assert ctrl._alert_job_ids.get("rb-safe") == ["alert-rb-safe-0"]
            assert ctrl._scheduler.get_job("batch-rb-safe") is not None
            assert ctrl._scheduler.get_job("alert-rb-safe-0") is not None
            wp.stop_pipeline_runs.assert_not_called()
            wp.stop_run.assert_not_called()
        finally:
            ctrl.stop()


class TestM17NonBlockingInternalRoutes:
    """M17: internal routes do not block the asyncio event loop with sync DB I/O."""

    def test_pure_sync_internal_handlers_are_sync_def(self):
        for fn in (
            internal_mod.run_complete,
            internal_mod.pipeline_stats,
            internal_mod.check_processed_files,
            internal_mod.mark_processed_files,
            internal_mod.checkpoint,
            internal_mod.get_transform_state,
        ):
            assert not inspect.iscoroutinefunction(fn), f"{fn.__name__} should be sync def"


class TestM18LateStatsAndDegradationNotes:
    """M18: late non-final stats cannot resurrect finished runs; degradation_notes propagated."""

    def test_late_non_final_stats_ignored_after_run_complete_and_degradation_notes_merged(self):
        app = FastAPI()
        app.include_router(internal_mod.router)
        ctrl = MagicMock()
        ctrl.is_leader = True
        store = StatsStore(interval=10)
        app.state.controller = ctrl
        app.state.stats_store = store
        client = TestClient(app)

        # Complete run with degradation_notes.
        rc = client.post(
            "/api/internal/run-complete",
            json={
                "run_id": "run-m18",
                "pipeline_name": "p1",
                "status": "success",
                "errors": ["err1"],
                "degradation_notes": ["journal_degraded"],
            },
        )
        assert rc.status_code == 200
        passed_errors = ctrl.on_worker_run_complete.call_args.kwargs["errors"]
        assert passed_errors == ["err1", "journal_degraded"]

        # Late non-final stats packet for the finished run must NOT resurrect it in StatsStore.
        st = client.post(
            "/api/internal/pipeline-stats",
            json={
                "worker_id": "w0",
                "pipeline_name": "p1",
                "run_id": "run-m18",
                "schedule_type": "batch",
                "uptime_seconds": 12.0,
                "timestamp": "2026-10-08T16:00:00+00:00",
                "is_final": False,
            },
        )
        assert st.status_code == 200
        assert store.for_pipeline("p1") == []


class TestM14HttpTransformStateStoreGeneration:
    def test_put_includes_generation_and_manager_rejects_stale_with_409(self, tmp_path):
        import json

        import httpx

        from tram.pipeline.state_store import HttpTransformStateStore

        db = TramDB(f"sqlite:///{tmp_path / 'm14_state.db'}")
        app = FastAPI()
        app.include_router(internal_mod.router)
        ctrl = MagicMock()
        ctrl.is_leader = True
        app.state.controller = ctrl
        app.state.stats_store = StatsStore(interval=10)
        app.state.db = db
        app.state.stateful_transforms = True
        client = TestClient(app)

        # Seed active state at generation 5.
        seed = client.put(
            "/api/internal/transform-state/p-m14",
            json={"state": {"k": 1}, "config_sha256": "sha1", "run_id": "run-5", "generation": 5},
        )
        assert seed.status_code == 200

        seen: list[tuple[dict, int]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            resp = client.put(request.url.path, json=payload)
            seen.append((payload, resp.status_code))
            return httpx.Response(resp.status_code, content=resp.content)

        # Stale worker (generation=3 < 5) must send "generation": 3 and receive 409 Conflict.
        stale_store = HttpTransformStateStore(
            "http://manager.test",
            transport=httpx.MockTransport(_handler),
            generation=3,
        )
        stale_store.put("p-m14", {"k": 99}, config_sha256="sha1", run_id="run-3")
        stale_store.close()

        assert len(seen) == 1
        assert seen[0][0]["generation"] == 3
        assert seen[0][1] == 409
        # DB state remains untouched at generation 5.
        assert client.get("/api/internal/transform-state/p-m14").json()["state"] == {"k": 1}

        # Current worker (generation=5) succeeds with 200 and updates state.
        fresh_store = HttpTransformStateStore(
            "http://manager.test",
            transport=httpx.MockTransport(_handler),
            generation=5,
        )
        fresh_store.put("p-m14", {"k": 2}, config_sha256="sha1", run_id="run-5b")
        fresh_store.close()

        assert len(seen) == 2
        assert seen[1][0]["generation"] == 5
        assert seen[1][1] == 200
        assert client.get("/api/internal/transform-state/p-m14").json()["state"] == {"k": 2}
