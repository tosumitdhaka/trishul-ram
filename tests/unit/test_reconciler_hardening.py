"""Phase 3 regression tests: WorkerPool readiness/drain filtering, multi-slot
anti-collision, queued run workers.list pinning, duplicate live stream cleanup,
and topology drift / count='all' expansion.

Covers findings: M4 (manager), M7, M8, M9, M15.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from tram.agent.reconciler import BatchReconciler, PlacementReconciler
from tram.agent.stats_store import StatsStore
from tram.agent.worker_pool import DISPATCH_ACCEPTED, DispatchOutcome, WorkerPool
from tram.models.pipeline import WorkersConfig
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml

_PINNED_BATCH_YAML = """\
name: pinned-batch
schedule:
  type: manual
workers:
  list:
    - w-pinned
source:
  type: local
  path: /tmp/in
  file_pattern: "*.json"
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""

_ALL_STREAM_YAML = """\
name: all-stream
schedule:
  type: stream
workers:
  count: all
source:
  type: kafka
  topic: events
  brokers:
    - localhost:9092
  group_id: g-all
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""

_COUNT2_STREAM_YAML = """\
name: topo-stream
schedule:
  type: stream
workers:
  count: 2
source:
  type: kafka
  topic: events
  brokers:
    - localhost:9092
  group_id: g-topo
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""


def _mock_client_for_routes(routes: dict[str, tuple[int, dict]]):
    def _get(url, **kwargs):
        if url not in routes:
            raise ConnectionError(f"Unexpected URL {url}")
        code, body = routes[url]
        resp = MagicMock()
        resp.status_code = code
        resp.json.return_value = body
        return resp

    client = MagicMock()
    client.__enter__ = lambda s: client
    client.__exit__ = MagicMock(return_value=False)
    client.get.side_effect = _get
    return client


class TestM4WorkerReadinessAndDrainFiltering:
    """M4: WorkerPool excludes draining, unready, journal-degraded, and clock-wedged workers."""

    def test_draining_and_journal_degraded_workers_excluded_from_dispatch(self):
        pool = WorkerPool(["http://w0:8766", "http://w1:8766", "http://w2:8766"])
        routes = {
            "http://w0:8766/agent/health": (200, {
                "ok": True,
                "ready": True,
                "draining": False,
                "admission_state": "admitting",
                "journal_state": "ok",
                "clock_admitting": True,
                "worker_id": "w0",
                "active_runs": 1,
                "running_pipelines": [],
            }),
            "http://w1:8766/agent/health": (200, {
                "ok": True,
                "ready": False,
                "draining": True,
                "admission_state": "draining",
                "journal_state": "ok",
                "clock_admitting": True,
                "worker_id": "w1",
                "active_runs": 0,
                "running_pipelines": [],
            }),
            "http://w2:8766/agent/health": (200, {
                "ok": True,
                "ready": False,
                "draining": False,
                "admission_state": "admitting",
                "journal_state": "degraded",
                "journal_healthy": False,
                "clock_admitting": True,
                "worker_id": "w2",
                "active_runs": 0,
                "running_pipelines": [],
            }),
        }
        # Pre-seed an in-flight assignment on draining worker w1 to verify it is NOT reaped.
        pool._assignments["inflight-1"] = "http://w1:8766"
        pool._run_pipelines["inflight-1"] = "pipe-a"

        with patch("httpx.Client", return_value=_mock_client_for_routes(routes)):
            pool._poll_all()

        assert pool.healthy_workers() == ["http://w0:8766"]
        assert pool.least_loaded() == "http://w0:8766"
        assert pool.is_worker_healthy("http://w0:8766") is True
        assert pool.is_worker_healthy("http://w1:8766") is False
        assert pool.is_worker_healthy("http://w2:8766") is False
        # In-flight run on draining worker w1 must NOT be reaped.
        assert pool._assignments.get("inflight-1") == "http://w1:8766"

    def test_probes_agent_ready_when_health_omits_readiness_fields(self):
        pool = WorkerPool(["http://w0:8766"])
        routes = {
            "http://w0:8766/agent/health": (200, {
                "ok": True,
                "worker_id": "w0",
                "active_runs": 0,
                "running_pipelines": [],
            }),
            "http://w0:8766/agent/ready": (503, {
                "ready": False,
                "draining": True,
                "admission_state": "draining",
                "journal_healthy": True,
            }),
        }
        with patch("httpx.Client", return_value=_mock_client_for_routes(routes)):
            pool._poll_all()

        assert pool.healthy_workers() == []
        assert pool._health["http://w0:8766"]["draining"] is True
        assert pool._health["http://w0:8766"]["ready"] is False


