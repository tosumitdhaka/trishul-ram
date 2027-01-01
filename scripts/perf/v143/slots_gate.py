"""Independent SLOTS-ID receipt census: partial A0101, not the complete SLOTS packet."""

import json
import math
import random
import re
import statistics
from collections import Counter
from xml.etree import ElementTree as ET

from guard import PIN, TREE, canon, digest, need

SEEDS = (42, 143, 1143)
PAIRS = 8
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
NODES = "34e26b5fcecfcedaff8264a78c10903bb8819386e96ffbe57b3ac0e2f1abb6b5"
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
HARNESS = {
    "scripts/perf/v143/" + name
    for name in ("case_slots_id.py", "slots_probe.py", "test_slots_adapter.py")
}
SCALES = ((11, 10), (100, 99), (1000, 999), (11, 1))
HEX64 = re.compile(r"[0-9a-f]{64}")


def read(root, name):
    p = root / name
    need(p.is_file() and not p.is_symlink(), "missing SLOTS-ID receipt: " + name)
    return p.read_bytes()


def get(root, name):
    return json.loads(read(root, name))


def raw_manifest(root, reported):
    need(root.is_dir() and not root.is_symlink(), "missing SLOTS-ID raw directory")
    items = list(root.iterdir())
    need(
        all(p.is_file() and not p.is_symlink() for p in items),
        "unexpected SLOTS-ID alias or nested raw file",
    )
    need(
        {p.name: digest(p.read_bytes()) for p in items} == reported,
        "missing, unexpected or stale SLOTS-ID raw evidence",
    )


def file_hashes(src, paths):
    return {p: digest((src / p).read_bytes()) for p in paths}


def xml_census(root, summary, candidate):
    test_files = {k: "tests/unit/" + k + ".py" for k in CENSUS}
    need(
        summary["test_files"] == file_hashes(candidate, test_files.values()),
        "wrong SLOTS-ID tested source fingerprints",
    )
    cases = list(ET.fromstring(read(root, "focused.xml")).iter("testcase"))
    seen = set()
    counts = Counter()
    for case in cases:
        cls = case.get("classname", "").split(".")
        match = [p for p in cls if p in CENSUS]
        need(
            len(match) == 1
            and case.get("name")
            and not any(case.find(x) is not None for x in ("failure", "error", "skipped")),
            "unregistered/failed/skipped SLOTS-ID test",
        )
        node = "::".join(cls[cls.index(match[0]) :] + [case.get("name")])
        need(node not in seen, "duplicate SLOTS-ID test")
        seen.add(node)
        counts[match[0]] += 1
    nodedig = digest(("\n".join(sorted(seen)) + "\n").encode())
    need(
        dict(counts) == CENSUS
        and len(seen) == 368
        and nodedig == NODES
        and summary["tests"] == {"counts": CENSUS, "unique": 368, "node_digest": NODES},
        "wrong SLOTS-ID exact 368 node census including 34 focal",
    )
    log = read(root, "controls.log").decode()
    need(
        "Ran 5 tests" in log and log.rstrip().endswith("OK"),
        "SLOTS-ID oracle negative controls missing",
    )


def probe(raw, name, mode, identity):
    v = get(raw, name)
    need(
        v["src"] == identity["ref"]
        and v["modules"] == identity["modules"]
        and v["fixture_sha256"] == identity["fixture"]
        and v["mode"] == mode,
        "wrong SLOTS-ID probe source/mode/fixture",
    )
    need(
        0 < v["peak_rss_kib"] < 1048576
        and 0 < v["endpoint_kib"]["Pss"] <= v["endpoint_kib"]["Rss"] < 1048576,
        "missing SLOTS-ID process memory",
    )
    return v


def worker(i):
    return "rack-" + digest(str(i).encode())[:9] + "-w10-r7"


