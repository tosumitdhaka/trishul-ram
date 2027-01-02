"""Negative controls for the scoped receipt gate, using only pure synthetic data."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from case_s3_advisory import (
    CLASSNAME,
    CLI_MATRIX,
    GROUP,
    LEGACY,
    LOCAL_COPY,
    OLD_KEY,
    RUNTIME,
    UNIQUE,
    check_consumers,
    check_sdk,
    expected_names,
    junit_census,
    verify_raw,
)


def xml():
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", tests="71", failures="0", errors="0", skipped="0")
    for name in sorted(expected_names()):
        ET.SubElement(suite, "testcase", classname=CLASSNAME, name=name)
    return root, suite


def fixture():
    versions = {"boto3": "1.45.11", "botocore": "1.45.11"}
    hashes = {name: "a"*64 for name in RUNTIME}
    imports = hashes | {"tram/pipeline/linter.py": "b"*64}
    provenance = {"runtime_sha256": {"candidate": hashes},
                  "product_sha256": {"tram/pipeline/linter.py": "b"*64}}
    record = {"sdk": versions, "imports": imports, "collected": sorted(expected_names()), "consumers": []}
    for name, (transport, expanded, template, rows, paginate, repeated, omitted) in CLI_MATRIX.items():
        size = 1 if template == UNIQUE else 2 if paginate else rows
        attempts = []
        for start in range(0, rows, size):
            batch = []
            for i in range(start, min(rows, start+size)):
                batch.append({"group": "chosen", "id": i} if repeated else {"id": i})
            if template == UNIQUE:
                key = f"records/{start}.json"
            elif template == LEGACY:
                key = OLD_KEY
            elif template == LOCAL_COPY:
                key = "s3-smoke_00000000-0000-4000-8000-000000000000_1.bin"
            elif template == GROUP:
                key = f"records/{'chosen' if repeated else 'unknown'}.json"
            else:
                key = template
            attempts.append([key, json.dumps(batch, separators=(",", ":")).encode().hex()])
        record["consumers"].append({
            "name": name, "transport": transport, "sdk": versions["boto3"] if transport == "real-sdk" else None,
            "config": {
                "raw_sha256": "c"*64, "normalized_sha256": "d"*64,
                "present": expanded or not omitted, "key_template": template, "paginate": paginate,
                "source": "http://127.0.0.1:8/rows", "endpoint": "http://127.0.0.1:9", "bucket": "fixture",
                "serializer_in": "json", "serializer_out": "json",
            },
            "attempts": attempts, "survivors": dict(attempts),
        })
    return record, provenance


class TestS3AdvisoryGate(unittest.TestCase):
    def test_census_rejects_missing_duplicate_foreign_and_skipped(self):
        root, suite = xml()
        self.assertEqual(len(junit_census(ET.tostring(root))), 71)
        for mutation in ("missing", "duplicate", "foreign", "skipped", "failure", "error", "suite-count"):
            with self.subTest(mutation=mutation):
                r = copy.deepcopy(root)
                s = r.find("testsuite")
                if mutation == "missing":
                    s.remove(s[-1])
                elif mutation == "duplicate":
                    s[-1].set("name", s[0].get("name"))
                elif mutation == "foreign":
                    s[0].set("classname", "foreign")
                elif mutation == "suite-count":
                    s.set("tests", "72")
                else:
                    ET.SubElement(s[-1], mutation)
                with self.assertRaises(ValueError):
                    junit_census(ET.tostring(r))

    def test_census_rejects_wrong_real_sdk_case(self):
        root, suite = xml()
        case = next(x for x in suite if "[real-sdk-" in x.get("name"))
        case.set("name", case.get("name").replace("[real-sdk-", "[recorded-client-"))
        with self.assertRaises(ValueError):
            junit_census(ET.tostring(root))

    def test_consumer_gate(self):
        ordinary, src = fixture()
        self.assertEqual(check_consumers(ordinary, src)["ordinary_consumer_cases"],
                         {"recorded-client": 16, "real-sdk": 16})
        for variant in ("missing", "duplicate", "wrong-sdk", "wrong-key", "wrong-body",
                        "survivor", "wrong-template", "wrong-source", "normalize", "foreign-import"):
            with self.subTest(variant=variant):
                rec = copy.deepcopy(ordinary)
                row = rec["consumers"][0]
                if variant == "missing":
                    rec["consumers"].pop()
                elif variant == "duplicate":
                    rec["consumers"][-1] = row
                elif variant == "wrong-sdk":
                    sdk = next(v for v in rec["consumers"] if v["transport"] == "real-sdk")
                    sdk["sdk"] = None
                elif variant == "wrong-key":
                    row["attempts"][0][0] = "wrong.bin"
                elif variant == "wrong-body":
                    row["attempts"][0][1] = b"[]".hex()
                elif variant == "survivor":
                    row["survivors"].clear()
                elif variant == "wrong-template":
                    row["config"]["key_template"] = "surprise"
                elif variant == "wrong-source":
                    row["config"]["source"] = "http://127.0.0.1:9/other"
                elif variant == "normalize":
                    row["config"]["normalized_sha256"] = "e"*64
                elif variant == "foreign-import":
                    rec["imports"]["tram/connectors/s3/sink.py"] = "f"*64
                with self.assertRaises(ValueError):
                    check_consumers(rec, src)

    def test_unsupported_or_absent_sdk_fails(self):
        for v in ({}, {"boto3": "1.34.99", "botocore": "1.34.99"},
                  {"boto3": "2.0.0", "botocore": "2.0.0"}):
            with self.assertRaises(ValueError):
                check_sdk(v)

    def test_extra_raw_file_fails(self):
        with tempfile.TemporaryDirectory() as path:
            raw = Path(path)
            (raw / "junit.xml").write_bytes(ET.tostring(xml()[0]))
            rec, provenance = fixture()
            (raw / "ordinary-consumers.json").write_text(json.dumps(rec))
            (raw / "pytest.log").write_text("synthetic gate test")
            verify_raw(raw, provenance)
            (raw / "unexpected.json").write_text("{}")
            with self.assertRaises(ValueError):
                verify_raw(raw, provenance)


if __name__ == "__main__":
    unittest.main()
