"""SLOTS-ID: bounded A0101 correctness, equal-work operator read timings, not HA."""

import json
import math
import os
import random
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

from guard import PIN, TREE, git
from slots_probe import VIEWS, canon, need, ordered, sha

HERE = Path(__file__).resolve().parent
SEEDS = (42, 143, 1143)
PAIRS = 8
LIMIT = 1.05
PROFILES = ("live-placement", "live-cluster", "timeout-cache-placement", "timeout-cache-cluster")
CENSUS = {
    "test_api_health_runs": 53,
    "test_api_internal_router": 39,
    "test_api_pipelines": 66,
    "test_controller_worker_w12": 10,
    "test_count1_placement": 15,
    "test_ha_leadership_fencing": 9,
    "test_pipelines_router_placement": 7,
    "test_reconciler": 27,
    "test_reconciler_hardening": 8,
    "test_slot_identity": 34,
    "test_stream_views": 3,
    "test_worker_pool": 97,
}
# Approved exact node identities, not just a count (including all parameterizations).
NODES = "34e26b5fcecfcedaff8264a78c10903bb8819386e96ffbe57b3ac0e2f1abb6b5"
CENSUS_N = sum(CENSUS.values())
MODULES = {
    "tram/agent/stats_store.py",
    "tram/agent/worker_pool.py",
    "tram/api/routers/health.py",
    "tram/api/routers/internal.py",
    "tram/api/routers/pipelines.py",
    "tram/api/routers/_stream_views.py",
    "tram/persistence/db.py",
    "tram/pipeline/controller.py",
    "tram/pipeline/loader.py",
}


def put(path, v):
    with path.open("x", encoding="utf-8") as f:
        json.dump(v, f, sort_keys=True, allow_nan=False)
        f.write("\n")


def src_refs(src):
    need(
        src.resolve() == Path(git(src, "rev-parse", "--show-toplevel")).resolve(),
        "wrong checkout root",
    )
    return [git(src, "rev-parse", "HEAD"), git(src, "rev-parse", "HEAD^{tree}")]


def source_hashes(src, paths):
    out = {}
    for rel in sorted(paths):
        b = (src / rel).read_bytes()
        need(
            b == subprocess.check_output(["git", "-C", str(src), "show", "HEAD:" + rel]),
            "dirty path " + rel,
        )
        out[rel] = sha(b)
    return out


def environment(src, w):
    return dict(
        PATH=os.environ["PATH"],
        HOME=str(w),
        TMPDIR=str(w),
        LC_ALL="C.UTF-8",
        TZ="UTC",
        PYTHONHASHSEED="0",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        PYTHONPATH=str(src),
        TRAM_API_KEY="",
    )


def probe(src, fixture, work, raw, label, mode, arg, ctx):
    out = raw / (label + ".json")
    cmd = [
        sys.executable,
        "-B",
        "-s",
        str(HERE / "slots_probe.py"),
        str(src),
        str(fixture),
        str(work / label),
        mode,
        str(arg),
        str(out),
    ]
    p = subprocess.run(
        cmd, cwd=work, env=environment(src, work), capture_output=True, text=True, timeout=180
    )
    if p.returncode:
        raise ValueError(f"SLOTS {label} failed: {p.stderr[-2800:]}")
    v = json.loads(out.read_bytes())
    need(
        v["src"] == ctx["ref"]
        and v["modules"] == ctx["modules"]
        and v["fixture_sha256"] == ctx["fixture"]
        and v["mode"] == mode,
        "wrong source or harness fixture",
    )
    need(
        0 < v["peak_rss_kib"] < 1048576
        and 0 < v["endpoint_kib"]["Pss"] <= v["endpoint_kib"]["Rss"] < 1048576,
        "missing/unbounded process memory evidence",
    )
    return v


def worker(i):
    return "rack-" + sha(str(i).encode())[:9] + "-w10-r7"