def scale(v, good):
    n, h = v["n"], v["high"]
    expected = v["expected_ids"]
    need(
        (n, h) in SCALES and len(expected) == len(set(expected)) == n, "SLOTS-ID input cardinality"
    )
    need(
        v["accepted"] == [[f"http://127.0.0.1:{20000 + i}", rid] for i, rid in enumerate(expected)],
        "SLOTS-ID accepted worker/run ledger mismatch",
    )
    wrong = [] if good else {(11, 10): [1], (100, 99): [9], (1000, 999): [9, 99], (11, 1): []}[n, h]
    mapped = expected.copy()
    for i in wrong:
        mapped[i] = expected[h]
    need(
        v["mapped_ids"] == mapped
        and v["restores"] == 2
        and v["relaunches"] == 0
        and v["durable_readonly"] is True
        and v["read_calls"] == [2 * n, 2 * n],
        "SLOTS-ID durable identity or restore/side effect mismatch",
    )
    for label in ("live", "empty"):
        view = v[label]
        rows = view["rows"]
        live = label == "live"
        rows_n = n + (len(wrong) if live else 0)
        active = rows_n if live else 1 + len(wrong)
        total = 7 * (1 + len(wrong))
        need(
            (view["n"], view["active"], view["records"]) == (rows_n, active, total)
            and len(rows) == rows_n
            and [x["index"] for x in rows] == list(range(rows_n))
            and sum(x["records"] for x in rows) == total
            and sum(not x["stale"] for x in rows) == active,
            "SLOTS-ID physical read ledger mismatch",
        )
        if not wrong:
            need(
                [x["run"] for x in rows] == expected
                and [x["worker"] for x in rows] == [worker(i) for i in range(n)]
                and [x["records"] for x in rows] == [7 * int(i == h) for i in range(n)],
                "SLOTS-ID worker/run association mismatch",
            )
    return {
        "n": n,
        "high": h,
        "distinct": len(set(mapped)),
        "wrong": wrong,
        "actual_records": v["live"]["records"],
        "live_rows": v["live"]["n"],
        "no_status_active": v["empty"]["active"],
        "relaunches": 0,
    }


def view_expect(good):
    w0, w1 = worker(0), worker(1)

    def row(w, r, x, stale=False):
        return (w, r, x, stale)

    old = row(w0, "group", 5)
    stale = row(w0, "group", 0, True)
    successor = row(w0, "group-r1", 7)
    known = w0 if good else None
    want = {
        "successor": [stale, successor] if good else [successor],
        "both": [row(w0, "group", 3), successor],
        "other-host": [old, row(w1, "group-r1", 7)],
        "replaced-host": [stale if good else old, row(w0 + "-replacement", "group-r1", 7)],
        "legacy": [row(known, "group", 7)],
        "opaque": [row(known, "opaque-r704", 7)],
    }
    for label in ("conflict", "unknown", "unknown-pin", "pin-conflict"):
        want[label] = [row(w1 if label == "conflict" else None, "group", 0 if good else 7, good)]
    return want


def physical(raw, report, proof):
    seen = {}
    candidate = None
    for side in ("tag", "A", "B"):
        v = probe(raw, "physical-" + side + ".json", "physical", proof[side])["value"]
        good = side == "B"
        need(
            [(row["n"], row["high"]) for row in v["scales"]] == list(SCALES),
            "incomplete SLOTS-ID physical scales",
        )
        summary = [scale(row, good) for row in v["scales"]]
        expected = view_expect(good)
        need(set(v["views"]) == set(expected), "missing SLOTS-ID ASGI view scenarios")
        counts = {}
        for key, want in expected.items():
            x = v["views"][key]
            view = x["view"]
            rows = view["rows"]
            need(
                x["calls"] == 4
                and HEX64.fullmatch(x["durable_hash"])
                and x["stored_run"] == ("opaque-r704" if key == "opaque" else "group"),
                "wrong SLOTS-ID read-only/status evidence",
            )
            got = [(z["index"], z["worker"], z["run"], z["records"], z["stale"]) for z in rows]
            need(
                got == [(i, *z) for i, z in enumerate(want)],
                "SLOTS-ID stale/live association mismatch: " + key,
            )
            tally = [len(want), sum(not z[3] for z in want), sum(z[2] for z in want)]
            need(
                [view["n"], view["active"], view["records"]] == tally,
                "SLOTS-ID operator totals mismatch",
            )
            counts[key] = tally
        seen[side] = {"scales": summary, "views": counts}
        if good:
            candidate = v
    need(
        seen["A"] == seen["tag"] and report["physical"] == seen,
        "SLOTS-ID tag/current old witness differs or stale summary",
    )
    old = probe(raw, "old-reader.json", "old-read", proof["tag"])["value"]
    expected = {
        f"scale-{s['n']}-{s['high']}": s["expected_ids"] for s in candidate["scales"][:3]
    } | {"opaque": ["opaque-r704"]}
    need(set(old) == set(expected), "missing SLOTS-ID tagged legacy reader copies")
    for name, ids in expected.items():
        row = old[name]
        need(
            row["ids"] == ids
            and row["n"] == len(ids)
            and row["original_unchanged"] is True
            and HEX64.fullmatch(row["original_sha256"])
            and HEX64.fullmatch(row["slots_sha256"]),
            "SLOTS-ID tagged legacy reader or untouched original mismatch",
        )
    need(
        report["old_reader"] == {k: [v["n"], v["slots_sha256"]] for k, v in old.items()},
        "wrong SLOTS-ID old-reader summary",
    )
    return {
        "distinct_before_after": [
            [a["distinct"], b["distinct"]]
            for a, b in zip(seen["A"]["scales"][:3], seen["B"]["scales"][:3], strict=True)
        ],
        "live_records_before_after": [
            [a["actual_records"], b["actual_records"]]
            for a, b in zip(seen["A"]["scales"][:3], seen["B"]["scales"][:3], strict=True)
        ],
        "tagged_reader_copies": 4,
        "actual_view_scenarios": len(seen["B"]["views"]),
        "r2_successor_live_records": 7,
        "packet": "SLOTS",
        "scope": "partial A0101 placement/read identity; not complete SLOTS/FENCE/OUTCOME/HA",
    }