class TestM7MultiSlotNoCollision:
    """M7: two stale slots in the same pass never collide onto the same replacement worker."""

    def test_two_stale_slots_pick_distinct_replacement_workers(self):
        wp = MagicMock()
        wp.live_streams.return_value = []
        wp.is_worker_healthy.side_effect = lambda u: u in {"http://w2:8766", "http://w3:8766"}
        wp.healthy_workers.return_value = ["http://w2:8766", "http://w3:8766"]
        wp.load_score.return_value = 0.0

        ctrl = MagicMock()
        ctrl.is_leader = True
        ctrl.fencing_epoch = 1
        ctrl.placement_topology_drifted.return_value = False
        ctrl.get_active_broadcast_placements.return_value = [{
            "placement_group_id": "pg-m7",
            "pipeline_name": "p-m7",
            "target_count": 2,
            "status": "running",
            "started_at": datetime.now(UTC) - timedelta(seconds=120),
            "slots": [
                {
                    "worker_index": 0,
                    "worker_url": "http://w0:8766",
                    "worker_id": "w0",
                    "run_id_prefix": "pg-m7-w0",
                    "current_run_id": "pg-m7-w0-r0",
                    "status": "running",
                    "restart_count": 0,
                },
                {
                    "worker_index": 1,
                    "worker_url": "http://w1:8766",
                    "worker_id": "w1",
                    "run_id_prefix": "pg-m7-w1",
                    "current_run_id": "pg-m7-w1-r0",
                    "status": "running",
                    "restart_count": 0,
                },
            ],
        }]
        ctrl.get_unplaced_stream_pipelines.return_value = []
        ctrl.redispatch_broadcast_slot.return_value = True

        rec = PlacementReconciler(ctrl, wp, StatsStore(interval=10), MagicMock(), stats_interval=10)
        rec.run_once()

        assert ctrl.redispatch_broadcast_slot.call_count == 2
        chosen = [
            call.kwargs["replacement_worker_url"]
            for call in ctrl.redispatch_broadcast_slot.call_args_list
        ]
        assert len(set(chosen)) == 2
        assert set(chosen) == {"http://w2:8766", "http://w3:8766"}


class TestM8QueuedRunPinning:
    """M8: queued manual runs preserve workers.list pinning during drain."""

    def test_drain_passes_workers_cfg_to_dispatch_with_result(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'm8.db'}")
        wp = MagicMock()
        wp.healthy_workers.return_value = []
        ctrl = PipelineController(db=db, worker_pool=wp, queue_manual_runs=True)
        cfg = load_pipeline_from_yaml(_PINNED_BATCH_YAML)
        ctrl.manager.register(cfg, yaml_text=_PINNED_BATCH_YAML)
        db.save_pipeline("pinned-batch", _PINNED_BATCH_YAML, source="api")

        # Enqueue a manual run when no workers are healthy.
        trig = ctrl.trigger_run("pinned-batch")
        assert trig.disposition == "queued"

        # Now drain via BatchReconciler and verify workers_cfg is forwarded.
        wp.healthy_workers.return_value = ["http://w-pinned:8766"]
        wp.dispatch_with_result.return_value = DispatchOutcome(
            outcome=DISPATCH_ACCEPTED,
            worker_url="http://w-pinned:8766",
        )
        reconciler = BatchReconciler(ctrl, wp)
        reconciler.run_once()

        assert wp.dispatch_with_result.call_count == 1
        kwargs = wp.dispatch_with_result.call_args.kwargs
        assert isinstance(kwargs.get("workers_cfg"), WorkersConfig)
        assert kwargs["workers_cfg"].worker_ids == ["w-pinned"]