def check_scale(v, side):
    n, h = v["n"], v["high"]
    exp = v["expected_ids"]
    need(len(exp) == len(set(exp)) == len(v["accepted"]) == n, "input identities")
    need(
        v["accepted"] == [[f"http://127.0.0.1:{20000 + i}", rid] for i, rid in enumerate(exp)],
        "accepted ledger changed host or run",
    )
    wrong = (
        []
        if side == "B"
        else {(11, 10): [1], (100, 99): [9], (1000, 999): [9, 99], (11, 1): []}[n, h]
    )
    want = exp.copy()
    for i in wrong:
        want[i] = exp[h]
    need(v["mapped_ids"] == want, "durable identity differed from worker ledger expectation")
    need(
        v["restores"] == 2
        and v["relaunches"] == 0
        and v["durable_readonly"] is True
        and v["read_calls"] == [2 * n, 2 * n],
        "restore or read side effects",
    )
    for label in ("live", "empty"):
        a = v[label]
        live = label == "live"
        rows = a["rows"]
        expected_n = n + (len(wrong) if live else 0)
        need(
            a["n"] == len(rows) == expected_n
            and a["active"] == (expected_n if live else 1 + len(wrong))
            and a["records"] == 7 * (len(wrong) + 1),
            "placement aggregate",
        )
        need(
            sum(s["records"] for s in rows) == a["records"]
            and sum(not s["stale"] for s in rows) == a["active"],
            "physical rows don't sum",
        )
        need([s["index"] for s in rows] == list(range(expected_n)), "slot order")
        if not wrong:
            need(
                [s["run"] for s in rows] == exp
                and [s["worker"] for s in rows] == [worker(i) for i in range(n)]
                and [s["records"] for s in rows] == [7 * int(i == h) for i in range(n)],
                "identity/source association",
            )
    return dict(
        n=n,
        high=h,
        distinct=len(set(want)),
        wrong=wrong,
        actual_records=v["live"]["records"],
        live_rows=v["live"]["n"],
        no_status_active=v["empty"]["active"],
        relaunches=0,
    )


def expected_views(side):
    a, b = worker(0), worker(1)

    def row(w, r, x, stale=False):
        return [w, r, x, stale]

    known = a if side == "B" else None
    prev = row(a, "group", 5)
    fresh = row(a, "group-r1", 7)
    stale = row(a, "group", 0, True)
    out = {
        "successor": [stale, fresh] if side == "B" else [fresh],
        "both": [row(a, "group", 3), fresh],
        "other-host": [prev, row(b, "group-r1", 7)],
        "replaced-host": [stale if side == "B" else prev, row(a + "-replacement", "group-r1", 7)],
        "legacy": [row(known, "group", 7)],
        "opaque": [row(known, "opaque-r704", 7)],
    }
    for k in ("conflict", "unknown", "unknown-pin", "pin-conflict"):
        out[k] = [
            row(b if k == "conflict" else None, "group", 0 if side == "B" else 7, side == "B")
        ]
    return out


def physical(side, v):
    need(
        [(s["n"], s["high"]) for s in v["scales"]] == [(11, 10), (100, 99), (1000, 999), (11, 1)],
        "incomplete scale suite",
    )
    scales = [check_scale(s, side) for s in v["scales"]]
    expected = expected_views(side)
    need(set(v["views"]) == set(expected) == set(VIEWS), "incomplete observation suite")
    view_summary = {}
    for k, rows in expected.items():
        x = v["views"][k]
        view = x["view"]
        want = [(i, *r) for i, r in enumerate(rows)]
        need(ordered(view) == want and x["calls"] == 4, "wrong placement/worker identity: " + k)
        need(
            x["stored_run"] == ("opaque-r704" if k == "opaque" else "group")
            and len(x["durable_hash"]) == 64,
            "durable provenance",
        )
        counts = (len(rows), sum(not r[3] for r in rows), sum(r[2] for r in rows))
        need((view["n"], view["active"], view["records"]) == counts, "wrong operator totals: " + k)
        view_summary[k] = list(counts)
    return dict(scales=scales, views=view_summary)


def check_xml(xml):
    seen = set()
    counts = Counter()
    for case in ElementTree.parse(xml).iter("testcase"):
        cls = case.attrib["classname"].split(".")
        mod = [p for p in cls if p in CENSUS]
        need(
            len(mod) == 1
            and not any(case.find(x) is not None for x in ("failure", "error", "skipped")),
            "missing/extra/error/skip in SLOTS inventory",
        )
        i = cls.index(mod[0])
        node = "::".join(cls[i:] + [case.attrib["name"]])
        need(node not in seen, "duplicate test")
        seen.add(node)
        counts[mod[0]] += 1
    digest = sha(("\n".join(sorted(seen)) + "\n").encode())
    need(dict(counts) == CENSUS and digest == NODES, "incorrect mandatory SLOTS test identities")
    return dict(counts=counts, unique=len(seen), node_digest=digest)


def focused(src, w, raw):
    paths = [str(src / "tests/unit" / (k + ".py")) for k in CENSUS]
    cmd = [
        sys.executable,
        "-B",
        "-s",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        *paths,
        "--rootdir",
        str(src),
        "--basetemp",
        str(w / "pytest"),
        "--junitxml",
        str(raw / "focused.xml"),
    ]
    with (raw / "focused.log").open("x") as f:
        p = subprocess.run(
            cmd, cwd=w, env=environment(src, w), stdout=f, stderr=subprocess.STDOUT, timeout=420
        )
    need(p.returncode == 0, "SLOTS required pytest failed; see focused log")
    return check_xml(raw / "focused.xml")


