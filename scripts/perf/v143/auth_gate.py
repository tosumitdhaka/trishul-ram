"""Independent receipt/provenance census for the dedicated AUTH job.
The case adapter owns the consumer oracle; this gate does not replace it or
turn reproducible performance warnings into acceptance.
"""

import json
import math
import re
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, need

BACKENDS = ("sqlite", "postgresql")
CASES = frozenset(
    {
        "admin_count",
        "admin_page0",
        "admin_page7000",
        "broad_count",
        "broad_page0",
        "broad_page7000",
        "explicit_count",
        "explicit_page0",
        "explicit_page2",
        "queue_admin_count",
        "queue_admin_page0",
        "queue_admin_page300",
        "queue_admin_page40",
        "queue_sparse_count",
        "queue_sparse_page0",
        "queue_sparse_page300",
        "queue_sparse_page40",
        "sparse_count",
        "sparse_csv0",
        "sparse_csv2",
        "sparse_csv4",
        "sparse_page0",
        "sparse_page2",
        "sparse_page4",
        "sparse_page6",
    }
)
PROVENANCE = (
    "mode",
    "base",
    "head",
    "merge",
    "pr",
    "run",
    "attempt",
    "baseline",
    "baseline_tree",
    "candidate_tree",
)
HEX64 = re.compile(r"[0-9a-f]{64}")
SCHEMA = re.compile(r"auth_bench_[0-9a-f]{32}")
TESTS = {
    f"{prefix}[{backend}-{identity}]"
    for backend in BACKENDS
    for prefix, ids in (
        ("test_old_scoped_rows_page_count_and_csv", ("bounded-name-filter", "streamed-scope")),
        ("test_queue_cutoff_precision_and_ties", ("finite-scope", "streamed-scope")),
    )
    for identity in ids
}


def receipt_file(root, name):
    p = root / name
    need(p.is_file() and not p.is_symlink(), "missing mandatory AUTH receipt: " + name)
    return p.read_bytes()


def read_json(root, name):
    return json.loads(receipt_file(root, name))


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def raw_census(root, name, backends, study, d, schemas):
    payload = receipt_file(root, name)
    records = [json.loads(line) for line in payload.splitlines()]
    want = {(b, i, s) for b in backends for i in range(8) for s in ("A", "B")}
    seen = set()
    fixtures = {}
    expected = {"A": [d["baseline"], d["baseline_tree"]], "B": [d["merge"], d["candidate_tree"]]}
    for row in records:
        b = row["backend"]
        backend = b["backend"]
        block = row["block"]
        side = row["side"]
        item = (backend, block, side)
        need(
            type(block) is int and item in want and item not in seen and row["study"] == study,
            "duplicate, wrong or extra AUTH trial",
        )
        seen.add(item)
        need(row["source"] == expected[side], "AUTH trial source/tree drift")
        if backend == "postgresql":
            schema = b["schema"]
            need(
                b["database"] == "tram_auth_history_test"
                and b["version"].startswith("PostgreSQL 17.")
                and SCHEMA.fullmatch(schema)
                and schema not in schemas,
                "wrong/reused AUTH PostgreSQL identity",
            )
            schemas.add(schema)
        else:
            need(
                b["file"] == "history.sqlite" and bool(b["version"]),
                "wrong disposable SQLite identity",
            )
        modules = row["modules"]
        need(
            "tram/api/routers/runs.py" in modules
            and "tram/pipeline/manager.py" in modules
            and all(HEX64.fullmatch(x) for x in modules.values()),
            "missing AUTH imported blob evidence",
        )
        fixture = row["fixtures"]
        need(
            set(fixture) == {"queue", "terminal"}
            and all(HEX64.fullmatch(x) for x in fixture.values()),
            "wrong AUTH fixture digest",
        )
        fixtures[item] = fixture
        need(set(row["cases"]) == CASES, "missing AUTH endpoint profile")
        for key, result in row["cases"].items():
            need(
                len(result["samples_ns"]) == 6
                and all(positive(x) for x in result["samples_ns"])
                and result["probe"]["history_statements"] > 0,
                "missing AUTH measured/probe observations: " + key,
            )
            # Exact old-red allowance belongs to the reviewed adapter, not this receipt gate.
            need(
                "actual" in result and "expect" in result and "required_observed" in result,
                "missing AUTH consumer observations",
            )
    need(seen == want, "incomplete AUTH paired raw census")
    need(
        all(fixtures[b, i, "A"] == fixtures[b, i, "B"] for b in backends for i in range(8)),
        "different A/B AUTH fixture",
    )
    return digest(payload), fixtures


