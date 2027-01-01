"""Regression guards for placement stats identity and operator observations.

Worker transport is intercepted; the controller, persisted SQLite placement,
WorkerPool, boot restore and both FastAPI routes are the production code.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import ExitStack
from datetime import UTC, datetime

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.agent.stats_store import StatsStore
from tram.agent.worker_pool import WorkerPool
from tram.api.routers import health, internal, pipelines
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml

PIPE = "slot-identity"


class Fleet:
    def __init__(self, n):
        self.urls = [f"http://127.0.0.1:{20000 + i}" for i in range(n)]
        self.ids = ["rack-" + hashlib.sha256(str(i).encode()).hexdigest()[:9] + "-w10-r7" for i in range(n)]
        self.accepted = []
        self.live = {u: [] for u in self.urls}
        self.drop_reply = set()
        self.stops = []
        self.requests = []
        self.blind = set()

    def request(self, request):
        url = str(request.url.copy_with(path="", query=None)).rstrip("/")
        assert url in self.urls
        self.requests.append((url, request.url.path))
        if request.url.path == "/agent/run":
            body = json.loads(request.content)
            run_id = body["run_id"]
            if any(item["run_id"] == run_id for item in self.live[url]):
                return httpx.Response(409)
            self.accepted.append((url, run_id))
            self.live[url].append({
                "pipeline": body["pipeline_name"], "run_id": run_id,
                "schedule_type": "stream", "stats": {"records_in": 0},
            })
            if url in self.drop_reply:
                self.drop_reply.remove(url)
                raise httpx.ReadTimeout("fixture applied, then lost ACK", request=request)
            return httpx.Response(200)
        if request.url.path == "/agent/status":
            if url in self.blind:
                raise httpx.ReadTimeout("fixture status temporarily unavailable", request=request)
            return httpx.Response(200, json={
                "worker_id": self.ids[self.urls.index(url)], "running": [],
                "streams": self.live[url],
            })
        if request.url.path == "/agent/stop":
            body = json.loads(request.content)
            self.stops.append((url, body["run_id"]))
            self.live[url] = [
                item for item in self.live[url] if item["run_id"] != body["run_id"]
            ]
            return httpx.Response(200)
        raise AssertionError(request.url)

    def pool(self):
        pool = WorkerPool(self.urls)
        pool._http_client = httpx.Client(transport=httpx.MockTransport(self.request), trust_env=False)
        # Synthetic discovery snapshot; all network I/O remains intercepted.
        pool._worker_ids = dict(zip(self.ids, self.urls))
        pool._url_to_worker_id = dict(zip(self.urls, self.ids))
        return pool


def pipeline_yaml(tmp_path, workers):
    return yaml.safe_dump({
        "name": PIPE, "schedule": {"type": "stream"},
        "source": {"type": "kafka", "topic": "fixture", "brokers": ["127.0.0.1:65530"], "group_id": "fixture"},
        "serializer_in": {"type": "json"},
        "sinks": [{"type": "local", "path": str(tmp_path / "unused-sink")}],
        "workers": workers,
    })


class Manager:
    def __init__(self, stack, fleet, path):
        self.fleet = fleet
        self.path = path
        self.db = TramDB("sqlite:///" + str(path))
        stack.callback(self.db.close)
        self.pool = fleet.pool()
        stack.callback(self.pool.stop)
        self.store = StatsStore(interval=30)
        self.ctrl = PipelineController(
            db=self.db, worker_pool=self.pool, stats_store=self.store,
            single_stream_placements=True,
        )
        stack.callback(self.ctrl.stop)
        app = FastAPI()
        app.include_router(internal.router)
        app.include_router(health.router)
        app.include_router(pipelines.router)
        app.state.controller = self.ctrl
        app.state.stats_store = self.store
        app.state.db = self.db
        app.state.worker_pool = self.pool
        self.client = stack.enter_context(TestClient(app))

    def start(self, workers):
        text = pipeline_yaml(self.path.parent, workers)
        self.ctrl.register(load_pipeline_from_yaml(text), text)

    def restore(self):
        # Actual boot stage, without wall-clock schedulers or worker executors.
        self.ctrl._boot_load()

    def placement(self):
        return self.ctrl.get_active_broadcast_placements()[0]

    def disk(self):
        # Independent disk reader, not the controller or DB accessor.
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT status, slots_json FROM broadcast_placements WHERE stopped_at IS NULL"
            ).fetchone()
        assert row is not None
        return row[0], json.loads(row[1])

    def post(self, worker_index, run_id, records=7, batch=False, *, schedule="stream"):
        data = {
            "worker_id": self.fleet.ids[worker_index], "pipeline_name": PIPE,
            "run_id": run_id, "schedule_type": schedule, "uptime_seconds": 60,
            "timestamp": datetime.now(UTC).isoformat(), "records_in": records,
        }
        if batch:
            data = {
                "worker_id": data.pop("worker_id"), "timestamp": data.pop("timestamp"),
                "runs": [data],
            }
        response = self.client.post("/api/internal/pipeline-stats", json=data)
        assert response.status_code == 200

    def view(self):
        response = self.client.get(f"/api/pipelines/{PIPE}/placement")
        response.raise_for_status()
        return response.json()

    def cluster_view(self):
        response = self.client.get("/api/cluster/streams")
        response.raise_for_status()
        streams = response.json()["streams"]
        assert len(streams) == 1 and streams[0]["pipeline_name"] == PIPE
        return streams[0]


@pytest.mark.parametrize("n,high,batch", [(11, 10, False), (100, 99, True), (1000, 999, True)])
@pytest.mark.parametrize("reverse", [False, True])
def test_slot_identity_from_dispatch_through_restore_and_placement_get(tmp_path, n, high, batch, reverse):
    f = Fleet(n)
    path = tmp_path / "dispatch.db"
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.start({"list": f.ids})
        assert len(f.accepted) == n
        # Expected map comes exclusively from which worker accepted each run.
        expected = [dict(f.accepted)[url] for url in f.urls]
        assert [s["current_run_id"] for s in m.disk()[1]] == expected
        if reverse:
            pg = m.placement()["placement_group_id"]
            m.db.update_broadcast_placement_status(pg, "running", slots=list(reversed(m.disk()[1])))
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.restore()
        for i, url in enumerate(f.urls):
            assert m.pool.assignment_for_run(expected[i]) == url
        assert len(f.accepted) == n
        m.post(high, expected[high], batch=batch)
        f.live[f.urls[high]][0]["stats"]["records_in"] = 7
        status, slots = m.disk()
        assert {s["worker_index"]: s["current_run_id"] for s in slots} == dict(enumerate(expected))
        assert status == "running"
        view = m.view()
        assert (view["slot_count"], view["records_in"]) == (n, 7)
        assert sum(s["stats"]["records_in"] for s in view["slots"]) == 7
        f.live = {url: [] for url in f.urls}
        view = m.view()
        assert (view["slot_count"], view["records_in"], view["active_slots"]) == (n, 7, 1)
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.restore()
        assert {s["worker_index"]: s["current_run_id"] for s in m.disk()[1]} == dict(enumerate(expected))
        assert len(f.accepted) == n and not f.stops
        assert len({s["current_run_id"] for s in m.disk()[1]}) == n


@pytest.mark.parametrize("opaque", ["adopted-uuid-part", "adopted-w10-r704"])
def test_opaque_base_own_generation_and_next_redispatch(tmp_path, opaque):
    f = Fleet(1)
    u = f.urls[0]
    f.live[u].append({"pipeline": PIPE, "run_id": opaque, "stats": {}})
    path = tmp_path / "adopt.db"
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.db.save_pipeline(PIPE, pipeline_yaml(tmp_path, {"count": 1}))
        m.restore()
        slot = m.disk()[1][0]
        assert slot["adopted"] and slot["current_run_id"] == slot["run_id_prefix"] == opaque
        assert f.accepted == []
        f.live[u].clear()
        f.drop_reply.add(u)
        assert not m.ctrl.redispatch_broadcast_slot(m.placement()["placement_group_id"], 0)
        assert f.accepted == [(u, opaque + "-r1")]
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.restore()
        m.post(0, opaque + "-r1")
        assert m.disk()[1][0]["current_run_id"] == opaque + "-r1"
        assert m.disk()[1][0]["restart_count"] == 1
    with ExitStack() as stack:
        m = Manager(stack, f, path)
        m.restore()
        # Older forms and noncanonical encodings do not change persisted
        # identity, promote placement status, or rewrite assignment.
        snapshot = m.disk()
        for item in [opaque, opaque + "-r0", opaque + "-r01", opaque + "-r２", opaque + "-r1-extra"]:
            m.post(0, item)
            assert m.disk() == snapshot
        f.live[u].clear()
        assert m.ctrl.redispatch_broadcast_slot(m.placement()["placement_group_id"], 0)
        assert f.accepted[-1] == (u, opaque + "-r2")
        assert m.disk()[1][0]["restart_count"] == 2


def _seed(manager, slots):
    manager.db.save_pipeline(PIPE, pipeline_yaml(manager.path.parent, {"count": len(slots)}))
    manager.db.save_broadcast_placement(
        placement_group_id="group", pipeline_name=PIPE, slots=slots,
        target_count=len(slots), status="reconciling", started_at=datetime.now(UTC),
    )
    manager.restore()


def _slot(fleet, i, base, run_id=None, generation=0):
    return {
        "worker_index": i, "worker_url": fleet.urls[i], "worker_id": fleet.ids[i],
        "run_id_prefix": base, "current_run_id": run_id,
        "status": "reconciling", "restart_count": generation,
    }


def test_null_and_generation_zero_spelling_wrong_worker_unmatched_and_stop(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "null.db")
        _seed(m, [_slot(f, 0, "group-w0"), _slot(f, 1, "group-w1")])
        snapshot = m.disk()
        for idx, rid in [(1, "group-w0-r0"), (0, "group-w0-r00"), (0, "group-w0-extra"), (0, "unknown")]:
            m.post(idx, rid)
            assert m.disk() == snapshot
        m.post(0, "group-w0-r0", batch=True)
        assert m.disk()[1][0]["current_run_id"] == "group-w0-r0"
        after = m.disk()
        m.post(0, "group-w0")
        assert m.disk() == after
        m.post(1, "group-w1", schedule="manual")
        assert m.disk() == after
        m.post(1, "group-w1")
        assert m.disk()[0] == "running"
        m.ctrl.stop_pipeline(PIPE)
        assert not m.ctrl.get_active_broadcast_placements()
        m.post(1, "group-w1-r1")
        assert not m.ctrl.get_active_broadcast_placements()
        with sqlite3.connect(m.path) as conn:
            assert conn.execute("SELECT status FROM broadcast_placements").fetchone()[0] == "stopped"


def test_losing_compare_and_swap_and_unmatched_report_do_not_promote(tmp_path):
    f = Fleet(1)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "cas.db")
        _seed(m, [_slot(f, 0, "group")])
        # Another legitimate writer won after this manager captured its slot.
        assert m.db.update_slot_run_id("group", 0, "group-r2", restart_count=2, expected_run_id="") == 1
        disk = m.disk()
        memory = m.placement()
        m.post(0, "group-r1")
        assert m.disk() == disk
        assert m.placement() == memory
        assert m.placement()["status"] == "reconciling"
        m.post(0, "unrelated")
        assert m.disk() == disk and m.placement() == memory


def test_count_high_water_and_current_generation_both_guard(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "high.db")
        _seed(m, [_slot(f, 0, "group-w0", "group-w0-r3", 2),
                  _slot(f, 1, "group-w1", "group-w1-r1", 3)])
        old = m.disk()
        m.post(0, "group-w0-r2")
        m.post(1, "group-w1-r2")
        assert m.disk() == old
        m.post(0, "group-w0-r3")
        assert m.disk()[1][0]["restart_count"] == 3
        m.post(1, "group-w1-r4")
        assert m.disk()[1][1]["restart_count"] == 4


def test_duplicate_durable_assignment_not_repaired_or_counted_twice(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "corrupt.db")
        # Persist exact old collision: slot 0 incorrectly points to slot 1's ID.
        _seed(m, [_slot(f, 0, "group-w0", "group-w1"), _slot(f, 1, "group-w1", "group-w1")])
        before = m.disk()
        m.post(1, "group-w1")
        assert m.disk() == before
        assert m.placement()["status"] == "reconciling"
        view = m.view()
        assert (view["records_in"], view["active_slots"]) == (0, 0)
        f.live[f.urls[1]] = [{"pipeline": PIPE, "run_id": "group-w1", "stats": {"records_in": 7}}]
        view = m.view()
        assert (view["slot_count"], view["records_in"], view["active_slots"]) == (2, 7, 1)
        assert view["slots"][0]["stats"]["stale"]
        assert m.disk() == before
        assert not f.accepted and not f.stops


def test_two_hosts_same_run_and_repeated_status_receipt(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "two.db")
        _seed(m, [_slot(f, 0, "group", "group")])
        for idx, records in [(0, 4), (1, 7)]:
            item = {"pipeline": PIPE, "run_id": "group", "stats": {"records_in": records}}
            # Different observed hosts, plus a repeated observation for one.
            f.live[f.urls[idx]] = [item, dict(item)] if idx == 0 else [item]
        view = m.view()
        assert (view["slot_count"], view["active_slots"], view["records_in"]) == (2, 2, 11)
        assert {s["worker_id"]: s["stats"]["records_in"] for s in view["slots"]} == {
            f.ids[0]: 4, f.ids[1]: 7,
        }
        assert m.disk()[1][0]["current_run_id"] == "group"
        f.live = {u: [] for u in f.urls}
        m.post(1, "group")
        assert m.view()["active_slots"] == 0
        assert m.disk()[0] == "reconciling"


def test_ambiguous_canonical_bases_and_duplicate_slot_keys_fail_closed(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "ambiguous.db")
        # A literal opaque base can look like a generated ID of another
        # slot. Even an exact worker match must not resolve that ambiguity.
        _seed(m, [_slot(f, 0, "group"), _slot(f, 1, "group-r1")])
        before = m.disk()
        m.post(1, "group-r1")
        m.post(0, "group-r1")
        assert m.disk() == before
        assert m.placement()["status"] == "reconciling"


def test_missing_registry_identity_is_not_a_stats_adoption_signal(tmp_path):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "missing-worker.db")
        first = _slot(f, 0, "group-w0")
        first.pop("worker_id")
        second = _slot(f, 1, "group-w1")
        second.pop("worker_id")
        # Only the first legacy row is corroborated by the worker registry.
        m.pool._url_to_worker_id.pop(f.urls[1])
        _seed(m, [first, second])
        m.post(0, "group-w0-r0")
        assert m.disk()[1][0]["current_run_id"] == "group-w0-r0"
        before = m.disk()
        m.post(1, "group-w1-r0")
        assert m.disk() == before


def test_promotion_writes_status_only_not_unrelated_slots(tmp_path, monkeypatch):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "separate-writer.db")
        other = _slot(f, 1, "group-w1", "group-w1")
        other["status"] = "running"
        _seed(m, [_slot(f, 0, "group-w0"), other])
        original_update = m.db.update_slot_run_id

        def accepted_then_other_writer(*args, **kwargs):
            n = original_update(*args, **kwargs)
            assert n == 1
            # A different slot was updated immediately after our accepted
            # CAS. This test covers the subsequent status UPDATE only, NOT
            # transaction/HA fencing inside update_slot_run_id.
            assert original_update(
                "group", 1, "group-w1-r2", restart_count=2, expected_run_id="group-w1",
            ) == 1
            return n

        monkeypatch.setattr(m.db, "update_slot_run_id", accepted_then_other_writer)
        m.post(0, "group-w0-r0")
        status, slots = m.disk()
        assert status == "running"
        assert slots[0]["current_run_id"] == "group-w0-r0"
        assert slots[1]["current_run_id"] == "group-w1-r2"
        assert slots[1]["restart_count"] == 2


def _read_both(m):
    """Both real GET entry points, no writes or extra worker status calls."""
    memory = m.placement()
    durable = m.disk()
    start = len(m.fleet.requests)
    placement = m.view()
    cluster = m.cluster_view()
    assert placement == cluster
    assert m.disk() == durable and m.placement() == memory
    calls = m.fleet.requests[start:]
    assert sorted(calls) == sorted(
        [(url, "/agent/status") for url in m.fleet.urls] * 2
    )
    return placement


@pytest.mark.parametrize(
    "observation,expected_count,expected_active,expected_records,historical_stale",
    [
        ("same-worker-new-run", 2, 1, 7, True),
        ("both-same-worker-live", 2, 2, 10, False),
        ("other-worker-new-run", 2, 2, 12, False),
        ("other-worker-same-run", 2, 1, 7, True),
        ("same-url-changed-worker", 2, 1, 7, True),
    ],
)
def test_read_only_live_worker_evidence_supersedes_cache_without_guessing_assignment(
    tmp_path, observation, expected_count, expected_active, expected_records, historical_stale,
):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "observations.db")
        _seed(m, [_slot(f, 0, "group", "group")])
        m.post(0, "group", records=5)
        u = f.urls[0]
        worker = f.urls[1] if observation.startswith("other-worker") else u
        run = "group" if observation == "other-worker-same-run" else "group-r1"
        f.live[worker] = [{"pipeline": PIPE, "run_id": run, "stats": {"records_in": 7}}]
        if observation == "both-same-worker-live":
            f.live[u].append({"pipeline": PIPE, "run_id": "group", "stats": {"records_in": 3}})
        if observation == "same-url-changed-worker":
            # Status response from a replacement at this URL, with cached
            # registry still identifying the original worker.
            f.ids[0] += "-replacement"
        view = _read_both(m)
        assert (view["slot_count"], view["active_slots"], view["records_in"]) == (
            expected_count, expected_active, expected_records,
        )
        assert view["slots"][0]["current_run_id"] == "group"
        assert view["slots"][0]["stats"]["stale"] == historical_stale
        assert view["slots"][1]["current_run_id"] == run
        assert view["slots"][1]["stats"]["records_in"] == 7
        assert not f.accepted and not f.stops


@pytest.mark.parametrize(
    "case,active,records",
    [
        ("registry-match", 1, 7),
        ("registry-missing", 0, 0),
        ("registry-missing-pin-alone", 0, 0),
        ("registry-mismatch-report", 0, 0),
        ("registry-pin-conflict", 0, 0),
        ("recorded-registry-conflict", 0, 0),
        ("recorded-without-registry", 1, 7),
        ("no-durable-identity", 0, 0),
        ("registry-match-missing-base", 1, 7),
        ("registry-match-opaque-noncanonical-current", 1, 7),
    ],
)
def test_read_only_legacy_cache_requires_confirmed_worker_identity(tmp_path, case, active, records):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "legacy-view.db")
        slot = _slot(f, 0, "group", "group")
        slot.pop("worker_id")
        post_worker = 0
        if case.startswith("registry-missing") or case == "recorded-without-registry":
            m.pool._url_to_worker_id.pop(f.urls[0])
        if case == "registry-missing-pin-alone":
            slot["pinned_worker_id"] = f.ids[0]
        if case == "registry-mismatch-report":
            post_worker = 1
        if case == "registry-pin-conflict":
            slot["pinned_worker_id"] = f.ids[1]
        if case == "recorded-registry-conflict":
            slot["worker_id"] = f.ids[1]
            post_worker = 1
        if case == "recorded-without-registry":
            slot["worker_id"] = f.ids[0]
        if case == "no-durable-identity":
            slot.pop("worker_url")
        if case == "registry-match-missing-base":
            slot.pop("run_id_prefix")
            slot["current_run_id"] = "opaque-original-r704"
        if case == "registry-match-opaque-noncanonical-current":
            slot["current_run_id"] = "group-r01"
        _seed(m, [slot])
        f.blind.update(f.urls)
        # Actual preexisting stats route populates the run-ID store even
        # when identity is not sufficient to authorize any slot mutation.
        m.post(post_worker, slot["current_run_id"], batch=True)
        before = m.disk()
        view = _read_both(m)
        assert (view["slot_count"], view["active_slots"], view["records_in"]) == (1, active, records)
        assert view["slots"][0]["stats"]["stale"] == (active == 0)
        assert m.disk() == before
        if slot["current_run_id"] != "group":
            assert before[0] == "reconciling"
            assert before[1][0]["restart_count"] == 0
        assert m.disk()[1][0].get("worker_id") == slot.get("worker_id")
        assert not f.accepted and not f.stops


@pytest.mark.parametrize("pin_conflict", [False, True])
def test_uncorroborated_legacy_live_observation_not_assigned_on_url_alone(tmp_path, pin_conflict):
    f = Fleet(2)
    with ExitStack() as stack:
        m = Manager(stack, f, tmp_path / "uncorroborated.db")
        slot = _slot(f, 0, "group", "group")
        slot.pop("worker_id")
        if pin_conflict:
            slot["pinned_worker_id"] = f.ids[1]
        else:
            m.pool._url_to_worker_id.pop(f.urls[0])
        _seed(m, [slot])
        f.live[f.urls[0]] = [{"pipeline": PIPE, "run_id": "group", "stats": {"records_in": 7}}]
        view = _read_both(m)
        assert (view["slot_count"], view["active_slots"], view["records_in"]) == (2, 1, 7)
        assert view["slots"][0]["stats"]["stale"]
        assert view["slots"][1]["worker_id"] == f.ids[0]
        assert view["slots"][1]["stats"]["records_in"] == 7


def test_registry_snapshot_helper_reads_each_unique_url_once_and_never_mutates():
    from copy import deepcopy

    from tram.api.routers._stream_views import (
        build_cluster_streams,
        build_placement_view,
        placement_worker_identities,
    )
    from tram.api.routers.internal import PipelineStatsPayload

    class Registry:
        def __init__(self):
            self.calls = []

        def worker_id_for_url(self, url):
            self.calls.append(url)
            return "confirmed-a" if url.endswith("/agent-a") else None

    registry = Registry()
    url = "http://127.0.0.1/agent-a"
    unknown = "http://127.0.0.1/agent-b"
    placement = {
        "pipeline_name": PIPE, "placement_group_id": "pg", "status": "running",
        "target_count": 3, "started_at": datetime.now(UTC),
        "slots": [
            {"worker_index": 0, "worker_url": url, "current_run_id": "a"},
            {"worker_index": 1, "worker_url": url, "current_run_id": "b"},
            {"worker_index": 2, "worker_url": unknown, "current_run_id": "unknown"},
        ],
    }
    before = deepcopy(placement)
    identities = placement_worker_identities([placement], registry)
    assert identities == {url: "confirmed-a"}
    assert sorted(registry.calls) == sorted([url, unknown])
    store = StatsStore(interval=30)
    for run_id, worker_id, records in [("a", "confirmed-a", 4), ("b", "confirmed-a", 3), ("unknown", "unknown", 9)]:
        store.update(PipelineStatsPayload(
            worker_id=worker_id, pipeline_name=PIPE, run_id=run_id,
            schedule_type="stream", uptime_seconds=60, timestamp=datetime.now(UTC), records_in=records,
        ))
    view = build_placement_view(placement, store, worker_identities=identities)
    summary = build_cluster_streams([placement], store, worker_identities=identities)[0]
    assert view == summary
    assert (view["slot_count"], view["active_slots"], view["records_in"]) == (3, 2, 7)
    assert placement == before
