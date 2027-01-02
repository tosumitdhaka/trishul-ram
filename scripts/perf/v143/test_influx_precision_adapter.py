"""Pure byte/oracle controls only; never records a successful runtime result."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from influx_precision_gate import (
    CASES,
    SDK_ID,
    SDK_WHEEL_SHA,
    TESTS,
    case_inputs,
    encode,
    expected_lines,
    junit,
    validate_case,
    validate_pip,
    validate_raw,
)


def pip_fixture():
    return {
        "version": "1",
        "pip_version": "26.3.1",
        "install": [
            {
                "metadata": {"name": "tram", "version": "1.14.2"},
                "requested": True,
                "requested_extras": ["dev", "influxdb", "metrics", "snmp"],
                "download_info": {"url": "file:///fixture/influx-pkg", "dir_info": {}},
            },
            {
                "metadata": {"name": "influxdb-client", "version": "1.50.0"},
                "requested": True,
                "download_info": {
                    "url": "https://files.pythonhosted.org/fixture/influxdb_client-1.50.0-py3-none-any.whl",
                    "archive_info": {"hashes": {"sha256": SDK_WHEEL_SHA}},
                },
            },
        ],
    }


def junit_fixture():
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", tests="18", errors="0", failures="0", skipped="0")
    for c, n in sorted(TESTS):
        ET.SubElement(suite, "testcase", classname=c, name=n)
    return root, suite


def fixture(case):
    rows, cfg = case_inputs(case, 54321)
    unit, body = expected_lines(case)
    prov = {"runtime_sha256": {"fixture": "a" * 64}}
    return [
        case,
        encode(rows),
        encode(cfg),
        {
            "method": "POST",
            "target": "/api/v2/write?org=qa-org&bucket=qa-bucket&precision=" + unit,
            "port": 54321,
            "response": 204,
        },
        body,
        {"runtime_sha256": prov["runtime_sha256"], "sdk": copy.deepcopy(SDK_ID)},
        {"exit": 0, "requests": 1, "response": 204},
        b"Completed: 2 records in, 2 out, 0 skipped",
        prov,
    ]


class NegativeControls(unittest.TestCase):
    def test_supported_expected_oracle_data(self):
        for case in CASES:
            self.assertEqual(validate_case(*fixture(case))["records"], 2)
        root, _ = junit_fixture()
        self.assertEqual(len(junit(ET.tostring(root))), 18)
        self.assertEqual(
            validate_pip(encode(pip_fixture()), b"No broken requirements found.\n")["sdk_version"],
            "1.50.0",
        )

    def test_pip_missing_sdk_or_wrong_version_hash_profile(self):
        for name in ("missing", "wrong-sdk", "wrong-wheel", "wrong-profile", "duplicate"):
            p = pip_fixture()
            if name == "missing":
                p["install"].pop()
            if name == "wrong-sdk":
                p["install"][1]["metadata"]["version"] = "1.50.1"
            if name == "wrong-wheel":
                p["install"][1]["download_info"]["archive_info"]["hashes"]["sha256"] = "0" * 64
            if name == "wrong-profile":
                p["install"][0]["requested_extras"] = ["dev", "influxdb", "all"]
            if name == "duplicate":
                p["install"].append(p["install"][1])
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_pip(encode(p), b"No broken requirements found.\n")

    def test_pip_check_required(self):
        for check in (b"", b"test-only check", b"No broken requirements found.\nextra"):
            with self.assertRaisesRegex(ValueError, "pip check"):
                validate_pip(encode(pip_fixture()), check)

    def test_sdk_and_product_import_drift(self):
        for which in ("version", "source", "import", "keyword"):
            f = fixture("ns")
            if which == "version":
                f[5]["sdk"]["version"] = "1.30.0"
            elif which == "source":
                f[5]["sdk"]["source_sha256"].clear()
            elif which == "import":
                f[5]["runtime_sha256"] = {}
            else:
                f[5]["sdk"]["write_precision_keyword"] = False
            with self.assertRaisesRegex(ValueError, "source/SDK"):
                validate_case(*f)

    def test_wrong_input_config_or_timestamp_default(self):
        f = fixture("omitted")
        cfg = json.loads(f[2])
        cfg["pipeline"]["sink"]["precision"] = "ns"
        f[2] = encode(cfg)
        with self.assertRaisesRegex(ValueError, "input/config"):
            validate_case(*f)
        f = fixture("ms")
        rows = json.loads(f[1])
        rows[0]["at"] += 1
        f[1] = encode(rows)
        with self.assertRaisesRegex(ValueError, "input/config"):
            validate_case(*f)

    def test_wrong_request_path_query_method_or_count(self):
        for key, value in (
            ("method", "GET"),
            ("target", "/api/v2/write?org=qa-org&bucket=qa-bucket&precision=ns"),
            ("target", "/wrong?org=qa-org&bucket=qa-bucket&precision=ms"),
            ("response", 200),
        ):
            f = fixture("ms")
            f[3][key] = value
            with self.assertRaises(ValueError):
                validate_case(*f)
        f = fixture("ms")
        f[6]["requests"] = 2
        with self.assertRaisesRegex(ValueError, "work/result"):
            validate_case(*f)

    def test_wrong_order_timestamp_or_field(self):
        f = fixture("ns")
        original = f[4]
        for b in (
            b"\n".join(reversed(original.splitlines())),
            original.replace(b"7i", b"7", 1),
            original.replace(b"1781523265123456789", b"1781523265123456790"),
            original + b"\n",
        ):
            f[4] = b
            with self.assertRaisesRegex(ValueError, "line protocol"):
                validate_case(*f)
        f = fixture("timestamp-absent")
        f[4] += b" 0"
        with self.assertRaisesRegex(ValueError, "line protocol"):
            validate_case(*f)

    def test_junit_exact_no_skip_foreign_duplicate(self):
        for change in ("skipped", "foreign", "duplicate", "missing"):
            root, suite = junit_fixture()
            if change == "skipped":
                suite.set("skipped", "1")
                ET.SubElement(suite[0], "skipped")
            elif change == "foreign":
                suite[0].set("name", "test_other")
            elif change == "duplicate":
                suite[0].attrib.update(suite[1].attrib)
            else:
                suite.remove(suite[0])
            with self.assertRaises(ValueError):
                junit(ET.tostring(root))

    def test_missing_or_extra_raw_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            with self.assertRaisesRegex(ValueError, "missing or extra"):
                validate_raw(p, {}, {})
            (p / "unreviewed.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "missing or extra"):
                validate_raw(p, {}, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
