"""Fail-closed data-only oracle controls. No SDK, source, CLI or service calls."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from es_lifecycle_gate import (
    TESTS,
    expected_names,
    expected_output,
    files_sha,
    resource_oracle,
    test_census,
    validate_ledger,
    validate_manifest,
    validate_observations,
    validate_output,
)
from guard import digest


def fake_junit():
    suite = ET.Element("testsuite", {"tests": "48", "errors": "0", "failures": "0", "skipped": "0"})
    nodes = []
    for module, count in TESTS.items():
        for i in range(count):
            name = f"fake-test-{i}"
            nodes.append(module + "::" + name)
            ET.SubElement(suite, "testcase", {"classname": "tests.unit." + module, "name": name})
    known = digest(("\n".join(sorted(nodes)) + "\n").encode())
    return suite, known


def populate(root):
    for name in expected_names():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode())
    return files_sha(root)


class NegativeControls(unittest.TestCase):
    def test_token_corrupted_receipt(self):
        data = resource_oracle("early4", True)
        validate_ledger(data, "early4", True)
        next(x for x in data["events"] if x[2] == "clear")[3]["body"]["scroll_id"] = "wrong-individual-token"
        with self.assertRaises(ValueError):
            validate_ledger(data, "early4", True)

    def test_missing_close_receipt(self):
        data = resource_oracle("normal", True)
        data["events"].pop()
        data["nodes"][0][1] = 0
        with self.assertRaises(ValueError):
            validate_ledger(data, "normal", True)

    def test_reordered_cleanup_receipts(self):
        data = resource_oracle("normal", True)
        data["events"][-2], data["events"][-3] = data["events"][-3], data["events"][-2]
        with self.assertRaises(ValueError):
            validate_ledger(data, "normal", True)

    def test_physical_order_missing_and_extra(self):
        output = expected_output("normal")
        validate_output(output, "normal")
        for mutation in ("missing", "extra", "reversed", "typed"):
            rows = output.copy()
            name = sorted(rows)[0]
            if mutation == "missing":
                del rows[name]
            elif mutation == "extra":
                rows["consumer/extra.json"] = b"[]"
            else:
                vals = json.loads(rows[name])
                if mutation == "reversed":
                    vals.reverse()
                else:
                    vals[0]["id"] = str(vals[0]["id"])
                rows[name] = json.dumps(vals).encode()
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_output(rows, "normal")

    def test_cancel_observation_absent(self):
        # Cannot pass with the final indicator alone.
        with self.assertRaises(ValueError):
            validate_observations([{"resources": {"unclosed_nodes": 0, "unreleased_contexts": 0}}], "cancel16", True)

    def test_early_commit_or_ack_corruption(self):
        data = [{"commit": {"confirmed": True, "tier": "fsynced_local"}}, {"resources": {"unclosed_nodes": 0, "unreleased_contexts": 0}}]
        validate_observations(data, "early4", True)
        for altered in (data + [{"ack": "delivered"}], [{"commit": {"confirmed": False, "tier": "fsynced_local"}}, data[-1]]):
            with self.assertRaises(ValueError):
                validate_observations(altered, "early4", True)

    def test_junit_skipped_and_duplicate(self):
        for mutation in ("skipped", "duplicate"):
            suite, known = fake_junit()
            test_census(ET.tostring(suite), known)
            if mutation == "skipped":
                ET.SubElement(suite[0], "skipped")
            else:
                suite[1].set("name", suite[0].get("name"))
            with self.assertRaises(ValueError):
                test_census(ET.tostring(suite), known)

    def test_junit_wrong_name_and_summary(self):
        for mutation in ("wrong-name", "wrong-total"):
            suite, known = fake_junit()
            if mutation == "wrong-name":
                suite[0].set("name", "unexpected")
            else:
                suite.set("tests", "47")
            with self.assertRaises(ValueError):
                test_census(ET.tostring(suite), known)

    def test_manifest_missing_extra_stale(self):
        for mutation in ("missing", "extra", "stale"):
            with tempfile.TemporaryDirectory() as dirpath:
                root = Path(dirpath)
                manifest = populate(root)
                validate_manifest(root, manifest)
                p = root / "focused.xml"
                if mutation == "missing":
                    p.unlink()
                elif mutation == "extra":
                    (root / "extra.txt").write_text("extra")
                else:
                    p.write_text("changed")
                with self.assertRaises(ValueError):
                    validate_manifest(root, files_sha(root) if mutation != "stale" else manifest)

    def test_manifest_alias_or_extra_directory(self):
        with tempfile.TemporaryDirectory() as dirpath:
            root = Path(dirpath)
            manifest = populate(root)
            (root / "unregistered-empty").mkdir()
            with self.assertRaises(ValueError):
                validate_manifest(root, manifest)
            (root / "unregistered-empty").rmdir()
            (root / "alias").symlink_to(root / "focused.xml")
            with self.assertRaises(ValueError):
                validate_manifest(root, manifest)


if __name__ == "__main__":
    unittest.main()