def dispatch_order(raw, entry, seed, passnum, order_files):
    filename = f"order-{seed}-{passnum}.json"
    order_files.add(filename)
    order = get(raw, filename)
    need(
        order["schema"] == "slots-id-dispatch-v1"
        and order["seed"] == seed
        and order["pass_number"] == passnum
        and len(order["dispatch"]) == 16,
        "wrong SLOTS-ID raw dispatch receipt",
    )
    orders = ["AB" if i % 2 == 0 else "BA" for i in range(PAIRS)]
    need(
        entry["pair_orders"] == orders, "SLOTS-ID reported paired order is not balanced/alternating"
    )
    prior_stop = None
    for ordinal, v in enumerate(order["dispatch"]):
        block, offset = divmod(ordinal, 2)
        side = orders[block][offset]
        name = f"timed-{seed}-{passnum}-{block}-{side}.json"
        start = v["start_monotonic_ns"]
        stop = v["end_monotonic_ns"]
        need(
            v["ordinal"] == ordinal
            and v["block"] == block
            and v["side"] == side
            and v["raw_file"] == name
            and v["sha256"] == digest(read(raw, name)),
            "SLOTS-ID observed dispatch/order/raw receipt mismatch",
        )
        need(
            type(start) is int
            and type(stop) is int
            and 0 < start < stop
            and (prior_stop is None or prior_stop <= start),
            "SLOTS-ID overlapping, reversed or missing monotonic arm intervals",
        )
        prior_stop = stop


