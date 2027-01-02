"""Independent data-only adverse controls for exact A0290 qualification."""

import copy
import unittest
from pathlib import Path

from guard import digest
from local_empty_guide import INSERT, INSERT_OFFSET, project_local_guide
from local_empty_stability_gate import (
    PROFILES,
    SEEDS,
    enc,
    verify_timings,
    verify_trace,
)
from recipes import LOCAL_EMPTY_PACKET, LOCAL_EMPTY_SCOPE, LOCAL_EMPTY_STABILITY

ROOT = Path(__file__).resolve().parents[3]
GUIDE = (ROOT / "docs/connectors.md").read_bytes()


def context():
    return {
        "mode": "parent",
        "registered_work": [],
        "active_adapters": ["S3-ADVISORY", "PARQUET-PART-ADVISORY", LOCAL_EMPTY_STABILITY],
        "packet_scopes": {
            "S3-ADVISORY": {
                "packet": "N-CLOUD.s3-sink",
                "scope": "partial A0617 L017 advisory lint/docs only; not runtime naming or provider delivery",
            },
            "PARQUET-PART-ADVISORY": {
                "packet": "CODEC-CONTRACT.parquet-serializer",
                "scope": "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change",
            },
            LOCAL_EMPTY_STABILITY: {"packet": LOCAL_EMPTY_PACKET, "scope": LOCAL_EMPTY_SCOPE},
        },
    }


def synthetic_timing():
    # Deliberately data-only gate fixtures, never actual qualification receipts.
    expected = {(seed, p): [] for seed in SEEDS for p in PROFILES}
    pairs = []
    arms = []
    for seed in SEEDS:
        for p in PROFILES:
            for rep in range(7):
                for mode in ("ab", "aa") if (seed + rep) % 2 else ("aa", "ab"):
                    order = "AB" if (rep + seed + (mode == "aa")) % 2 else "BA"
                    pair = {"seed": seed, "profile": p, "rep": rep, "mode": mode, "order": order}
                    for pos, label in enumerate(order):
                        base = (
                            1001000000
                            if p in ("empty", "all-young", "positive", "mixed")
                            else 1000000
                        )
                        w = (
                            1000000
                            if mode == "ab" and label == "B" and p in ("empty", "all-young")
                            else base
                        )
                        x = {
                            "seed": seed,
                            "profile": p,
                            "rep": rep,
                            "mode": mode,
                            "arm": label,
                            "position": pos,
                            "wall_ns": w,
                            "cpu_ns": 1000000,
                            "files": 0,
                            "result_sha256": digest(enc([])),
                        }
                        pair[label] = x
                        arms.append(x)
                    pairs.append(pair)
    return expected, pairs, arms


def timing_change(pairs, predicate, fn):
    # Shared fixture dictionaries permit controlled consistent pair+arm mutation.
    for p in pairs:
        if predicate(p):
            fn(p["B"])


