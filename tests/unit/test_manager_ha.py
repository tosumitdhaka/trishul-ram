"""Unit tests for v1.11.1 Wave 2: DB-backed Manager HA leader election (#68)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.agent.reconciler import BatchReconciler, PlacementReconciler
from tram.agent.stats_store import StatsStore
from tram.api.routers.health import router as health_router
from tram.core.config import AppConfig
from tram.core.exceptions import StaleLeaderError
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController


def _make_db(tmp_path) -> TramDB:
    return TramDB(url=f"sqlite:///{tmp_path / 'ha.db'}", node_id="mgr-a")


def _make_pipeline_yaml(name: str = "ha-pipe") -> str:
    return f"""
name: {name}
enabled: true
schedule:
  type: interval
  interval_seconds: 60
source:
  type: local
  path: /tmp/in
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""


class TestManagerLeaseDB:
    def test_acquire_and_renew_lease(self, tmp_path):
        db = _make_db(tmp_path)
        t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)

        res1 = db.try_acquire_or_renew_lease("cluster-1", "mgr-a", ttl_seconds=15, now=t0)
        assert res1["acquired"] is True
        assert res1["holder_id"] == "mgr-a"
        assert res1["fencing_epoch"] == 1

        # Second manager cannot acquire while lease is active
        res2 = db.try_acquire_or_renew_lease(
            "cluster-1", "mgr-b", ttl_seconds=15, now=t0 + timedelta(seconds=5)
        )
        assert res2["acquired"] is False
        assert res2["holder_id"] == "mgr-a"
        assert res2["fencing_epoch"] == 1

        # Same holder renews without bumping fencing_epoch
        res3 = db.try_acquire_or_renew_lease(
            "cluster-1", "mgr-a", ttl_seconds=15, now=t0 + timedelta(seconds=10)
        )
        assert res3["acquired"] is True
        assert res3["holder_id"] == "mgr-a"
        assert res3["fencing_epoch"] == 1

    def test_lease_expiration_failover_increments_fencing_epoch(self, tmp_path):
        db = _make_db(tmp_path)
        t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)

        res1 = db.try_acquire_or_renew_lease("cluster-1", "mgr-a", ttl_seconds=10, now=t0)
        assert res1["acquired"] is True
        assert res1["fencing_epoch"] == 1

        # After TTL expires, mgr-b takes over and fencing_epoch increments to 2
        t_expired = t0 + timedelta(seconds=11)
        res2 = db.try_acquire_or_renew_lease("cluster-1", "mgr-b", ttl_seconds=10, now=t_expired)
        assert res2["acquired"] is True
        assert res2["holder_id"] == "mgr-b"
        assert res2["fencing_epoch"] == 2

        # Old leader's fencing_epoch=1 is now rejected
        assert db.validate_fencing_epoch("cluster-1", "mgr-a", 1, now=t_expired) is False
        assert db.validate_fencing_epoch("cluster-1", "mgr-b", 2, now=t_expired) is True

    def test_release_lease_preserves_monotonic_fencing_epoch(self, tmp_path):
        db = _make_db(tmp_path)
        t0 = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)

        res1 = db.try_acquire_or_renew_lease("cluster-1", "mgr-a", ttl_seconds=30, now=t0)
        assert res1["fencing_epoch"] == 1

        released = db.release_lease("cluster-1", "mgr-a", now=t0 + timedelta(seconds=1))
        assert released is True

        # mgr-b acquires immediately with epoch 2
        res2 = db.try_acquire_or_renew_lease(
            "cluster-1", "mgr-b", ttl_seconds=30, now=t0 + timedelta(seconds=1)
        )
        assert res2["acquired"] is True
        assert res2["holder_id"] == "mgr-b"
        assert res2["fencing_epoch"] == 2