def ratios(summary, backends):
    need(set(summary) == set(backends), "missing AUTH backend summary")
    result = {}
    for b in backends:
        need(set(summary[b]) == CASES, "missing AUTH profile summary")
        result[b] = {}
        for label, row in summary[b].items():
            equal = row["equal_consumer_work"]
            ratio = row["paired_median_B_over_A"]
            need(
                type(equal) is bool
                and ((equal and positive(ratio)) or (not equal and ratio is None)),
                "AUTH ratio for unequal work or missing valid paired ratio",
            )
            result[b][label] = ratio
    return result


def verify_auth(root, d):
    design = read_json(root, "auth-design.json")
    report = read_json(root, "auth-report.json")
    proof = {key: d[key] for key in PROVENANCE}
    need(
        design["provenance"] == report["provenance"] == proof and design["anchor"] == [PIN, TREE],
        "AUTH source/tag/job provenance mismatch",
    )
    need(
        design["blocks"] == 8
        and design["reps"] == 6
        and design["warmups_per_block"] == 1
        and design["backends"] == list(BACKENDS),
        "AUTH study design drift",
    )
    xml = ET.fromstring(receipt_file(root, "auth-focused.xml"))
    tested = list(xml.iter("testcase"))
    need(
        len(tested) == 8
        and {c.get("name") for c in tested} == TESTS
        and not any(list(c) for c in tested)
        and report["tested"] == sorted(TESTS),
        "missing/duplicate/skipped/failed AUTH focused tests",
    )
    schemas = set()
    raw_sha, fixtures = raw_census(root, "auth-raw.jsonl", BACKENDS, "initial", d, schemas)
    need(raw_sha == report["raw_sha256"], "stale AUTH initial raw digest")
    first = ratios(report["summary"], BACKENDS)
    triggers = {
        b: sorted(k for k, r in first[b].items() if r is not None and r > 1.05)
        for b in BACKENDS
        if any(r is not None and r > 1.05 for r in first[b].values())
    }
    plan = read_json(root, "auth-repeat-plan.json")
    repeat = report["repeat"]
    selected = [b for b in BACKENDS if b in triggers]
    need(
        plan["raw_sha256"] == raw_sha
        and plan["triggered_profiles"] == repeat["triggered_profiles"] == triggers
        and plan["backends"] == repeat["backends"] == selected
        and plan["max_studies_per_backend"] == 2
        and plan["same_blocks_and_seeds"] is True
        and plan["threshold"] == 1.05,
        "wrong AUTH one-repeat plan",
    )
    need(repeat["arm_receipts"] == 16 * len(selected), "wrong AUTH repeat arm count")
    again = ratios(repeat["summary"], selected)
    if selected:
        repeat_sha, repeat_fixtures = raw_census(
            root, "auth-repeat-raw.jsonl", selected, "repeat", d, schemas
        )
        need(
            repeat["raw_sha256"] == repeat_sha
            and all(fixtures[k] == v for k, v in repeat_fixtures.items()),
            "AUTH repeat changed fixture or raw digest",
        )
    else:
        need(
            repeat["raw_sha256"] is None and not (root / "auth-repeat-raw.jsonl").exists(),
            "unexpected AUTH repeat",
        )
    pending = []
    disposition = repeat["disposition"]
    need(set(disposition) == set(selected), "missing AUTH repeat disposition")
    for b in selected:
        need(set(disposition[b]) == CASES, "missing AUTH repeated profile disposition")
        for k, after in again[b].items():
            before = first[b][k]
            need((before is None) == (after is None), "AUTH repeat changed work comparability")
            if before is None:
                status = "incorrect-to-correct; no speed comparison"
            elif before > 1.05 and after > 1.05:
                status = "persistent-adverse-review-required"
            elif before > 1.05:
                status = "initial-trigger-not-reproduced; review both sets"
            elif after > 1.05:
                status = "repeat-only-adverse-review-required"
            else:
                status = "neither-study-triggered"
            observed = disposition[b][k]
            need(
                observed["initial_paired_B_over_A"] == before
                and observed["repeat_paired_B_over_A"] == after
                and observed["status"] == status,
                "AUTH repeat disposition mismatch",
            )
            if status in {
                "persistent-adverse-review-required",
                "repeat-only-adverse-review-required",
            }:
                pending.append(f"{b}/{k}")
    need(
        sorted(repeat["pending_adverse_profiles"]) == sorted(pending),
        "AUTH unresolved review signals lost",
    )
    need(
        report["performance_disposition"]
        == ("review-required" if selected else "no-initial-threshold-trigger"),
        "AUTH benchmark disposition incorrectly approved",
    )
    return {
        "focused_tests": 8,
        "initial_arms": 32,
        "repeat_arms": 16 * len(selected),
        "pending_adverse_profiles": pending,
        "performance_disposition": report["performance_disposition"],
    }
