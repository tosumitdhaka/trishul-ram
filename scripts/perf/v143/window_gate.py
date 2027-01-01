"""Independent receipt verification for the bounded WINDOW recipe.

No timing evidence from the unequal legacy collision earns speed credit.
Default adverse phase signals (including repeat-only) remain review decisions.
"""

import json
import math
import re
import statistics
from collections import Counter
from xml.etree import ElementTree as ET

from guard import PIN, TREE, canon, digest, need

SEEDS = (42, 143, 1143)
PAIRS = 8
LIMIT = 1.05
TEST_COUNTS = {
    "test_window_aggregate_structured": 47,
    "test_rest_local_part_identity": 58,
    "test_controller_lifecycle": 12,
    "test_controller_worker_w12": 10,
    "test_executor_stateful_w11": 16,
    "test_transform_perf_parity": 9,
    "test_transform_state": 24,
    "test_v111_release_gate_hardening": 17,
    "test_window_aggregate": 34,
    "test_window_aggregate_ordering": 14,
}
STAGES = ("apply", "serialize", "hydrate", "watermark", "whole")
UNITS = ("cpu_ns", "wall_ns")
MEMORY = ("process_peak_rss_kib", "end_rss_kib", "end_pss_kib", "state_bytes")
MODULES = ("case_window.py", "test_window_adapter.py", "window_probe.py")
SCOPE = {
    "checkpoint",
    "delete",
    "distributed",
    "escaped",
    "glob",
    "mixed",
    "mmap",
    "move",
    "remote-adapter-sink",
    "remote-adapter-source",
}
HEX64 = re.compile(r"[0-9a-f]{64}")


def verified_files(root, manifest):
    need(root.is_dir() and not root.is_symlink(), "missing WINDOW raw directory")
    paths = list(root.rglob("*"))
    need(not any(p.is_symlink() for p in paths), "unexpected WINDOW raw alias")
    actual = {str(p.relative_to(root)): digest(p.read_bytes()) for p in paths if p.is_file()}
    need(actual == manifest, "missing, unexpected or stale WINDOW raw evidence")
    return actual


def read(root, name):
    p = root / name
    need(p.is_file() and not p.is_symlink(), "missing WINDOW receipt: " + name)
    return p.read_bytes()


def get(root, name):
    return json.loads(read(root, name))


def test_census(root, report, candidate):
    need(report["tests"] == TEST_COUNTS, "wrong WINDOW required test counts")
    hashes = {k: digest((candidate / "tests/unit" / (k + ".py")).read_bytes()) for k in TEST_COUNTS}
    need(hashes == report["test_file_sha256"], "WINDOW tested file fingerprint mismatch")
    ts = list(ET.fromstring(read(root, "tests.xml")).iter("testcase"))
    seen = set()
    counts = Counter()
    for case in ts:
        cls = case.get("classname", "")
        name = case.get("name")
        found = set(cls.split(".")) & TEST_COUNTS.keys()
        need(
            len(found) == 1
            and name
            and (cls, name) not in seen
            and not any(case.find(x) is not None for x in ("failure", "error", "skipped")),
            "missing, duplicate, unexpected or failed WINDOW JUnit test",
        )
        seen.add((cls, name))
        counts[next(iter(found))] += 1
    need(dict(counts) == TEST_COUNTS and len(seen) == 241, "incomplete WINDOW 241-test gate")
    controls = read(root, "oracle-controls.log").decode()
    need(
        "Ran 4 tests" in controls and controls.rstrip().endswith("OK"),
        "WINDOW oracle controls missing or failed",
    )


def typed_rows(v):
    return canon(v)


