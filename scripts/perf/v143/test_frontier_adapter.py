"""Fail-closed R3 receipt controls; fabricated unit fixtures only, never product evidence."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from frontier_gate import (
    TEST_IDS,
    TESTS,
    WITNESSES,
    check_physical,
    encode,
    expected_orders,
    hashes,
    oracle,
    repeat_check,
    study_summary,
    test_census,
    validate_arm,
    validate_witness,
)
from guard import digest

PROFILE = (1000, "auto-managed", "busy")
A = dict(commit="a" * 40, tree="b" * 40, source_sha256="a" * 64, source_blob="c" * 40)
B = dict(commit="b" * 40, tree="c" * 40, source_sha256="b" * 64, source_blob="d" * 40)
SOURCES = {"baseline": A, "candidate": B}
SDK = "test-only"


def seal(arm, side=None, launch=None):
    """Unit fixture producer envelope; re-seal negative fields to exercise semantic validation."""
    side = side or arm["probe_side"]
    launch = launch if launch is not None else arm["pid"] * 100_000_000_000 + 100
    arm.update(probe_side=side, probe_begin_ns=launch + 1, probe_finish_ns=launch + 10_000_000_000)
    arm["stderr"] = ""
    stdout = encode({k: v for k, v in arm.items() if k not in ("producer", "stderr")}) + b"\n"
    arm["producer"] = dict(
        side=side, pid=arm["pid"], launch_ns=launch, return_ns=launch + 10_000_000_001,
        returncode=0, stdout_sha256=digest(stdout), stdout_bytes=len(stdout),
        stderr_sha256=digest(b""), stderr_bytes=0,
    )
    return arm


def mock_arm(seed=42, side="A", pid=1, profile=PROFILE, slowdown=1):
    expected = oracle(profile, seed)
    auto = profile[1].startswith("auto")
    frontier = dict(read_min_keys=0, observed_entries=0, tombstone_entries=0, frontiers=0,
                    ooo=0, pending=0, deep_bytes=384)
    if auto and side == "A":
        frontier.update(read_min_keys=4, observed_entries=profile[0],
                        tombstone_entries=profile[0] // 5, deep_bytes=50025)
    elif not auto:
        frontier.update(read_min_keys=4, deep_bytes=5065)
        if profile[1].endswith("managed"):
            frontier.update(frontiers=4)
        else:
            frontier.update(tombstone_entries=profile[0] // 5, deep_bytes=19261)
    samples = [100 * slowdown] * expected["end_offsets"]
    return seal(dict(
        **expected, identity=(A if side == "A" else B), kafka_python=SDK, pid=pid,
        n=profile[0], mode=profile[1], density=profile[2], seed=seed,
        explicit_commit_count=len(expected["commit_ledger"]),
        config=[dict(enable_auto_commit=auto, bootstrap_servers=["fixture.invalid:9092"])],
        frontier=frontier, empty_dict_bytes=64, protocol="symmetric-source-consumer-no-transient-map-walk-v3",
        elapsed_ns=(sum(samples) + 100 * slowdown), first_yield_ns=samples,
        first_yield_p95_ns=samples[0], steady_p95_ns=samples[0],
        cold_first_yield_ns=samples[0], first_yield_p50_ns=samples[0],
        rss_before_kib=10000, rss_terminal_kib=10000, rss_peak_kib=11000,
    ), side)


def mock_witness(profile, side):
    arm = mock_arm(side=side, profile=profile)
    for k in ("elapsed_ns", "first_yield_ns", "first_yield_p95_ns", "steady_p95_ns",
              "cold_first_yield_ns", "first_yield_p50_ns", "rss_before_kib",
              "rss_terminal_kib", "rss_peak_kib"):
        del arm[k]
    arm["protocol"] = "untimed-map-key-observation-v3"
    keys = [0] * 6
    if profile[1].startswith("auto") and side == "A":
        keys = [4, 4, 4, 0, 0, 0]
    elif profile[1].startswith("manual"):
        keys = [4, 4, 0, 4, 0, 0] if profile[1].endswith("managed") else [4, 4, 4, 0, 0, 0]
    arm["observations"] = {
        "before_poll": [[0] * 6] + [list(keys) for _ in range(arm["polls"] - 1)],
        "before_yield": [list(keys) for _ in range(arm["delivered"])],
        "after_yield": [list(keys) for _ in range(arm["delivered"])],
        "terminal": list(keys),
    }
    return seal(arm)


def mock_study(slowdown=1, index=0):
    rows = []
    for i, (seed, order, warmup) in enumerate(expected_orders(index)):
        arms = {s: mock_arm(seed, s, 1000 + i * 2 + j, slowdown=slowdown if s == "B" else 1)
                for j, s in enumerate(order)}
        rows.append(dict(index=i, seed=seed, order=list(order), warmup=warmup, arms=arms))
    return rows


class NegativeControls(unittest.TestCase):
    def test_valid_reference_and_manual(self):
        for profile in (PROFILE, (1000, "manual-direct", "busy"), (1000, "manual-managed", "busy")):
            pids = set()
            for side, src, pid in (("A", A, 1), ("B", B, 2)):
                validate_arm(mock_arm(side=side, pid=pid, profile=profile), profile, 42, side, src, SDK, pids)

    def test_wrong_source_seed_sdk_and_reused_process(self):
        for field, val in (("identity", B), ("seed", 143), ("kafka_python", "wrong"), ("pid", 0)):
            wrong = mock_arm()
            wrong[field] = val
            with self.assertRaises(ValueError):
                validate_arm(seal(wrong), PROFILE, 42, "A", A, SDK, set())
        with self.assertRaises(ValueError):
            validate_arm(mock_arm(), PROFILE, 42, "A", A, SDK, {1})

    def test_wrong_output_or_lag_or_commit(self):
        for field, val in (("ordered_sha256", "x" * 64), ("delivered", 799), ("position_calls", 7),
                           ("final_lag", [1, 0, 0, 0]), ("commit_ledger", [{"0": 4}]),
                           ("explicit_commit_count", 1)):
            wrong = mock_arm()
            wrong[field] = val
            with self.assertRaises(ValueError):
                validate_arm(seal(wrong), PROFILE, 42, "A", A, SDK, set())

    def test_unbounded_or_obsolete_timing_state_and_manual_mutation(self):
        for field, val in (("observed_entries", 1), ("tombstone_entries", 1), ("deep_bytes", 448)):
            wrong = mock_arm(side="B")
            wrong["frontier"][field] = val
            with self.assertRaises(ValueError):
                validate_arm(seal(wrong), PROFILE, 42, "B", B, SDK, set())
        for field in ("within_yield_state", "before_poll_state", "observations"):
            wrong = mock_arm(side="B")
            wrong[field] = False
            with self.assertRaises(ValueError):
                validate_arm(seal(wrong), PROFILE, 42, "B", B, SDK, set())
        p = (1000, "manual-direct", "busy")
        wrong = mock_arm(side="B", profile=p)
        wrong["frontier"]["tombstone_entries"] = 0
        with self.assertRaises(ValueError):
            validate_arm(seal(wrong), p, 42, "B", B, SDK, set())

    def test_untimed_witness_census_and_transient_breach(self):
        for profile in WITNESSES:
            for side, src in (("A", A), ("B", B)):
                rec = validate_witness(mock_witness(profile, side), profile, side, src, SDK, set())
                assert rec["census"]["before_yield"] == rec["census"]["after_yield"] == 8000
        profile = (10000, "auto-managed", "sparse")
        for stage in ("before_poll", "before_yield", "after_yield"):
            wrong = mock_witness(profile, "B")
            wrong["observations"][stage][-1][1] = 1
            # Terminal bytes/counters still zero: the transient-only breach must fail.
            with self.assertRaisesRegex(ValueError, "transient map breach"):
                validate_witness(seal(wrong), profile, "B", B, SDK, set())
            wrong = mock_witness(profile, "B")
            wrong["observations"][stage].pop()
            with self.assertRaisesRegex(ValueError, "missing or extra transient"):
                validate_witness(seal(wrong), profile, "B", B, SDK, set())

    def test_missing_invalid_time_or_memory(self):
        for field, val in (("first_yield_ns", [100]), ("first_yield_ns", [100, 0]),
                           ("first_yield_p95_ns", 2), ("steady_p95_ns", 3),
                           ("elapsed_ns", 1), ("rss_terminal_kib", 0), ("elapsed_ns", float("nan"))):
            wrong = mock_arm()
            wrong[field] = val
            with self.assertRaises(ValueError):
                validate_arm(seal(wrong), PROFILE, 42, "A", A, SDK, set())

    def test_exact_study_and_repeat(self):
        ok = study_summary(mock_study(), PROFILE, 0, SOURCES, SDK, set())
        adverse = study_summary(mock_study(2), PROFILE, 0, SOURCES, SDK, set())
        self.assertEqual(ok["repeat_required"], [])
        self.assertEqual(set(adverse["repeat_required"]), {"elapsed_ns", "first_yield_p95_ns", "steady_p95_ns"})
        self.assertEqual(repeat_check(adverse, ok)["repeated_adverse"], [])
        for first, second in ((ok, ok), (adverse, None)):
            with self.assertRaises(ValueError):
                repeat_check(first, second)
        wrong = mock_study()
        wrong[3]["order"] = list(reversed(wrong[3]["order"]))
        with self.assertRaises(ValueError):
            study_summary(wrong, PROFILE, 0, SOURCES, SDK, set())
        with self.assertRaises(ValueError):
            study_summary(mock_study()[:-1], PROFILE, 0, SOURCES, SDK, set())

    def test_wrong_physical_arm_order_overlap_and_raw_digest(self):
        # Swapping insertion order alone is not acceptable even if declarative order survives.
        wrong = mock_study()
        wrong[0]["arms"] = dict(reversed(list(wrong[0]["arms"].items())))
        with self.assertRaisesRegex(ValueError, "raw pair order"):
            study_summary(wrong, PROFILE, 0, SOURCES, SDK, set())
        for scenario in ("reversed_window", "overlap", "cross_pair_overlap"):
            wrong = mock_study()
            a, b = (wrong[0]["arms"][side] for side in wrong[0]["order"])
            if scenario == "reversed_window":
                old_launch = a["producer"]["launch_ns"]
                seal(a, launch=b["producer"]["launch_ns"])
                seal(b, launch=old_launch)
            elif scenario == "overlap":
                seal(b, launch=a["producer"]["return_ns"] - 1)
            else:
                c = wrong[1]["arms"][wrong[1]["order"][0]]
                seal(c, launch=b["producer"]["return_ns"] - 1)
            with self.assertRaisesRegex(ValueError, "launch order reversed or overlapping"):
                study_summary(wrong, PROFILE, 0, SOURCES, SDK, set())
        wrong = mock_arm()
        wrong["delivered"] -= 1
        with self.assertRaisesRegex(ValueError, "raw producer"):
            validate_arm(wrong, PROFILE, 42, "A", A, SDK, set())
        for field, val in (("pid", 9), ("side", "B"), ("returncode", 1)):
            wrong = mock_arm()
            wrong["producer"][field] = val
            with self.assertRaisesRegex(ValueError, "producer PID or side"):
                validate_arm(wrong, PROFILE, 42, "A", A, SDK, set())
        wrong = mock_arm()
        wrong["producer"]["return_ns"] = wrong["probe_finish_ns"] - 1
        with self.assertRaisesRegex(ValueError, "monotonic producer"):
            validate_arm(wrong, PROFILE, 42, "A", A, SDK, set())

    def test_exact_junit_census(self):
        root = ET.Element("testsuite")
        ids = []
        for module, count in TESTS.items():
            for i in range(count):
                cls, name = f"tests.unit.{module}", f"test_fixture_{i}"
                ids.append((cls, name))
                ET.SubElement(root, "testcase", classname=cls, name=name)
        sha = digest(json.dumps(sorted(ids), separators=(",", ":")).encode())
        self.assertEqual(test_census(ET.tostring(root), sha), TESTS)
        for edit in ("skip", "missing", "duplicate", "swap"):
            doc = copy.deepcopy(root)
            if edit == "skip":
                ET.SubElement(doc[0], "skipped")
            elif edit == "missing":
                doc.remove(doc[-1])
            elif edit == "duplicate":
                doc[-1].attrib.update(doc[-2].attrib)
            else:
                doc[-1].attrib["name"] = "wrong_case"
            with self.assertRaises(ValueError):
                test_census(ET.tostring(doc), sha)

    def test_physical_receipt_and_raw_alias(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = root / "physical-candidate-1.jsonl"
            data = b"".join(json.dumps({"id": n}).encode() + b"\n" for n in TEST_IDS)
            f.write_bytes(data)
            rec = seal(dict(identity=B, kafka_python=SDK, workers=1, status="success", records_in=16,
                            records_out=16, sdk_auto=[True], explicit_commits=0, end_offsets=3,
                            position_calls=6, gauge=[20, 20], pid=100, sha256=digest(data), bytes=len(data)), "candidate")
            check_physical(root, "candidate", 1, rec, B, SDK, set())
            f.write_bytes(data + b'{"id":999}\n')
            with self.assertRaises(ValueError):
                check_physical(root, "candidate", 1, rec, B, SDK, set())
            (root / "alias").symlink_to(f)
            with self.assertRaises(ValueError):
                hashes(root)


if __name__ == "__main__":
    unittest.main()