class TestM9DuplicateLiveStreamStop:
    """M9: duplicate live stream runs are stopped on their specific worker_url."""

    def test_boot_adopt_stops_extra_duplicate_live_stream_with_worker_url(self):
        wp = MagicMock()
        wp.find_pipeline_runs.return_value = [
            {
                "run_id": "early-r",
                "worker_url": "http://w0:8766",
                "worker_id": "w0",
                "started_at": "2026-10-01T08:00:00+00:00",
            },
            {
                "run_id": "dup-r",
                "worker_url": "http://w1:8766",
                "worker_id": "w1",
                "started_at": "2026-10-01T09:00:00+00:00",
            },
        ]
        ctrl = PipelineController(worker_pool=wp, single_stream_placements=False)
        cfg = load_pipeline_from_yaml("""\
name: dup-stream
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
        ctrl.manager.register(cfg)

        assert ctrl._adopt_live_stream_if_any(cfg) is True
        assert ctrl._stream_run_ids["dup-stream"] == ["early-r"]
        wp.stop_run.assert_called_once_with("dup-r", "dup-stream", worker_url="http://w1:8766")

    def test_worker_pool_stop_run_uses_explicit_worker_url_when_untracked(self):
        pool = WorkerPool(["http://w1:8766"])
        post_resp = MagicMock()
        post_resp.raise_for_status = MagicMock()
        client = MagicMock()
        client.__enter__ = lambda s: client
        client.__exit__ = MagicMock(return_value=False)
        client.post.return_value = post_resp

        with patch("httpx.Client", return_value=client):
            ok = pool.stop_run("orphan-run", "dup-stream", worker_url="http://w1:8766")

        assert ok is True
        assert client.post.call_args.args[0] == "http://w1:8766/agent/stop"


class TestM15TopologyDriftAndAllWorkersExpansion:
    """M15: topology drift rebuilds placement; count='all' expands on newly joined workers."""

    def test_topology_drift_detected_and_rebuilds_placement(self):
        wp = MagicMock()
        wp.live_streams.return_value = []
        wp.healthy_workers.return_value = ["http://w0:8766", "http://w1:8766"]
        wp.worker_id_for_url.side_effect = lambda u: "w0" if "w0" in u else "w1"
        dispatch_res = MagicMock()
        dispatch_res.accepted = ["http://w0:8766", "http://w1:8766"]
        dispatch_res.rejected = []
        dispatch_res.status = "running"
        dispatch_res.run_ids = ["new-w0-r0", "new-w1-r0"]
        dispatch_res.slots = [
            {
                "worker_index": 0,
                "worker_url": "http://w0:8766",
                "worker_id": "w0",
                "run_id_prefix": "new-w0",
                "current_run_id": "new-w0-r0",
                "status": "running",
            },
            {
                "worker_index": 1,
                "worker_url": "http://w1:8766",
                "worker_id": "w1",
                "run_id_prefix": "new-w1",
                "current_run_id": "new-w1-r0",
                "status": "running",
            },
        ]
        wp.multi_dispatch.return_value = dispatch_res

        ctrl = PipelineController(worker_pool=wp)
        cfg = load_pipeline_from_yaml(_COUNT2_STREAM_YAML)
        ctrl.manager.register(cfg, yaml_text=_COUNT2_STREAM_YAML)
        # Old placement only had target_count=1 (topology drifted to count=2).
        ctrl._broadcast_placements["pg-old"] = {
            "placement_group_id": "pg-old",
            "pipeline_name": "topo-stream",
            "target_count": 1,
            "status": "running",
            "started_at": datetime.now(UTC) - timedelta(seconds=60),
            "slots": [{
                "worker_index": 0,
                "worker_url": "http://w0:8766",
                "worker_id": "w0",
                "run_id_prefix": "pg-old-w0",
                "current_run_id": "pg-old-w0-r0",
                "status": "running",
                "restart_count": 0,
            }],
        }
        ctrl._active_placement_group["topo-stream"] = "pg-old"

        assert ctrl.placement_topology_drifted(ctrl._broadcast_placements["pg-old"]) is True
        rec = PlacementReconciler(ctrl, wp, StatsStore(interval=10), None, stats_interval=10)
        rec.run_once()

        wp.stop_pipeline_runs.assert_called_once_with("topo-stream")
        wp.multi_dispatch.assert_called_once()
        new_pg_id = ctrl._active_placement_group["topo-stream"]
        assert new_pg_id != "pg-old"
        assert len(ctrl._broadcast_placements[new_pg_id]["slots"]) == 2

    def test_all_workers_placement_expands_when_new_worker_joins(self):
        wp = MagicMock()
        wp.is_worker_healthy.return_value = True
        wp.healthy_workers.return_value = ["http://w0:8766", "http://w1:8766", "http://w2:8766"]
        wp.dispatch_to_worker.return_value = True
        wp.worker_id_for_url.side_effect = lambda u: u.split("//")[1].split(":")[0]
        wp.live_streams.return_value = [
            {"worker_url": "http://w0:8766", "worker_id": "w0", "pipeline_name": "all-stream", "run_id": "pg-all-w0-r0"},
            {"worker_url": "http://w1:8766", "worker_id": "w1", "pipeline_name": "all-stream", "run_id": "pg-all-w1-r0"},
        ]

        ctrl = PipelineController(worker_pool=wp)
        cfg = load_pipeline_from_yaml(_ALL_STREAM_YAML)
        ctrl.manager.register(cfg, yaml_text=_ALL_STREAM_YAML)
        ctrl._broadcast_placements["pg-all"] = {
            "placement_group_id": "pg-all",
            "pipeline_name": "all-stream",
            "target_count": "all",
            "status": "running",
            "started_at": datetime.now(UTC) - timedelta(seconds=60),
            "slots": [
                {
                    "worker_index": 0,
                    "worker_url": "http://w0:8766",
                    "worker_id": "w0",
                    "run_id_prefix": "pg-all-w0",
                    "current_run_id": "pg-all-w0-r0",
                    "status": "running",
                    "restart_count": 0,
                },
                {
                    "worker_index": 1,
                    "worker_url": "http://w1:8766",
                    "worker_id": "w1",
                    "run_id_prefix": "pg-all-w1",
                    "current_run_id": "pg-all-w1-r0",
                    "status": "running",
                    "restart_count": 0,
                },
            ],
        }
        ctrl._active_placement_group["all-stream"] = "pg-all"

        rec = PlacementReconciler(ctrl, wp, StatsStore(interval=10), None, stats_interval=10)
        rec.run_once()

        # Worker w2 joined -> slot 2 dispatched onto http://w2:8766.
        assert wp.dispatch_to_worker.call_count == 1
        assert wp.dispatch_to_worker.call_args.kwargs["worker_url"] == "http://w2:8766"
        slots = ctrl._broadcast_placements["pg-all"]["slots"]
        assert len(slots) == 3
        assert slots[2]["worker_url"] == "http://w2:8766"
        assert slots[2]["worker_id"] == "w2"
