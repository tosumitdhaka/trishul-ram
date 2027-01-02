"""SLOTS-ID: real in-process HTTP consumers and durable SQLite, synthetic worker transport."""

import hashlib
import importlib
import importlib.util
import json
import logging
import random
import resource
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def canon(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def git(src, *args):
    return subprocess.check_output(["git", "-C", str(src), *args])


def fixture(src, fixture_path):
    sys.path.insert(0, str(src))
    spec = importlib.util.spec_from_file_location("_slots_harness_fixture", fixture_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    modules = {}
    for name in (
        "tram.agent.stats_store",
        "tram.agent.worker_pool",
        "tram.api.routers.health",
        "tram.api.routers.internal",
        "tram.api.routers.pipelines",
        "tram.api.routers._stream_views",
        "tram.persistence.db",
        "tram.pipeline.controller",
        "tram.pipeline.loader",
    ):
        p = Path(importlib.import_module(name).__file__).resolve()
        rel = name.replace(".", "/") + ".py"
        need(p == src / rel, "wrong loaded product source " + name)
        data = p.read_bytes()
        need(data == git(src, "show", "HEAD:" + rel), "dirty product module " + rel)
        modules[rel] = sha(data)
    return mod, modules


def durable(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as con:
        rows = con.execute(
            "SELECT placement_group_id,status,slots_json FROM broadcast_placements ORDER BY placement_group_id"
        ).fetchall()
    need(len(rows) == 1, "missing/extra durable group")
    key, status, slots = rows[0]
    return [key, status, json.loads(slots)]


def compact(view):
    return {
        "n": view["slot_count"],
        "active": view["active_slots"],
        "records": view["records_in"],
        "rows": [
            dict(
                index=s["worker_index"],
                worker=s.get("worker_id"),
                run=s.get("current_run_id"),
                records=s["stats"]["records_in"],
                stale=s["stats"]["stale"],
            )
            for s in view["slots"]
        ],
    }


def both(m):
    start = len(m.fleet.requests)
    a, b = compact(m.view()), compact(m.cluster_view())
    need(a == b, "placement and cluster HTTP responses disagree")
    calls = Counter(m.fleet.requests[start:])
    need(
        calls == Counter((u, "/agent/status") for u in m.fleet.urls for _ in range(2)),
        "GET performed extra/missing status/other worker RPC",
    )
    return a, sum(calls.values())


def scale(fx, w, n, high):
    f = fx.Fleet(n)
    db = w / f"scale-{n}-{high}.db"
    with ExitStack() as stack:
        m = fx.Manager(stack, f, db)
        m.start({"list": f.ids})
        expected = [dict(f.accepted)[u] for u in f.urls]
        need(len(f.accepted) == n == len(set(expected)), "initial launch ledger")
        need([s["current_run_id"] for s in durable(db)[2]] == expected, "initial disk")
    with ExitStack() as stack:
        m = fx.Manager(stack, f, db)
        m.restore()
        need([m.pool.assignment_for_run(i) for i in expected] == f.urls, "first restore")
        rid = expected[high]
        m.post(high, rid, records=7, batch=n == 100)
        after = durable(db)
        mapped = [s["current_run_id"] for s in after[2]]
        mem = deepcopy(m.placement())
        need([s["current_run_id"] for s in mem["slots"]] == mapped, "memory/disk mismatch")
        f.live[f.urls[high]][0]["stats"]["records_in"] = 7
        live, first = both(m)
        f.live = {u: [] for u in f.urls}
        empty, second = both(m)
        need(after == durable(db) and mem == m.placement(), "GET mutated placement")
    with ExitStack() as stack:
        m = fx.Manager(stack, f, db)
        m.restore()
        restored = [s["current_run_id"] for s in durable(db)[2]]
        need(restored == mapped, "second boot altered IDs")
        need(len(f.accepted) == n and not f.stops, "relaunch or stop")
    return dict(
        n=n,
        high=high,
        expected_ids=expected,
        mapped_ids=mapped,
        live=live,
        empty=empty,
        accepted=f.accepted,
        restores=2,
        relaunches=len(f.accepted) - n,
        read_calls=[first, second],
        durable_readonly=True,
    )


VIEWS = (
    "successor",
    "both",
    "other-host",
    "replaced-host",
    "legacy",
    "unknown",
    "unknown-pin",
    "conflict",
    "pin-conflict",
    "opaque",
)


def readcases(fx, w):
    result = {}
    for case in VIEWS:
        f = fx.Fleet(2)
        with ExitStack() as stack:
            m = fx.Manager(stack, f, w / (case + ".db"))
            if case in ("successor", "both", "other-host", "replaced-host"):
                fx._seed(m, [fx._slot(f, 0, "group", "group")])
                m.post(0, "group", records=5)
                url = f.urls[int(case == "other-host")]
                f.live[url] = [
                    {"pipeline": fx.PIPE, "run_id": "group-r1", "stats": {"records_in": 7}}
                ]
                if case == "both":
                    f.live[url].append(
                        {"pipeline": fx.PIPE, "run_id": "group", "stats": {"records_in": 3}}
                    )
                if case == "replaced-host":
                    f.ids[0] += "-replacement"
            else:
                slot = fx._slot(f, 0, "group", "group")
                slot.pop("worker_id")
                who = 0
                if case in ("unknown", "unknown-pin"):
                    m.pool._url_to_worker_id.pop(f.urls[0])
                if case == "unknown-pin":
                    slot["pinned_worker_id"] = f.ids[0]
                if case == "opaque":
                    slot.pop("run_id_prefix")
                    slot["current_run_id"] = "opaque-r704"
                if case == "conflict":
                    slot["worker_id"] = f.ids[1]
                    who = 1
                if case == "pin-conflict":
                    slot["pinned_worker_id"] = f.ids[1]
                fx._seed(m, [slot])
                f.blind.update(f.urls)
                m.post(who, slot["current_run_id"], batch=True)
            d = durable(m.path)
            mem = deepcopy(m.placement())
            view, calls = both(m)
            need(
                d == durable(m.path) and mem == m.placement() and not f.accepted and not f.stops,
                "side effect from reading synthetic status",
            )
            result[case] = dict(
                view=view,
                calls=calls,
                stored_run=d[2][0]["current_run_id"],
                durable_hash=sha(canon(d)),
            )
    return result


def ordered(view):
    return [(s["index"], s["worker"], s["run"], s["records"], s["stale"]) for s in view["rows"]]


def timed(fx, w, seed):
    # Fixed four workers; one settings profile reports actual live observations, the other
    # reads independently known cached evidence after transport timeouts. Semantic oracles
    # are outside the measured section. Never time the wrong baseline count.
    rng = random.Random(seed)
    counts = [rng.randint(1, 99) for _ in range(4)]
    f = fx.Fleet(4)
    with ExitStack() as stack:
        m = fx.Manager(stack, f, w / "timing.db")
        slots = [fx._slot(f, i, f"slot-{seed}-{i}", f"slot-{seed}-{i}") for i in range(4)]
        fx._seed(m, slots)
        for i, s in enumerate(slots):
            m.post(i, s["current_run_id"], counts[i], batch=i % 2 == 0)
            f.live[f.urls[i]] = [
                dict(run_id=s["current_run_id"], pipeline=fx.PIPE, stats={"records_in": counts[i]})
            ]
        before = durable(m.path)
        mem = deepcopy(m.placement())
        expected = [
            (i, f.ids[i], s["current_run_id"], counts[i], False) for i, s in enumerate(slots)
        ]
        series = {}
        for profile in ("live", "timeout-cache"):
            if profile == "timeout-cache":
                f.blind.update(f.urls)
            for route, read in (("placement", m.view), ("cluster", m.cluster_view)):
                raw = []
                for _ in range(6):  # One unscored warm request, then five.
                    start = len(f.requests)
                    t = time.perf_counter_ns()
                    visible = read()
                    ns = time.perf_counter_ns() - t
                    v = compact(visible)
                    need(
                        (v["n"], v["active"], v["records"]) == (4, 4, sum(counts)),
                        "wrong totals in timed GET",
                    )
                    need(ordered(v) == expected, "different physical rows in timed GET")
                    need(
                        Counter(f.requests[start:])
                        == Counter((u, "/agent/status") for u in f.urls),
                        "different RPC work in timed GET",
                    )
                    raw.append(ns)
                series[profile + "-" + route] = dict(
                    warm_ns=raw[0],
                    ns=raw[1:],
                    result_sha256=sha(canon(expected)),
                    rpc_per_get=4,
                    total=sum(counts),
                )
        need(
            not f.accepted and not f.stops and mem == m.placement() and durable(m.path) == before,
            "timing measurements changed state",
        )
    return dict(seed=seed, profiles=series)


def old_reader(fx, w, source_dir):
    result = {}
    for name in ("scale-11-10", "scale-100-99", "scale-1000-999", "opaque"):
        original = source_dir / (name + ".db")
        before = sha(original.read_bytes())
        copy = w / (name + ".db")
        with (
            sqlite3.connect(original.resolve().as_uri() + "?mode=ro", uri=True) as src,
            sqlite3.connect(copy) as dst,
        ):
            src.backup(dst)
        expected = durable(original)[2]
        db = fx.TramDB("sqlite:///" + str(copy))
        try:
            rows = db.get_active_broadcast_placements()
            need(len(rows) == 1 and rows[0]["slots"] == expected, "legacy reader mismatch")
        finally:
            db.close()
        need(sha(original.read_bytes()) == before, "old reader modified original")
        result[name] = dict(
            n=len(expected),
            ids=[s["current_run_id"] for s in expected],
            original_unchanged=True,
            original_sha256=before,
            slots_sha256=sha(canon(expected)),
        )
    return result


def main():
    src, testfile, w, mode, arg, out = sys.argv[1:]
    src, testfile, w, out = map(lambda p: Path(p).resolve(), (src, testfile, w, out))
    w.mkdir()
    logging.disable(logging.WARNING)
    fx, modules = fixture(src, testfile)
    if mode == "physical":
        value = dict(
            scales=[scale(fx, w, n, h) for n, h in [(11, 10), (100, 99), (1000, 999), (11, 1)]],
            views=readcases(fx, w),
        )
    elif mode == "old-read":
        value = old_reader(fx, w, Path(arg).resolve())
    elif mode == "timing":
        value = timed(fx, w, int(arg))
    else:
        raise ValueError("unknown SLOTS probe mode")
    mem = {
        k: int(v.split()[0])
        for k, v in (
            line.split(":", 1)
            for line in Path("/proc/self/smaps_rollup").read_text().splitlines()
            if ":" in line
        )
        if k in ("Rss", "Pss")
    }
    with out.open("x") as stream:
        json.dump(
            dict(
                src=[
                    git(src, "rev-parse", "HEAD").decode().strip(),
                    git(src, "rev-parse", "HEAD^{tree}").decode().strip(),
                ],
                modules=modules,
                fixture_sha256=sha(testfile.read_bytes()),
                mode=mode,
                value=value,
                peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                endpoint_kib=mem,
            ),
            stream,
            sort_keys=True,
            allow_nan=False,
        )


if __name__ == "__main__":
    main()