def physical(root, report):
    p = report["physical"]
    need(
        set(p) == {"anchor", "baseline", "candidate"} and p["anchor"] == p["baseline"],
        "WINDOW old-red changed",
    )
    A = ("a\x1fb", "c")
    B = ("a", "b\x1fc")

    def expected(row):
        group, count, total, first, last, minute = row
        return {
            "a": group[0],
            "b": group[1],
            "rows": count,
            "total": float(total),
            "first": first,
            "last": last,
            "sample_count": count,
            "window_complete": True,
            "window_start": f"2025-01-01T00:0{minute}:00Z",
            "window_end": f"2025-01-01T00:0{minute + 1}:00Z",
        }

    old = [expected(x) for x in ((A, 2, 32, 11, 21, 0), (B, 2, 34, 22, 12, 1))]
    new = [
        expected(x)
        for x in (
            (B, 1, 21, 21, 21, 0),
            (A, 1, 11, 11, 11, 0),
            (B, 1, 22, 22, 22, 1),
            (A, 1, 12, 12, 12, 1),
        )
    ]
    for label, result in p.items():
        required = new if label == "candidate" else old
        need(
            get(root, label + "-physical.json") == result
            and typed_rows(result["completed"]) == typed_rows(required),
            "WINDOW typed consumer witness mismatch: " + label,
        )
        path = root / label
        cli = read(path, "cli-output.json")
        need(
            digest(cli) == result["cli_sha256"]
            and typed_rows(json.loads(cli)) == typed_rows(required),
            "WINDOW CLI consumer bytes differ",
        )
        complete = list(path.glob("2-actual-*.json"))
        partial = list(path.glob("3-actual-*.json"))
        need(
            len(complete) == len(partial) == 1
            and typed_rows(json.loads(complete[0].read_bytes())) == typed_rows(required),
            "WINDOW physical output count/order drift",
        )
        p_rows = json.loads(partial[0].read_bytes())
        need(
            len(p_rows) == 1
            and p_rows[0]["total"] == 100
            and p_rows[0]["rows"] == 1
            and result["partial_count"] == 1
            and result["repeat_count"] == 0,
            "WINDOW partial flush/repeat drift",
        )
        states = [read(path, f"state-{i}.json") for i in range(1, 5)]
        rows = [read(path, f"row-{i}.json") for i in range(1, 5)]
        need(
            [digest(x) for x in states] == result["state_sha256"]
            and [len(x) for x in states] == result["state_bytes"]
            and [json.loads(x)["revision"] for x in rows] == result["revision"]
            and states[2] == states[3]
            and rows[2] == rows[3],
            "WINDOW unchanged repeat state/row not proven",
        )
    need(
        p["candidate"]["dst_and_missing_null"] == p["anchor"]["dst_and_missing_null"],
        "WINDOW DST/null drift",
    )
    need(
        set(report["scope"]) == SCOPE and len(report["scope"]) == len(SCOPE),
        "WINDOW required scope refusals missing",
    )
    need(
        report["legacy_injection"]["legacy_state_sha256"] == p["anchor"]["state_sha256"][0]
        and report["legacy_injection"]["status"] == "failed"
        and report["legacy_injection"]["preserved_revision"] == 0,
        "WINDOW legacy restore refusal missing",
    )
    tails = report["rejected_file_and_recovery"]
    need(set(tails) == {"overflow", "bad-timestamp"}, "WINDOW rejection/recovery cases missing")
    for cause, recovered in (("overflow", 3), ("bad-timestamp", 5)):
        t = tails[cause]
        before = read(root, cause + "/state-before.json")
        after = read(root, cause + "/state-after.json")
        need(
            before == after
            and digest(before) == t["prior_state_sha256"]
            and digest(read(root, cause + "/input-bad.json")) == t["bad_file_sha256"]
            and t["failure"]["status"] == "failed"
            and t["failure"]["records_out"] == 0
            and t["files_after_failure"] == []
            and t["revision_before_after"] == 0
            and t["recovered_rows"] == recovered,
            "WINDOW failed-tail state or recovery mismatch",
        )
    return {
        "legacy_completed_groups": 2,
        "structured_completed_groups": 4,
        "default_collision_fixed": False,
    }


def stats(xs):
    m = statistics.median(xs)
    return {
        "median": m,
        "MAD": statistics.median(abs(x - m) for x in xs),
        "min": min(xs),
        "max": max(xs),
    }


def positive(x):
    return type(x) in (float, int) and math.isfinite(x) and x > 0


def equal_work(a, b, seed, mode):
    for val, expected_mode in ((a, "legacy"), (b, mode)):
        need(
            val["seed"] == seed
            and val["mode"] == expected_mode
            and (val["rows"], val["groups"]) == (10000, 1300)
            and all(
                HEX64.fullmatch(val[k])
                for k in ("fixture_sha256", "ordered_output_sha256", "state_sha256")
            )
            and all(positive(val[k]) for k in MEMORY),
            "wrong WINDOW arm workload or resource receipt",
        )
        need(
            set(val["timing"]) == set(STAGES)
            and all(positive(val["timing"][stage][u]) for stage in STAGES for u in UNITS),
            "missing WINDOW phase measurement",
        )
    need(
        a["fixture_sha256"] == b["fixture_sha256"]
        and a["ordered_output_sha256"] == b["ordered_output_sha256"],
        "unequal WINDOW timed consumer work",
    )
    if mode == "legacy":
        need(
            (a["state_sha256"], a["state_bytes"]) == (b["state_sha256"], b["state_bytes"]),
            "WINDOW default state parity",
        )
    else:
        need(a["state_sha256"] != b["state_sha256"], "WINDOW explicit encoding cost not exercised")