def p95(values):
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def summarize(pairs, seed):
    need(
        len(pairs) == PAIRS
        and Counter(p["order"] for p in pairs) == {"AB": PAIRS // 2, "BA": PAIRS // 2}
        and [p["i"] for p in pairs] == list(range(PAIRS)),
        "unbalanced or missing pair",
    )
    output = {}
    for label in PROFILES:
        sides = {"A": [], "B": []}
        ratios = []
        expect = [random.Random(seed)]  # deterministic independent fixture ledger
        counts = [expect[0].randint(1, 99) for _ in range(4)]
        digest = sha(
            canon([(i, worker(i), f"slot-{seed}-{i}", counts[i], False) for i in range(4)])
        )
        for p in pairs:
            med = {}
            for side in ("A", "B"):
                v = p[side]
                need(
                    v["value"]["seed"] == seed and set(v["value"]["profiles"]) == set(PROFILES),
                    "missing timed profile",
                )
                z = v["value"]["profiles"][label]
                ns = z["ns"]
                need(
                    len(ns) == 5
                    and all(type(i) is int and i > 0 for i in ns)
                    and z["warm_ns"] > 0
                    and z["rpc_per_get"] == 4
                    and z["total"] == sum(counts)
                    and z["result_sha256"] == digest,
                    "timed result or samples invalid",
                )
                sides[side].extend(ns)
                med[side] = statistics.median(ns)
            ratios.append(med["B"] / med["A"])
        output[label] = {
            s: dict(p50_ms=statistics.median(a) / 1e6, p95_ms=p95(a) / 1e6, n=len(a))
            for s, a in sides.items()
        } | {"paired_B_over_A": statistics.median(ratios), "paired_ratios": ratios}
    return output


def verify_order(raw, seed, passnum, dispatch):
    """Validate the serial *observed* launch/completion trace against every sealed arm."""
    need(len(dispatch) == 2 * PAIRS, "missing or extra observed timing dispatch")
    orders = []
    previous_stop = 0
    for i in range(PAIRS):
        order = ""
        for j in range(2):
            item = dispatch[2 * i + j]
            side = item["side"]
            need(side in ("A", "B"), "unexpected observed side")
            expected = f"timed-{seed}-{passnum}-{i}-{side}.json"
            need(
                item["block"] == i
                and item["ordinal"] == 2 * i + j
                and item["raw_file"] == expected
                and item["sha256"] == sha((raw / expected).read_bytes()),
                "observed arm/corpus mismatch",
            )
            start, stop = item["start_monotonic_ns"], item["end_monotonic_ns"]
            need(
                type(start) is int and type(stop) is int and previous_stop <= start < stop,
                "invalid or overlapping observed arm interval",
            )
            previous_stop = stop
            order += side
        need(order == ("AB" if i % 2 == 0 else "BA"), "wrong observed pair order")
        orders.append(order)
    return orders


def study(sources, ctx, fx, w, raw, seed, passnum):
    pairs = []
    dispatch = []
    for i in range(PAIRS):
        order = "AB" if i % 2 == 0 else "BA"
        row = {"i": i, "order": ""}
        for side in order:
            prefix = f"timed-{seed}-{passnum}-{i}-{side}"
            start = time.monotonic_ns()
            row[side] = probe(sources[side], fx, w, raw, prefix, "timing", seed, ctx[side])
            stop = time.monotonic_ns()
            name = prefix + ".json"
            dispatch.append(
                dict(
                    ordinal=len(dispatch),
                    block=i,
                    side=side,
                    raw_file=name,
                    sha256=sha((raw / name).read_bytes()),
                    start_monotonic_ns=start,
                    end_monotonic_ns=stop,
                )
            )
            row["order"] += side
        pairs.append(row)
    orders = verify_order(raw, seed, passnum, dispatch)
    need(orders == [p["order"] for p in pairs], "observed orders differ")
    put(
        raw / f"order-{seed}-{passnum}.json",
        dict(schema="slots-id-dispatch-v1", seed=seed, pass_number=passnum, dispatch=dispatch),
    )
    summary = summarize(pairs, seed)
    memory = {
        s: {
            m: statistics.median(
                p[s]["peak_rss_kib"] if m == "peak_rss_kib" else p[s]["endpoint_kib"][m]
                for p in pairs
            )
            for m in ("peak_rss_kib", "Rss", "Pss")
        }
        for s in ("A", "B")
    }
    return dict(
        seed=seed,
        pass_number=passnum,
        pairs=PAIRS,
        pair_orders=orders,
        profiles=summary,
        memory_kib=memory,
        triggers=[k for k in PROFILES if summary[k]["paired_B_over_A"] > LIMIT],
    )


def run(
    baseline: Path, candidate: Path, anchor: Path, evidence: Path, workroot: Path, context: dict
):
    roots = {"A": baseline, "B": candidate, "tag": anchor}
    refs = {s: src_refs(p) for s, p in roots.items()}
    need(
        refs["A"] == [context["baseline"], context["baseline_tree"]]
        and refs["B"] == [context["merge"], context["candidate_tree"]]
        and refs["tag"] == [PIN, TREE],
        "wrong source provenance",
    )
    need(
        context["mode"] in ("parent", "child")
        and "SLOTS-ID" in context["active_adapters"]
        and (
            context["registered_work"] == ["SLOTS"] and context["base"] == context["baseline"]
            if context["mode"] == "child"
            else refs["A"] == refs["tag"]
        ),
        "wrong SLOTS routing",
    )
    w = workroot / "slots-id-work"
    w.mkdir()
    raw = evidence / "slots-id"
    raw.mkdir()
    fixture = candidate / "tests/unit/test_slot_identity.py"
    fixtures = source_hashes(candidate, ["tests/unit/test_slot_identity.py"])
    fxhash = fixtures["tests/unit/test_slot_identity.py"]
    ctx = {
        s: dict(ref=refs[s], modules=source_hashes(p, MODULES), fixture=fxhash)
        for s, p in roots.items()
    }
    put(
        raw / "provenance.json",
        dict(
            context=context,
            sources=ctx,
            harness=source_hashes(
                candidate,
                [
                    "scripts/perf/v143/" + n
                    for n in ("slots_probe.py", "case_slots_id.py", "test_slots_adapter.py")
                ],
            ),
        ),
    )
    with (raw / "controls.log").open("x") as f:
        ctl = subprocess.run(
            [sys.executable, "-B", "-s", str(HERE / "test_slots_adapter.py"), "-v"],
            cwd=w,
            env=environment(candidate, w),
            stdout=f,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
    need(ctl.returncode == 0, "failed SLOTS oracle controls")
    actual = {}
    for side in ("tag", "A", "B"):
        v = probe(roots[side], fixture, w, raw, "physical-" + side, "physical", "-", ctx[side])
        actual[side] = physical("B" if side == "B" else "A", v["value"])
    need(actual["tag"] == actual["A"], "baseline and tag physical outcome divergence")
    v = probe(anchor, fixture, w, raw, "old-reader", "old-read", w / "physical-B", ctx["tag"])[
        "value"
    ]
    cand = json.loads((raw / "physical-B.json").read_bytes())["value"]
    for s in cand["scales"][:3]:
        o = v[f"scale-{s['n']}-{s['high']}"]
        need(o["ids"] == s["expected_ids"] and o["original_unchanged"], "legacy reader lost IDs")
    need(
        v["opaque"]["ids"] == ["opaque-r704"] and v["opaque"]["original_unchanged"],
        "opaque legacy reader",
    )
    tests = focused(candidate, w, raw)
    times = {}
    for seed in SEEDS:
        first = study(roots, ctx, fixture, w, raw, seed, 1)
        repeat = study(roots, ctx, fixture, w, raw, seed, 2) if first["triggers"] else None
        times[str(seed)] = dict(
            initial=first,
            repeat=repeat,
            persistent=sorted(set(first["triggers"]) & set(repeat["triggers"])) if repeat else [],
        )
    hashes = {p.name: sha(p.read_bytes()) for p in sorted(raw.iterdir()) if p.is_file()}
    put(
        evidence / "slots-id-complete.json",
        dict(
            sources=refs,
            physical=actual,
            tests=tests,
            timing=times,
            old_reader={k: (x["n"], x["slots_sha256"]) for k, x in v.items()},
            test_files=source_hashes(candidate, ["tests/unit/" + k + ".py" for k in CENSUS]),
            raw_sha256=hashes,
            status="physical-and-equal-work-studies-complete-not-automatic-approval",
            limits="Two local FastAPI consumers, actual manager+registry+SQLite; fake worker transports. No fleet, HA/fencing, uncertain dispatch or postgres validation. No timing ratio for old wrong physical outcomes. Request latency includes ASGI/JSON; memory is process peak and endpoint RSS/PSS, not fleet. No benchmark rerolls beyond predeclared one identical pass per seed with any median matched ratio >1.05.",
        ),
    )
