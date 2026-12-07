"""Wave 1 PR 1.2 tests: lock-free controller HTTP I/O, slot capacity, WAL & transform state."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tram.agent.server import create_worker_app
from tram.agent.worker_pool import BroadcastResult
from tram.core.context import RunResult, RunStatus
from tram.persistence.db import TramDB, TransformStateBudgetExceeded
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.pipeline.manager import PipelineManager

_STREAM_YAML = """
name: {name}
schedule:
  type: stream
source:
  type: webhook
  path: /hook-{name}
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""

_BATCH_YAML = """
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


def _make_worker_pool_mock() -> MagicMock:
    pool = MagicMock()
    pool.healthy_workers.return_value = ["http://w0:8766"]
    pool._workers = ["http://w0:8766"]
    pool.worker_id_for_url.return_value = "w0"
    pool.url_for_worker_id.return_value = "http://w0:8766"
    pool.live_streams.return_value = {}
    return pool


class TestControllerLockFreeHTTP:
    def test_start_and_stop_stream_release_lock_during_worker_pool_io(self):
        pool = _make_worker_pool_mock()
        in_dispatch = threading.Event()
        allow_dispatch = threading.Event()
        in_stop = threading.Event()
        allow_stop = threading.Event()

        def slow_multi_dispatch(**kwargs):
            in_dispatch.set()
            assert allow_dispatch.wait(timeout=5)
            return BroadcastResult(
                placement_group_id=kwargs["placement_group_id"],
                accepted=["http://w0:8766"],
                run_ids=["run-1"],
                rejected=[],
                status="running",
                slots=[
                    {
                        "worker_index": 0,
                        "worker_url": "http://w0:8766",
                        "worker_id": "w0",
                        "current_run_id": "run-1",
                        "run_id_prefix": "run-1",
                        "status": "running",
                    }
                ],
            )

        def slow_stop_run(run_id, pipeline_name):
            in_stop.set()
            assert allow_stop.wait(timeout=5)
            return True

        pool.multi_dispatch.side_effect = slow_multi_dispatch
        pool.stop_run.side_effect = slow_stop_run
        pool.stop_pipeline_runs.return_value = 1

        ctrl = PipelineController(worker_pool=pool, manager_url="http://mgr:8765")
        cfg = load_pipeline_from_yaml(_STREAM_YAML.format(name="lockfree-stream"))

        t_reg = threading.Thread(
            target=ctrl.register,
            args=(cfg, _STREAM_YAML.format(name="lockfree-stream")),
        )
        t_reg.start()
        assert in_dispatch.wait(timeout=3)
        # Lock must NOT be held while WorkerPool.multi_dispatch is blocked on HTTP I/O
        acquired = ctrl._lock.acquire(blocking=False)
        assert acquired, "Controller _lock was held across WorkerPool.multi_dispatch"
        ctrl._lock.release()
        allow_dispatch.set()
        t_reg.join(timeout=5)

        t_stop = threading.Thread(target=ctrl.stop_pipeline, args=("lockfree-stream",))
        t_stop.start()
        assert in_stop.wait(timeout=3)
        acquired_stop = ctrl._lock.acquire(blocking=False)
        assert acquired_stop, "Controller _lock was held across WorkerPool.stop_run"
        ctrl._lock.release()
        allow_stop.set()
        t_stop.join(timeout=5)
        ctrl.stop()

    def test_start_stream_cas_miss_issues_compensating_stop(self):
        pool = _make_worker_pool_mock()
        in_dispatch = threading.Event()
        allow_dispatch = threading.Event()

        def slow_multi_dispatch(**kwargs):
            in_dispatch.set()
            assert allow_dispatch.wait(timeout=5)
            return BroadcastResult(
                placement_group_id=kwargs["placement_group_id"],
                accepted=["http://w0:8766"],
                run_ids=["cas-run-1"],
                rejected=[],
                status="running",
                slots=[
                    {
                        "worker_index": 0,
                        "worker_url": "http://w0:8766",
                        "current_run_id": "cas-run-1",
                    }
                ],
            )

        pool.multi_dispatch.side_effect = slow_multi_dispatch

        ctrl = PipelineController(
            worker_pool=pool,
            manager_url="http://mgr:8765",
        )
        yaml_text = _STREAM_YAML.format(name="cas-miss-stream")
        cfg = load_pipeline_from_yaml(yaml_text)

        t_reg = threading.Thread(target=ctrl.register, args=(cfg, yaml_text))
        t_reg.start()
        assert in_dispatch.wait(timeout=3)

        # Delete pipeline while dispatch HTTP call is in flight
        ctrl.delete("cas-miss-stream")
        allow_dispatch.set()
        t_reg.join(timeout=5)

        assert not ctrl.manager.exists("cas-miss-stream")
        assert "cas-miss-stream" not in ctrl._stream_run_ids
        pool.stop_run.assert_called_once()
        assert pool.stop_run.call_args.args[1] == "cas-miss-stream"
        ctrl.stop()

    def test_redispatch_broadcast_slot_cas_miss_issues_compensating_stop(self):
        pool = _make_worker_pool_mock()
        in_dispatch = threading.Event()
        allow_dispatch = threading.Event()

        def slow_dispatch_to_worker(**kwargs):
            in_dispatch.set()
            assert allow_dispatch.wait(timeout=5)
            return True

        pool.dispatch_to_worker.side_effect = slow_dispatch_to_worker

        ctrl = PipelineController(worker_pool=pool, manager_url="http://mgr:8765")
        yaml_text = _STREAM_YAML.format(name="redispatch-cas")
        cfg = load_pipeline_from_yaml(yaml_text)
        ctrl.manager.register(cfg, yaml_text=yaml_text)

        pg_id = "pg-redispatch-1"
        ctrl._active_placement_group["redispatch-cas"] = pg_id
        ctrl._broadcast_placements[pg_id] = {
            "placement_group_id": pg_id,
            "pipeline_name": "redispatch-cas",
            "status": "running",
            "slots": [
                {
                    "worker_index": 0,
                    "worker_url": "http://w0:8766",
                    "worker_id": "w0",
                    "current_run_id": "slot-0",
                    "run_id_prefix": "slot-0",
                    "restart_count": 0,
                    "status": "running",
                }
            ],
        }

        result_holder: list[bool] = []
        t = threading.Thread(
            target=lambda: result_holder.append(ctrl.redispatch_broadcast_slot(pg_id, 0))
        )
        t.start()
        assert in_dispatch.wait(timeout=3)

        # Remove placement while dispatch_to_worker is in flight
        with ctrl._lock:
            ctrl._broadcast_placements.pop(pg_id, None)
        allow_dispatch.set()
        t.join(timeout=5)

        assert result_holder == [False]
        pool.stop_run.assert_called_once_with("slot-0-r1", "redispatch-cas")
        ctrl.stop()


class TestControllerShutdownAndRestart:
    def test_stop_uses_single_shared_monotonic_deadline(self):
        ctrl = PipelineController()
        ctrl.start()
        block = threading.Event()

        def sleepy_thread():
            block.wait(timeout=5)

        for i in range(4):
            t = threading.Thread(target=sleepy_thread, daemon=True)
            t.start()
            ctrl._stream_threads[f"p{i}"] = t

        t0 = time.monotonic()
        ctrl.stop(timeout=0.25)
        elapsed = time.monotonic() - t0
        block.set()
        for t in list(ctrl._stream_threads.values()):
            t.join(timeout=1)

        # With 4 threads and timeout=0.25s, shared deadline must finish well under 0.6s
        assert elapsed < 0.6, f"Expected shared deadline ~0.25s, took {elapsed:.3f}s"

    def test_standalone_stream_update_waits_for_old_thread_exit(self):
        events: list[str] = []
        first_started = threading.Event()

        ctrl = PipelineController()

        def fake_stream_run(config, stop_event, **kwargs):
            tag = config.sinks[0].path
            events.append(f"start:{tag}")
            if tag == "/tmp/out1":
                first_started.set()
                stop_event.wait(timeout=5)
                time.sleep(0.05)
            else:
                stop_event.wait(timeout=0.2)
            events.append(f"stop:{tag}")

        ctrl.executor.stream_run = fake_stream_run
        yaml1 = _STREAM_YAML.format(name="solo-stream").replace("/tmp/out", "/tmp/out1")
        yaml2 = _STREAM_YAML.format(name="solo-stream").replace("/tmp/out", "/tmp/out2")
        cfg1 = load_pipeline_from_yaml(yaml1)

        ctrl.register(cfg1, yaml1)
        assert first_started.wait(timeout=3)
        ctrl.update("solo-stream", yaml2)
        ctrl.stop(timeout=2)

        assert events.index("stop:/tmp/out1") < events.index("start:/tmp/out2")


class TestPipelineManagerThreadSafety:
    def test_concurrent_crud_and_record_run_no_race(self):
        mgr = PipelineManager()
        errors: list[Exception] = []

        def writer(idx: int):
            try:
                for j in range(25):
                    name = f"pipe-{idx}-{j % 5}"
                    cfg = load_pipeline_from_yaml(_BATCH_YAML.format(name=name))
                    mgr.register(cfg, replace=True)
                    mgr.set_status(name, "running")
                    now = datetime.now(UTC)
                    mgr.record_run(
                        name,
                        RunResult(
                            run_id=f"r-{idx}-{j}",
                            pipeline_name=name,
                            status=RunStatus.SUCCESS,
                            started_at=now,
                            finished_at=now,
                            records_in=1,
                            records_out=1,
                            records_skipped=0,
                        ),
                    )
                    if j % 5 == 4:
                        mgr.deregister(name)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def reader():
            try:
                for _ in range(50):
                    for s in mgr.list_all():
                        _ = s.to_dict()
                    _ = mgr.get_runs(limit=10)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)] + [
            threading.Thread(target=reader) for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert errors == []


class TestWorkerSlotCapacityAndDeadlineFn:
    def test_worker_slot_capacity_enforced_for_batch_and_stream(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TRAM_WORKER_BATCH_SLOTS", "1")
        monkeypatch.setenv("TRAM_WORKER_STREAM_SLOTS", "1")
        monkeypatch.setenv("TRAM_WORKER_JOURNAL_PATH", str(tmp_path / "journal.db"))

        release = threading.Event()
        entered = threading.Event()

        def blocking_batch(self, config, **kwargs):
            entered.set()
            release.wait(timeout=5)
            now = datetime.now(UTC)
            return RunResult(
                run_id=kwargs.get("run_id", "r1"),
                pipeline_name=config.name,
                status=RunStatus.SUCCESS,
                started_at=now,
                finished_at=now,
                records_in=0,
                records_out=0,
                records_skipped=0,
            )

        def blocking_stream(self, config, stop_event, **kwargs):
            stop_event.wait(timeout=5)
            return None

        monkeypatch.setattr("tram.pipeline.executor.PipelineExecutor.batch_run", blocking_batch)
        monkeypatch.setattr("tram.pipeline.executor.PipelineExecutor.stream_run", blocking_stream)

        app = create_worker_app(worker_id="w0", manager_url="")
        client = TestClient(app)

        batch_yaml = _BATCH_YAML.format(name="b1")
        r1 = client.post(
            "/agent/run",
            json={"pipeline_name": "b1", "yaml_text": batch_yaml, "run_id": "b-1", "schedule_type": "batch"},
        )
        assert r1.status_code == 202
        assert entered.wait(timeout=3)

        r2 = client.post(
            "/agent/run",
            json={"pipeline_name": "b1", "yaml_text": batch_yaml, "run_id": "b-2", "schedule_type": "batch"},
        )
        assert r2.status_code == 503
        assert "capacity" in r2.json()["detail"]["reason"]

        release.set()
        for _ in range(50):
            if client.get("/agent/status").json()["active_runs"] == 0:
                break
            time.sleep(0.02)

        r3 = client.post(
            "/agent/run",
            json={"pipeline_name": "b1", "yaml_text": batch_yaml, "run_id": "b-3", "schedule_type": "batch"},
        )
        assert r3.status_code == 202

        stream_yaml = _STREAM_YAML.format(name="s1")
        s1 = client.post(
            "/agent/run",
            json={"pipeline_name": "s1", "yaml_text": stream_yaml, "run_id": "s-1", "schedule_type": "stream"},
        )
        assert s1.status_code == 202

        s2 = client.post(
            "/agent/run",
            json={"pipeline_name": "s1", "yaml_text": stream_yaml, "run_id": "s-2", "schedule_type": "stream"},
        )
        assert s2.status_code == 503

        client.post("/agent/stop", json={"pipeline_name": "s1", "run_id": "s-1"})
        release.set()

    def test_deadline_fn_passed_when_supported_by_executor(self, monkeypatch, tmp_path):
        monkeypatch.setenv("TRAM_WORKER_JOURNAL_PATH", str(tmp_path / "journal.db"))
        captured: dict[str, object] = {}
        done = threading.Event()

        def stream_with_deadline_fn(self, config, stop_event, *, deadline_fn=None, **kwargs):
            captured["initial"] = deadline_fn() if callable(deadline_fn) else "not-callable"
            stop_event.wait(timeout=2)
            captured["after_drain"] = deadline_fn() if callable(deadline_fn) else None
            done.set()
            return None

        monkeypatch.setattr("tram.pipeline.executor.PipelineExecutor.stream_run", stream_with_deadline_fn)

        app = create_worker_app(worker_id="w0", manager_url="")
        client = TestClient(app)

        stream_yaml = _STREAM_YAML.format(name="s-dl")
        res = client.post(
            "/agent/run",
            json={"pipeline_name": "s-dl", "yaml_text": stream_yaml, "run_id": "s-dl-1", "schedule_type": "stream"},
        )
        assert res.status_code == 202
        time.sleep(0.05)

        drain_res = client.post("/agent/drain")
        assert drain_res.status_code == 202
        client.post("/agent/stop", json={"pipeline_name": "s-dl", "run_id": "s-dl-1"})
        assert done.wait(timeout=3)

        assert captured["initial"] is None
        assert isinstance(captured["after_drain"], float)


class TestSQLiteWalAndTransformStateGuards:
    def test_sqlite_wal_mode_enabled_on_file_db(self, tmp_path):
        db_path = tmp_path / "tram.db"
        db = TramDB(url=f"sqlite:///{db_path}")
        with db._engine.connect() as conn:
            mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
            sync = conn.exec_driver_sql("PRAGMA synchronous").scalar()
        db.close()

        assert str(mode).lower() == "wal"
        assert sync == 1  # NORMAL

    def test_save_transform_state_inner_cardinality_and_utf8_bytes(self, monkeypatch, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path / 'ts.db'}")
        try:
            monkeypatch.setenv("TRAM_TRANSFORM_MAX_CARDINALITY", "2")
            monkeypatch.setenv("TRAM_TRANSFORM_MAX_STATE_BYTES", "1048576")

            # counter_delta with 2 inner keys -> OK; 3 inner keys -> rejected
            db.save_transform_state(
                "p1",
                {"counter_delta:0": {"k1": {"v": 1, "t": 1}, "k2": {"v": 2, "t": 2}}},
                "sha1",
            )
            with pytest.raises(TransformStateBudgetExceeded, match="3 state keys exceed"):
                db.save_transform_state(
                    "p1",
                    {
                        "counter_delta:0": {
                            "k1": {"v": 1, "t": 1},
                            "k2": {"v": 2, "t": 2},
                            "k3": {"v": 3, "t": 3},
                        }
                    },
                    "sha1",
                )

            # window_aggregate with 2 open (group, window) entries -> OK; 3 -> rejected
            db.save_transform_state(
                "p2",
                {
                    "window_aggregate:0": {
                        "max_ts": 100.0,
                        "windows": {"g1": {"10": {}, "20": {}}},
                    }
                },
                "sha2",
            )
            with pytest.raises(TransformStateBudgetExceeded, match="3 state keys exceed"):
                db.save_transform_state(
                    "p2",
                    {
                        "window_aggregate:0": {
                            "max_ts": 100.0,
                            "windows": {"g1": {"10": {}, "20": {}}, "g2": {"10": {}}},
                        }
                    },
                    "sha2",
                )

            # UTF-8 byte count check
            monkeypatch.setenv("TRAM_TRANSFORM_MAX_CARDINALITY", "100")
            monkeypatch.setenv("TRAM_TRANSFORM_MAX_STATE_BYTES", "40")
            payload = {"counter_delta:0": {"a" * 30: {"v": 1}}}
            with pytest.raises(TransformStateBudgetExceeded, match="serialized bytes exceeds"):
                db.save_transform_state("p3", payload, "sha3")
        finally:
            db.close()