def verify_study(root, entry, seed, mode, attempt):
    filename = f"{mode}-{seed}-{attempt}.jsonl"
    need(entry["raw"] == filename and entry["pairs"] == PAIRS, "wrong WINDOW study descriptor")
    records = [json.loads(line) for line in read(root, filename).splitlines()]
    need(
        len(records) == PAIRS + 1
        and set(records[0]) == {"warmups"}
        and len(records[0]["warmups"]) == 2,
        "missing WINDOW warmup or pairs",
    )
    a, b = records[0]["warmups"]
    equal_work(a, b, seed, mode)
    warms = {"A": a, "B": b}
    need(
        entry["fixture_sha256"] == a["fixture_sha256"]
        and entry["ordered_output_sha256"] == a["ordered_output_sha256"],
        "WINDOW study summary work mismatch",
    )
    pairs = []
    for i, row in enumerate(records[1:]):
        order = ["A", "B"] if (i % 2 == 0) == (seed != 143) else ["B", "A"]
        need(
            row["index"] == i and row["order"] == order and set(row["runs"]) == {"A", "B"},
            "misordered WINDOW pair",
        )
        v = row["runs"]
        equal_work(v["A"], v["B"], seed, mode)
        for side in ("A", "B"):
            need(
                all(
                    v[side][k] == warms[side][k]
                    for k in (
                        "fixture_sha256",
                        "ordered_output_sha256",
                        "state_sha256",
                        "state_bytes",
                    )
                ),
                "WINDOW repetition work drift",
            )
        pairs.append(v)
    actual = {}
    for stage in STAGES:
        for unit in UNITS:
            x = [p["A"]["timing"][stage][unit] for p in pairs]
            y = [p["B"]["timing"][stage][unit] for p in pairs]
            actual[stage + "/" + unit] = {
                "baseline": stats(x),
                "candidate": stats(y),
                "paired_B_over_A": stats([n / d for n, d in zip(y, x, strict=True)]),
            }
    memory = {k: {side: stats([p[side][k] for p in pairs]) for side in ("A", "B")} for k in MEMORY}
    triggers = [k for k, v in actual.items() if v["paired_B_over_A"]["median"] > LIMIT]
    need(
        entry["summary"] == actual
        and entry["memory"] == memory
        and entry["trigger_metrics"] == triggers,
        "WINDOW reported medians/MAD or trigger not derived from raw",
    )
    return triggers


def benchmarks(root, report):
    need(
        report["seeds"] == list(SEEDS)
        and report["pairs_per_seed"] == PAIRS
        and report["one_warmup_per_arm"] is True
        and set(report["benchmark"]) == {str(s) for s in SEEDS},
        "WINDOW predeclared seed/repetition census",
    )
    used = set()
    fixtures = set()
    adverse = {}
    cost = {}
    for seed in SEEDS:
        e = report["benchmark"][str(seed)]
        need(get(root, f"estimates-{seed}.json") == e, "WINDOW summary evidence drift")
        first = e["default"]
        rep = e["default_repeat"]
        v2 = e["explicit_v2_cost"]
        initial = set(verify_study(root, first, seed, "legacy", 1))
        used.add(first["raw"])
        need(bool(rep) == bool(initial), "WINDOW repeat required once iff initial default adverse")
        again = set()
        if rep:
            again = set(verify_study(root, rep, seed, "legacy", 2))
            used.add(rep["raw"])
            need(
                rep["fixture_sha256"] == first["fixture_sha256"]
                and rep["ordered_output_sha256"] == first["ordered_output_sha256"],
                "WINDOW repeated study changed fixture/consumer",
            )
        verify_study(root, v2, seed, "v2", 1)
        used.add(v2["raw"])
        need(
            first["fixture_sha256"] == v2["fixture_sha256"]
            and first["ordered_output_sha256"] == v2["ordered_output_sha256"],
            "WINDOW explicit cost work differs from successful legacy",
        )
        fixtures.add(first["fixture_sha256"])
        need(
            e["repeated_default_adverses"] == sorted(initial & again),
            "WINDOW persistent default signals lost",
        )
        adverse[str(seed)] = {
            "initial": sorted(initial),
            "persistent": sorted(initial & again),
            "repeat_only": sorted(again - initial),
        }
        cost[str(seed)] = {
            "whole_cpu_paired_B_over_A": v2["summary"]["whole/cpu_ns"]["paired_B_over_A"]["median"],
            "state_bytes_A": v2["memory"]["state_bytes"]["A"]["median"],
            "state_bytes_B": v2["memory"]["state_bytes"]["B"]["median"],
        }
    need(
        len(fixtures) == 3 and {p.name for p in root.glob("*.jsonl")} == used,
        "WINDOW missing/distinct seeds or unexpected extra studies",
    )
    return {
        "seeds": list(SEEDS),
        "paired_studies": len(used),
        "default_phase_adverse": adverse,
        "performance_disposition": "review-required"
        if any(any(v.values()) for v in adverse.values())
        else "no-default-threshold-trigger",
        "explicit_structured_v2_cost_only": cost,
    }


def verify_window(evidence, d, candidate):
    report = get(evidence, "window-complete.json")
    root = evidence / "window"
    need(
        report["status"] == "bounded-local-correctness-and-trials-complete-not-release-acceptance",
        "wrong WINDOW completion boundary",
    )
    verified_files(root, report["raw_sha256"])
    want = {
        "anchor": [PIN, TREE],
        "baseline": [d["baseline"], d["baseline_tree"]],
        "candidate": [d["merge"], d["candidate_tree"]],
    }
    p = get(root, "provenance.json")
    need(
        report["sources"] == p["source"] == want and p["context"] == d,
        "WINDOW source/context receipt drift",
    )
    need(
        p["harness_sha256"]
        == {
            name: digest((candidate / "scripts/perf/v143" / name).read_bytes()) for name in MODULES
        },
        "WINDOW harness fingerprint mismatch",
    )
    test_census(root, report, candidate)
    return {"focused_tests": 241, **physical(root, report), **benchmarks(root, report)}