class LocalAdapterTests(unittest.TestCase):
    def test_exact_cumulative_guide(self):
        old = project_local_guide(GUIDE, context())
        self.assertEqual(old, GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :])

    def test_old_scope_passthrough_without_marker(self):
        c = context()
        c["active_adapters"].remove(LOCAL_EMPTY_STABILITY)
        c["packet_scopes"].pop(LOCAL_EMPTY_STABILITY)
        old = GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :]
        self.assertEqual(project_local_guide(old, c), old)

    def test_child_cannot_project_cumulative_guide(self):
        c = context()
        c["mode"] = "child"
        c["registered_work"] = [LOCAL_EMPTY_PACKET]
        with self.assertRaisesRegex(ValueError, "cumulative"):
            project_local_guide(GUIDE, c)

    def test_wrong_or_spoofed_scope_rejected(self):
        for mutate in (
            lambda c: c["packet_scopes"][LOCAL_EMPTY_STABILITY].update(scope="partial arbitrary"),
            lambda c: c["active_adapters"].append(LOCAL_EMPTY_STABILITY),
            lambda c: c["packet_scopes"].pop(LOCAL_EMPTY_STABILITY),
            lambda c: c["active_adapters"].remove("PARQUET-PART-ADVISORY"),
        ):
            c = context()
            mutate(c)
            with self.assertRaises(ValueError):
                project_local_guide(GUIDE, c)

    def test_guide_only_exact_full_bytes_and_one_insertion(self):
        for data in (
            GUIDE + b"x",
            GUIDE.replace(INSERT, INSERT + INSERT),
            GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :],
            GUIDE.replace(b"Local source, an empty", b"Local source, a blank"),
        ):
            with self.assertRaises(ValueError):
                project_local_guide(data, context())

    def test_empty_trace_1_and_30_no_second_stats(self):
        for arm in ("A", "B"):
            for seconds in (1, 30):
                x = {
                    "arm": arm,
                    "profile": "empty",
                    "configured_seconds": seconds,
                    "structural_only": seconds == 30,
                    "counts": {"initial_stat": 1, "glob_calls": 1},
                    "sort_input": [0],
                    "sleep": (
                        [{"requested": seconds, "elapsed_ms": None if seconds == 30 else 1000.0}]
                        if arm == "A"
                        else []
                    ),
                    "initial_names": [[]],
                    "ordered": [],
                }
                verify_trace(x, arm, "empty", seconds, [], [])
                bad = copy.deepcopy(x)
                bad["counts"]["after_stat"] = 1
                with self.assertRaises(ValueError):
                    verify_trace(bad, arm, "empty", seconds, [], [])

    def test_positive_trace_requires_both_observations_and_real_wait(self):
        values = [{"receipt": i} for i in range(4)]
        fixture = [f"part-{i}" for i in range(4)]
        x = {
            "arm": "B",
            "profile": "positive",
            "configured_seconds": 1,
            "structural_only": False,
            "counts": {
                "initial_stat": 5,
                "glob_calls": 1,
                "glob_results": 4,
                "initial_is_file": 4,
                "before_stat": 4,
                "after_stat": 4,
            },
            "sort_input": [4],
            "sleep": [{"requested": 1, "elapsed_ms": 1000.1}],
            "initial_names": [fixture],
            "ordered": values,
        }
        verify_trace(x, "B", "positive", 1, values, fixture)
        for key, val in (
            ("sleep", []),
            ("ordered", values[:-1]),
            ("initial_names", [fixture[::-1]]),
        ):
            y = copy.deepcopy(x)
            y[key] = val
            with self.assertRaises(ValueError):
                verify_trace(y, "B", "positive", 1, values, fixture)

    def test_exact_frozen_timing_data(self):
        e, p, a = synthetic_timing()
        v = verify_timings(p, a, e)
        self.assertEqual(v["pairs"], 252)
        self.assertTrue(all(x["pass"] for x in v["gates"].values()))

    def test_missing_duplicate_or_wrong_sequence_rejected(self):
        e, p, a = synthetic_timing()
        for q, b in ((p[:-1], a), (p, a[:-1]), (p, a[:-1] + [a[0]]), (p[::-1], a)):
            with self.assertRaises(ValueError):
                verify_timings(q, b, e)

    def test_wrong_order_or_physical_digest_rejected(self):
        e, p, a = synthetic_timing()
        p[0]["order"] = "BA" if p[0]["order"] == "AB" else "AB"
        with self.assertRaises(ValueError):
            verify_timings(p, a, e)
        e, p, a = synthetic_timing()
        p[0]["A"]["result_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            verify_timings(p, a, e)

    def test_primary_timing_failure_rejected_without_reroll(self):
        e, p, a = synthetic_timing()
        timing_change(
            p,
            lambda q: q["mode"] == "ab" and q["profile"] == "empty",
            lambda b: b.update(wall_ns=900000000),
        )
        with self.assertRaisesRegex(ValueError, "timing gate failed"):
            verify_timings(p, a, e)

    def test_repeatable_control_regression_rejected(self):
        e, p, a = synthetic_timing()
        timing_change(
            p,
            lambda q: q["mode"] == "ab" and q["profile"] == "default",
            lambda b: b.update(wall_ns=3000000),
        )
        with self.assertRaisesRegex(ValueError, "timing gate failed"):
            verify_timings(p, a, e)


if __name__ == "__main__":
    unittest.main(verbosity=2)