class TestControllerHA:
    def test_active_standby_election_and_failover(self, tmp_path):
        db = _make_db(tmp_path)
        db.save_pipeline("ha-pipe", _make_pipeline_yaml("ha-pipe"), source="api")

        ctrl_a = PipelineController(
            db=db,
            node_id="mgr-a",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )
        ctrl_b = PipelineController(
            db=db,
            node_id="mgr-b",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )

        try:
            ctrl_a.start()
            ctrl_b.start()

            assert ctrl_a.is_leader is True
            assert ctrl_a.fencing_epoch == 1
            assert ctrl_b.is_leader is False
            assert ctrl_b.get_ha_status()["leader_id"] == "mgr-a"
            # Standby still hydrates pipeline metadata
            assert ctrl_b.manager.exists("ha-pipe")

            # Standby rejects leader mutations
            with pytest.raises(StaleLeaderError):
                ctrl_b.assert_leader()
            with pytest.raises(StaleLeaderError):
                ctrl_b.trigger_run("ha-pipe")

            # Stop mgr-a -> releases lease; mgr-b promotes on next step
            ctrl_a.stop(timeout=2)
            assert ctrl_b._ha_step() is True
            assert ctrl_b.is_leader is True
            assert ctrl_b.fencing_epoch == 2
        finally:
            ctrl_a.stop(timeout=1)
            ctrl_b.stop(timeout=1)

    def test_stale_fencing_epoch_demotes_and_rejects(self, tmp_path):
        db = _make_db(tmp_path)
        ctrl_a = PipelineController(
            db=db,
            node_id="mgr-a",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )
        try:
            ctrl_a.start()
            assert ctrl_a.is_leader is True
            assert ctrl_a.assert_leader(expected_epoch=1) == 1

            # Wrong expected epoch rejected
            with pytest.raises(StaleLeaderError):
                ctrl_a.assert_leader(expected_epoch=0)

            # Simulate split-brain: another manager takes over after expiry
            future = datetime.now(UTC) + timedelta(seconds=30)
            db.try_acquire_or_renew_lease("prod", "mgr-b", ttl_seconds=30, now=future)

            with pytest.raises(StaleLeaderError):
                ctrl_a.assert_leader()
            assert ctrl_a.is_leader is False
        finally:
            ctrl_a.stop(timeout=1)

    def test_reconcilers_skip_when_standby(self, tmp_path):
        db = _make_db(tmp_path)
        ctrl = MagicMock()
        ctrl.is_leader = False
        wp = MagicMock()
        stats = StatsStore(interval=30)

        pr = PlacementReconciler(controller=ctrl, worker_pool=wp, stats_store=stats, db=db)
        br = BatchReconciler(controller=ctrl, worker_pool=wp, interval=5)

        pr.run_once()
        br.run_once()
        wp.live_streams.assert_not_called()
        ctrl.get_active_broadcast_placements.assert_not_called()


class TestStandbyHealthReadinessAndClusterTelemetry:
    def _make_manager_app(self, ctrl: PipelineController, db: TramDB) -> FastAPI:
        app = FastAPI()
        app.include_router(health_router)
        cfg = replace(AppConfig.from_env(), tram_mode="manager", node_id=ctrl._node_id)
        app.state.config = cfg
        app.state.controller = ctrl
        app.state.scheduler = ctrl
        app.state.manager = ctrl.manager
        app.state.db = db
        wp = MagicMock()
        wp.healthy_workers.return_value = ["http://w1:8766"]
        wp._workers = [MagicMock()]
        wp.status.return_value = [{"url": "http://w1:8766", "active_runs": 0}]
        app.state.worker_pool = wp
        app.state.stats_store = StatsStore(interval=30)
        return app

    def test_health_ready_and_cluster_nodes_surface_leader_and_standby(self, tmp_path):
        db = _make_db(tmp_path)
        ctrl_a = PipelineController(
            db=db,
            node_id="mgr-a",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )
        ctrl_b = PipelineController(
            db=db,
            node_id="mgr-b",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )

        try:
            ctrl_a.start()
            ctrl_b.start()

            client_a = TestClient(self._make_manager_app(ctrl_a, db))
            client_b = TestClient(self._make_manager_app(ctrl_b, db))

            # Leader telemetry
            h_a = client_a.get("/api/health").json()
            assert h_a == {
                "status": "ok",
                "role": "leader",
                "leader_id": "mgr-a",
                "fencing_epoch": 1,
            }
            r_a = client_a.get("/api/ready")
            assert r_a.status_code == 200
            assert r_a.json()["role"] == "leader"
            assert r_a.json()["scheduler"] == "running"

            c_a = client_a.get("/api/cluster/nodes").json()
            assert c_a["role"] == "leader"
            assert c_a["leader_id"] == "mgr-a"
            assert c_a["fencing_epoch"] == 1

            # Standby telemetry: liveness 200 AND readiness 200 (warm standby)
            h_b = client_b.get("/api/health").json()
            assert h_b == {
                "status": "ok",
                "role": "standby",
                "leader_id": "mgr-a",
                "fencing_epoch": 1,
            }
            r_b = client_b.get("/api/ready")
            assert r_b.status_code == 200
            assert r_b.json()["status"] == "ready"
            assert r_b.json()["scheduler"] == "standby"
            assert r_b.json()["role"] == "standby"
            assert r_b.json()["leader_id"] == "mgr-a"

            c_b = client_b.get("/api/cluster/nodes").json()
            assert c_b["role"] == "standby"
            assert c_b["leader_id"] == "mgr-a"
            assert c_b["fencing_epoch"] == 1
        finally:
            ctrl_a.stop(timeout=1)
            ctrl_b.stop(timeout=1)
