"""Phase 3 regression tests: HA leadership fencing, demotion cache cleanup,
standby /api/internal/* 503 fencing, DB server-clock leases, and M20 CAS slot adoption.

Covers findings: M1, M2, M20.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.agent.reconciler import BatchReconciler, PlacementReconciler
from tram.agent.stats_store import StatsStore
from tram.api.routers.internal import PipelineStatsPayload
from tram.api.routers.internal import router as internal_router
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController, _ActiveBatchRun
from tram.pipeline.loader import load_pipeline_from_yaml

_STREAM_YAML = """\
name: ha-stream
schedule:
  type: stream
workers:
  count: 1
source:
  type: kafka
  topic: events
  brokers:
    - localhost:9092
  group_id: g1
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/ha-out
"""


class TestM1DemotionAndRePromotion:
    """M1: demotion clears leader-owned caches; re-promotion never resurrects stopped streams."""

    def test_demote_to_standby_clears_all_leader_caches(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'ha.db'}")
        wp = MagicMock()
        ctrl = PipelineController(db=db, worker_pool=wp, ha_enabled=True, node_id="mgr-a")
        ctrl._is_leader = True
        ctrl._broadcast_placements["pg1"] = {"placement_group_id": "pg1", "pipeline_name": "ha-stream", "slots": []}
        ctrl._active_placement_group["ha-stream"] = "pg1"
        ctrl._stream_run_ids["ha-stream"] = ["r1"]
        ctrl._stream_dispatching["ha-stream"] = object()
        ctrl._active_batch_runs["batch-p"] = _ActiveBatchRun(
            run_id="b1",
            pipeline_name="batch-p",
            worker_url="http://w0:8766",
            schedule_type="manual",
            started_at=datetime.now(UTC),
        )
        ctrl._desired_state["ha-stream"] = {"desired_status": "running", "deleted": 0}
        ctrl._alert_job_ids["ha-stream"] = {"alert-1"}

        ctrl._demote_to_standby()

        assert ctrl.is_leader is False
        assert ctrl._broadcast_placements == {}
        assert ctrl._active_placement_group == {}
        assert ctrl._stream_run_ids == {}
        assert ctrl._stream_dispatching == {}
        assert ctrl._active_batch_runs == {}
        assert ctrl._desired_state == {}
        assert ctrl._alert_job_ids == {}

    def test_demote_stop_on_new_leader_repromote_never_resurrects_stream(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'ha2.db'}")
        wp_a = MagicMock()
        wp_a.live_streams.return_value = []
        wp_a.find_pipeline_runs.return_value = []
        wp_b = MagicMock()
        wp_b.live_streams.return_value = []
        wp_b.find_pipeline_runs.return_value = []

        ctrl_a = PipelineController(db=db, worker_pool=wp_a, ha_enabled=True, node_id="mgr-a")
        ctrl_b = PipelineController(db=db, worker_pool=wp_b, ha_enabled=True, node_id="mgr-b")

        # Manager A is initial leader and registers + persists an active placement.
        res_a = db.try_acquire_or_renew_lease(ctrl_a._ha_cluster_key, "mgr-a", ttl_seconds=15)
        acq_a, epoch_a = res_a["acquired"], res_a["fencing_epoch"]
        assert acq_a is True
        ctrl_a._is_leader = True
        ctrl_a._fencing_epoch = epoch_a
        cfg = load_pipeline_from_yaml(_STREAM_YAML)
        ctrl_a.manager.register(cfg, yaml_text=_STREAM_YAML)
        db.save_pipeline("ha-stream", _STREAM_YAML, source="api")
        db.save_broadcast_placement(
            placement_group_id="pg-ha-1",
            pipeline_name="ha-stream",
            slots=[{
                "worker_index": 0,
                "worker_url": "http://w0:8766",
                "worker_id": "w0",
                "run_id_prefix": "pg-ha-1-w0",
                "current_run_id": "pg-ha-1-w0-r0",
                "status": "running",
                "restart_count": 0,
            }],
            target_count=1,
            status="running",
            started_at=datetime.now(UTC),
        )
        ctrl_a._broadcast_placements["pg-ha-1"] = {
            "placement_group_id": "pg-ha-1",
            "pipeline_name": "ha-stream",
            "slots": [],
            "status": "running",
        }
        ctrl_a._active_placement_group["ha-stream"] = "pg-ha-1"

        # Manager A demotes; Manager B acquires lease, becomes leader, and stops the pipeline.
        ctrl_a._demote_to_standby()
        db.release_lease(ctrl_a._ha_cluster_key, "mgr-a")
        res_b = db.try_acquire_or_renew_lease(ctrl_a._ha_cluster_key, "mgr-b", ttl_seconds=15)
        acq_b, epoch_b = res_b["acquired"], res_b["fencing_epoch"]
        assert acq_b is True
        ctrl_b._is_leader = True
        ctrl_b._fencing_epoch = epoch_b
        ctrl_b._boot_load()
        ctrl_b.stop_pipeline("ha-stream")

        # Manager A re-promotes and runs _boot_load(): must NOT resurrect ha-stream.
        ctrl_a._is_leader = True
        ctrl_a._boot_load()

        assert ctrl_a.manager.get("ha-stream").status == "stopped"
        assert "ha-stream" not in ctrl_a._active_placement_group
        assert ctrl_a._broadcast_placements == {}
        wp_a.multi_dispatch.assert_not_called()
        wp_a.dispatch_with_result.assert_not_called()

    def test_db_placement_status_cas_prevents_resurrecting_stopped_placement(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'ha3.db'}")
        db.save_broadcast_placement(
            placement_group_id="pg-cas",
            pipeline_name="ha-stream",
            slots=[],
            target_count=1,
            status="running",
            started_at=datetime.now(UTC),
        )
        # Transitioning to stopped succeeds.
        assert db.update_broadcast_placement_status("pg-cas", "stopped") == 1
        # Trying to flip stopped back to running or reconciling is rejected by CAS (rowcount=0).
        assert db.update_broadcast_placement_status("pg-cas", "running") == 0
        assert db.update_broadcast_placement_status("pg-cas", "reconciling") == 0
        assert db.get_active_broadcast_placements() == []


class TestM2LeadershipFencingAndServerClockLease:
    """M2: reconciler epoch guard, standby /api/internal/* 503, DB server-clock leases."""

    def test_placement_reconciler_skips_when_standby_or_epoch_changes(self):
        ctrl = MagicMock()
        ctrl.is_leader = False
        ctrl.fencing_epoch = 3
        wp = MagicMock()
        db = MagicMock()
        rec = PlacementReconciler(ctrl, wp, StatsStore(interval=10), db, stats_interval=10)

        rec.run_once()
        wp.live_streams.assert_not_called()
        ctrl.get_active_broadcast_placements.assert_not_called()

        # Now simulate epoch change mid-pass: leader at start, epoch bumped before slot work.
        ctrl.is_leader = True
        ctrl.fencing_epoch = 3
        wp.live_streams.return_value = []
        placement = {
            "placement_group_id": "pg1",
            "pipeline_name": "p1",
            "target_count": 1,
            "status": "running",
            "started_at": datetime.now(UTC) - timedelta(seconds=120),
            "slots": [{"worker_index": 0, "worker_url": "http://w0:8766", "status": "running"}],
        }

        def _bump_epoch_on_read():
            ctrl.fencing_epoch = 4
            return [placement]

        ctrl.get_active_broadcast_placements.side_effect = _bump_epoch_on_read
        rec.run_once()
        ctrl.update_placement_slot.assert_not_called()
        ctrl.redispatch_broadcast_slot.assert_not_called()

    def test_batch_reconciler_skips_when_standby(self):
        ctrl = MagicMock()
        ctrl.is_leader = False
        ctrl.fencing_epoch = 1
        wp = MagicMock()
        rec = BatchReconciler(ctrl, wp)
        rec.run_once()
        ctrl.get_active_batch_runs.assert_not_called()
        ctrl.get_queued_runs_to_drain.assert_not_called()

    def test_internal_mutating_routes_return_503_on_standby(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'standby.db'}")
        app = FastAPI()
        app.include_router(internal_router)
        ctrl = MagicMock()
        ctrl.is_leader = False
        app.state.controller = ctrl
        app.state.stats_store = StatsStore(interval=10)
        app.state.db = db
        client = TestClient(app)

        endpoints = [
            ("POST", "/api/internal/run-complete", {
                "run_id": "r1",
                "pipeline_name": "p1",
                "status": "success",
            }),
            ("POST", "/api/internal/pipeline-stats", {
                "worker_id": "w0",
                "pipeline_name": "p1",
                "run_id": "r1",
                "schedule_type": "stream",
                "uptime_seconds": 5.0,
                "timestamp": "2026-10-08T16:00:00+00:00",
            }),
            ("POST", "/api/internal/checkpoint", {
                "pipeline_name": "p1",
                "source_unit": "u1",
                "state": {},
                "config_sha256": "abc",
                "generation": 1,
                "base_revision": 0,
            }),
            ("POST", "/api/internal/processed-files/mark", {
                "pipeline_name": "p1",
                "files": [{"path": "/a", "source_key": "k"}],
            }),
            ("PUT", "/api/internal/transform-state/p1", {
                "state": {"k": 1},
                "generation": 1,
            }),
        ]

        for method, path, body in endpoints:
            resp = client.request(method, path, json=body)
            assert resp.status_code == 503, f"{method} {path} returned {resp.status_code}"
            assert resp.headers.get("Retry-After") == "2"
            assert resp.headers.get("X-Tram-Standby") == "true"

    def test_db_server_clock_lease_acquire_renew_and_contention(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'lease.db'}")
        # Acquire using DB server clock (now=None).
        r1 = db.try_acquire_or_renew_lease("cluster-a", "mgr-1", ttl_seconds=30)
        assert r1["acquired"] is True
        assert r1["holder_id"] == "mgr-1"
        assert r1["fencing_epoch"] == 1

        # Second node cannot steal active lease (DB server clock says unexpired).
        r2 = db.try_acquire_or_renew_lease("cluster-a", "mgr-2", ttl_seconds=30)
        assert r2["acquired"] is False
        assert r2["holder_id"] == "mgr-1"
        assert r2["fencing_epoch"] == 1

        # Same node renews in place without incrementing epoch.
        r3 = db.try_acquire_or_renew_lease("cluster-a", "mgr-1", ttl_seconds=30)
        assert r3["acquired"] is True
        assert r3["fencing_epoch"] == 1

    def test_release_lease_uses_db_server_clock_allowing_immediate_failover(self, tmp_path):
        """M2: release_lease(now=None) uses DB-server-clock SQL so standby takes over immediately."""
        db = TramDB(f"sqlite:///{tmp_path / 'lease_rel.db'}")
        r1 = db.try_acquire_or_renew_lease("cluster-rel", "mgr-a", ttl_seconds=60)
        assert r1["acquired"] is True
        assert r1["fencing_epoch"] == 1

        # Graceful release with now=None expires the row via DB server clock.
        assert db.release_lease("cluster-rel", "mgr-a") is True

        # Standby immediately acquires using DB server clock without waiting for TTL.
        r2 = db.try_acquire_or_renew_lease("cluster-rel", "mgr-b", ttl_seconds=60)
        assert r2["acquired"] is True
        assert r2["holder_id"] == "mgr-b"
        assert r2["fencing_epoch"] == 2


class TestM20NullCurrentRunIdCASAdoption:
    """M20: unassigned slot (current_run_id=None) adopts first active run via CAS."""

    def test_on_pipeline_stats_adopts_unassigned_null_slot_in_db(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'm20.db'}")
        wp = MagicMock()
        ctrl = PipelineController(db=db, worker_pool=wp)
        cfg = load_pipeline_from_yaml(_STREAM_YAML)
        ctrl.manager.register(cfg, yaml_text=_STREAM_YAML)

        slots = [{
            "worker_index": 0,
            "worker_url": "http://w0:8766",
            "worker_id": "w0",
            "run_id_prefix": "pg-m20-w0",
            "current_run_id": None,
            "status": "reconciling",
            "restart_count": 0,
        }]
        db.save_broadcast_placement(
            placement_group_id="pg-m20",
            pipeline_name="ha-stream",
            slots=slots,
            target_count=1,
            status="reconciling",
            started_at=datetime.now(UTC),
        )
        ctrl._broadcast_placements["pg-m20"] = {
            "placement_group_id": "pg-m20",
            "pipeline_name": "ha-stream",
            "slots": [dict(slots[0])],
            "target_count": 1,
            "status": "reconciling",
        }
        ctrl._active_placement_group["ha-stream"] = "pg-m20"

        payload = PipelineStatsPayload(
            worker_id="w0",
            pipeline_name="ha-stream",
            run_id="pg-m20-w0-r0",
            schedule_type="stream",
            uptime_seconds=5.0,
            timestamp=datetime.now(UTC),
        )
        ctrl.on_pipeline_stats(payload)

        assert ctrl._broadcast_placements["pg-m20"]["slots"][0]["current_run_id"] == "pg-m20-w0-r0"
        assert ctrl._broadcast_placements["pg-m20"]["status"] == "running"
        persisted = db.get_active_broadcast_placements()[0]
        assert persisted["slots"][0]["current_run_id"] == "pg-m20-w0-r0"
        assert persisted["status"] == "running"