def summary(raw, entry, proof, seed, passnum, files, order_files):
    need(
        entry["seed"] == seed and entry["pass_number"] == passnum and entry["pairs"] == PAIRS,
        "wrong SLOTS-ID study descriptor",
    )
    rng = random.Random(seed)
    counts = [rng.randint(1, 99) for _ in range(4)]
    result_sha = digest(
        canon([(i, worker(i), f"slot-{seed}-{i}", counts[i], False) for i in range(4)])
    )
    pairs = []
    for i in range(PAIRS):
        sides = {}
        # File names bind pair, arm, seed and study. Confirm actual payload identity.
        for side in ("A", "B"):
            name = f"timed-{seed}-{passnum}-{i}-{side}.json"
            files.add(name)
            v = probe(raw, name, "timing", proof[side])
            data = v["value"]
            need(
                data["seed"] == seed and set(data["profiles"]) == set(PROFILES),
                "wrong SLOTS-ID seed or incomplete profile",
            )
            for z in data["profiles"].values():
                need(
                    len(z["ns"]) == 5
                    and all(type(n) is int and n > 0 for n in z["ns"])
                    and type(z["warm_ns"]) is int
                    and z["warm_ns"] > 0
                    and z["rpc_per_get"] == 4
                    and z["total"] == sum(counts)
                    and z["result_sha256"] == result_sha,
                    "wrong or missing equal-work SLOTS-ID consumer/timer",
                )
            sides[side] = v
        pairs.append(sides)
    dispatch_order(raw, entry, seed, passnum, order_files)
    computed = {}
    for label in PROFILES:
        samples = {
            side: [n for pair in pairs for n in pair[side]["value"]["profiles"][label]["ns"]]
            for side in ("A", "B")
        }
        ratios = [
            statistics.median(p["B"]["value"]["profiles"][label]["ns"])
            / statistics.median(p["A"]["value"]["profiles"][label]["ns"])
            for p in pairs
        ]
        row = {
            side: {
                "p50_ms": statistics.median(v) / 1e6,
                "p95_ms": sorted(v)[math.ceil(0.95 * len(v)) - 1] / 1e6,
                "n": len(v),
            }
            for side, v in samples.items()
        }
        computed[label] = row | {
            "paired_B_over_A": statistics.median(ratios),
            "paired_ratios": ratios,
        }
    memory = {
        side: {
            k: statistics.median(
                p[side]["peak_rss_kib"] if k == "peak_rss_kib" else p[side]["endpoint_kib"][k]
                for p in pairs
            )
            for k in ("peak_rss_kib", "Rss", "Pss")
        }
        for side in ("A", "B")
    }
    triggers = [k for k in PROFILES if computed[k]["paired_B_over_A"] > 1.05]
    need(
        entry["profiles"] == computed
        and entry["memory_kib"] == memory
        and entry["triggers"] == triggers,
        "SLOTS-ID summary/trigger not derived from raw",
    )
    return set(triggers)


def timing(raw, report, proof):
    studies = report["timing"]
    need(set(studies) == {str(s) for s in SEEDS}, "incomplete SLOTS-ID seed census")
    files = set()
    order_files = set()
    risks = {}
    for seed in SEEDS:
        x = studies[str(seed)]
        first = summary(raw, x["initial"], proof, seed, 1, files, order_files)
        repeat = x["repeat"]
        need(bool(repeat) == bool(first), "missing or unauthorized SLOTS-ID repeat")
        again = summary(raw, repeat, proof, seed, 2, files, order_files) if repeat else set()
        need(x["persistent"] == sorted(first & again), "SLOTS-ID persistent adverse signals lost")
        risks[str(seed)] = {
            "initial": sorted(first),
            "persistent": sorted(first & again),
            "repeat_only": sorted(again - first),
        }
    need({p.name for p in raw.glob("timed-*.json")} == files, "missing or extra SLOTS-ID timed arm")
    need(
        {p.name for p in raw.glob("order-*.json")} == order_files,
        "missing or extra SLOTS-ID dispatch-order ledger",
    )
    return {
        "seeds": list(SEEDS),
        "timed_arms": len(files),
        "paired_profiles_per_seed": list(PROFILES),
        "timing_risks": risks,
        "performance_disposition": "review-required"
        if any(any(v.values()) for v in risks.values())
        else "no-initial-threshold-trigger",
    }


def verify_slots(evidence, d, baseline, candidate, anchor):
    report = get(evidence, "slots-id-complete.json")
    raw = evidence / "slots-id"
    need(
        report["status"] == "physical-and-equal-work-studies-complete-not-automatic-approval",
        "SLOTS-ID completion not scoped",
    )
    raw_manifest(raw, report["raw_sha256"])
    expected = {
        "A": [d["baseline"], d["baseline_tree"]],
        "B": [d["merge"], d["candidate_tree"]],
        "tag": [PIN, TREE],
    }
    prov = get(raw, "provenance.json")
    need(
        report["sources"] == expected and prov["context"] == d,
        "SLOTS-ID source/context receipt drift",
    )
    fixture = digest((candidate / "tests/unit/test_slot_identity.py").read_bytes())
    proof = {
        side: {"ref": expected[side], "modules": file_hashes(root, MODULES), "fixture": fixture}
        for side, root in (("A", baseline), ("B", candidate), ("tag", anchor))
    }
    need(
        prov["sources"] == proof and prov["harness"] == file_hashes(candidate, HARNESS),
        "SLOTS-ID module/fixture/harness fingerprint drift",
    )
    xml_census(raw, report, candidate)
    return {
        "focused_tests": 368,
        "focal_tests": 34,
        **physical(raw, report, proof),
        **timing(raw, report, proof),
    }
