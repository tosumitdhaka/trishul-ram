"""Fail-closed controls for AUTH gate. No database calls or network use."""

import copy
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from auth_trial import cases, pg_url
from case_auth import (
    BACKENDS,
    BLOCKS,
    REPS,
    analyze,
    checked_junit,
    compare_trial_identity,
    expected_tests,
    repeat_disposition,
    requested_repeats,
)

URL = "postgresql+psycopg2://tram_fixture:tram_fixture@127.0.0.1:15432/tram_auth_history_test"


class AuthControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        definitions = {**cases("terminal"), **cases("queue")}
        cls.raw = []
        for backend in BACKENDS:
            for block in range(BLOCKS):
                for side in ("A", "B"):
                    result = {}
                    for label, (_, _, _, expect) in definitions.items():
                        got = (
                            []
                            if side == "A" and label.startswith(("sparse_page", "sparse_csv"))
                            else expect
                        )
                        result[label] = {
                            "expect": expect,
                            "actual": got,
                            "samples_ns": [20 + block] * REPS,
                            "probe": {"statements": 3, "history_statements": 2, "execute_ns": 10},
                        }
                    cls.raw.append(
                        {
                            "side": side,
                            "block": block,
                            "backend": {"backend": backend},
                            "fixtures": {"terminal": "one", "queue": "two"},
                            "cases": result,
                        }
                    )

    def test_repeat_policy_and_no_favorable_selection(self):
        first = analyze(self.raw)
        self.assertEqual(requested_repeats(first), {})
        self.assertEqual(repeat_disposition(first, {}), {})
        initial = first["postgresql"]
        for name in ("explicit_page0", "queue_admin_page40"):
            initial[name]["paired_median_B_over_A"] = 1.2
        triggers = requested_repeats(first)
        self.assertEqual(triggers, {"postgresql": ["explicit_page0", "queue_admin_page40"]})
        repeat = {"postgresql": copy.deepcopy(initial)}
        repeat["postgresql"]["explicit_page0"]["paired_median_B_over_A"] = 0.99
        repeat["postgresql"]["sparse_count"]["paired_median_B_over_A"] = 1.12
        rows = repeat_disposition(first, repeat)["postgresql"]
        self.assertEqual(
            rows["explicit_page0"]["status"], "initial-trigger-not-reproduced; review both sets"
        )
        self.assertEqual(rows["explicit_page0"]["initial_paired_B_over_A"], 1.2)
        self.assertEqual(rows["explicit_page0"]["repeat_paired_B_over_A"], 0.99)
        self.assertEqual(rows["queue_admin_page40"]["status"], "persistent-adverse-review-required")
        self.assertEqual(rows["sparse_count"]["status"], "repeat-only-adverse-review-required")
        self.assertIsNone(rows["sparse_page0"]["repeat_paired_B_over_A"])
        self.assertNotIn("sqlite", repeat_disposition(first, repeat))
        for bad in ({}, first, {"postgresql": {}}):
            with self.assertRaises(ValueError):
                repeat_disposition(first, bad)

    def test_repeat_scope_is_complete_once(self):
        rows = [r for r in self.raw if r["backend"]["backend"] == "postgresql"]
        self.assertEqual(set(analyze(rows, ("postgresql",))), {"postgresql"})
        for bad in (rows[:-1], [*rows[:-1], rows[0]], self.raw):
            with self.assertRaises(ValueError):
                analyze(bad, ("postgresql",))
        with self.assertRaises(ValueError):
            analyze(rows, ("unknown",))
        with self.assertRaises(ValueError):
            analyze([], ())

    def test_actual_trial_provenance_drift(self):
        source = {"A": ["commit-a", "tree-a"], "B": ["commit-b", "tree-b"]}
        prior = {
            "side": "A",
            "source": source["A"],
            "modules": {"tram/api/routers/runs.py": "sha-a"},
            "backend": {"backend": "postgresql", "version": "17"},
            "fixtures": {"terminal": "one", "queue": "two"},
        }
        compare_trial_identity(copy.deepcopy(prior), [prior], source)
        for key, value in (
            ("source", source["B"]),
            ("modules", {}),
            ("fixtures", {}),
            ("backend", {"backend": "postgresql", "version": "18"}),
        ):
            changed = copy.deepcopy(prior)
            changed[key] = value
            with self.assertRaises(ValueError):
                compare_trial_identity(changed, [prior], source)

    def test_equivalent_and_non_equivalent(self):
        result = analyze(self.raw)
        for backend in BACKENDS:
            self.assertIsNone(result[backend]["sparse_page0"]["paired_median_B_over_A"])
            self.assertEqual(result[backend]["admin_page7000"]["paired_median_B_over_A"], 1)
            self.assertEqual(result[backend]["sparse_count"]["A"]["n"], 48)
            self.assertEqual(result[backend]["queue_sparse_page40"]["B"]["n"], 48)

    def test_oracle_not_derived_from_api(self):
        c = cases("terminal")
        self.assertEqual(c["sparse_count"][3], 5)
        self.assertEqual(c["sparse_csv2"][3], ["run-00002", "run-00001"])
        self.assertEqual(c["sparse_page4"][3], ["run-00000"])
        self.assertEqual(c["explicit_page2"][3], ["run-00000"])
        self.assertEqual(c["admin_page7000"][3][0], "run-04999")
        q = cases("queue")
        self.assertEqual(
            q["queue_sparse_page40"][3], [f"queue-{i:04}" for i in range(590, 499, -10)]
        )
        self.assertEqual(q["queue_admin_page300"][3][0], "queue-0699")
        self.assertEqual(q["queue_admin_count"][3], 500)

    def test_incomplete_or_duplicate_arm(self):
        for rows in (self.raw[:-1], [*self.raw[:-1], self.raw[0]], []):
            with self.subTest(n=len(rows)), self.assertRaises(ValueError):
                analyze(rows)

    def test_wrong_consumer_missing_receipt_or_probe(self):
        for attr, value in [
            ("actual", ["not-the-expected-row"]),
            ("samples_ns", []),
            ("probe", {"history_statements": 0}),
        ]:
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                rows = copy.deepcopy(self.raw)
                rows[1]["cases"]["sparse_page0"][attr] = value
                analyze(rows)

    def test_rejects_unsafe_db_and_missing_service(self):
        for bad in (
            "",
            URL.replace("127.0.0.1", "192.0.2.1"),
            URL.replace("_test", "_prod"),
            URL + "?options=foo",
            URL.replace("tram_fixture:tram_fixture", "postgres:tram_fixture"),
        ):
            with (
                self.subTest(url=bad),
                patch.dict(os.environ, {"TRAM_AUTH_HISTORY_TEST_PG_URL": bad}),
                self.assertRaises(ValueError),
            ):
                pg_url()
        with patch.dict(os.environ, {"TRAM_AUTH_HISTORY_TEST_PG_URL": URL}):
            self.assertEqual(pg_url().database, "tram_auth_history_test")

    def test_eight_real_tests_no_skip_duplicate_missing_or_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.xml"
            for mode in ("ok", "skip", "missing", "dupe", "failure"):
                suite = ET.Element("testsuite")
                names = sorted(expected_tests())
                if mode == "missing":
                    names.pop()
                if mode == "dupe":
                    names[-1] = names[0]
                for i, name in enumerate(names):
                    case = ET.SubElement(suite, "testcase", name=name)
                    if not i and mode in ("skip", "failure"):
                        ET.SubElement(case, "skipped" if mode == "skip" else "failure")
                ET.ElementTree(suite).write(file)
                if mode == "ok":
                    self.assertEqual(checked_junit(file), names)
                else:
                    with self.assertRaises(ValueError):
                        checked_junit(file)


if __name__ == "__main__":
    unittest.main()
