"""Data-only verifier controls. No connector, SDK, socket, or service."""

import json
import unittest
from copy import deepcopy
from xml.etree import ElementTree as ET

from guard import digest
from influx_source_native_time_gate import (
    ARMS,
    ERROR,
    NODES,
    PLAIN_SHA,
    TIME_SHA,
    cli_contract,
    direct_contract,
    expected_bytes,
    junit,
    query,
    rows,
    typed,
    wire_receipt,
)


def census():
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", tests="6", errors="0", failures="0", skipped="0")
    for name in sorted(NODES):
        ET.SubElement(
            suite,
            "testcase",
            classname="tests.unit.test_influxdb_source_native_timestamps",
            name=name,
        )
    return root


def direct(side, arm):
    expected = rows(arm)
    types = [
        {
            k: "datetime.datetime"
            if arm == "timestamp" and k in {"_time", "observed_at"}
            else "builtins." + type(v).__name__
            for k, v in row.items()
        }
        for row in expected
    ]
    old = side == "baseline" and arm == "timestamp"
    return {
        "native_rows": expected,
        "native_types": types,
        "table_lengths": [2, 1],
        "imports": {"source": "data-only"},
        "sdk": {"version": "data-only"},
        "source_items": []
        if old
        else [
            {
                "raw": expected_bytes(arm).decode(),
                "data": expected,
                "meta": {"source_query": query(arm), "row_count": 3},
            }
        ],
        "error": {
            "class": "SourceError",
            "cause": "TypeError",
            "message": ERROR,
            "traceback": "json.dumps(records)\n" + ERROR,
        }
        if old
        else None,
        "normal_close_events": ["call", "return"],
    }


class Controls(unittest.TestCase):
    def test_expected_exact_bytes(self):
        self.assertEqual(
            (len(expected_bytes("primitive")), digest(expected_bytes("primitive"))),
            (474, PLAIN_SHA),
        )
        self.assertEqual(
            (len(expected_bytes("timestamp")), digest(expected_bytes("timestamp"))), (872, TIME_SHA)
        )

    def test_order_and_type_are_not_python_loose_equality(self):
        self.assertNotEqual(typed({"x": True}), typed({"x": 1}))
        self.assertNotEqual(typed({"x": 1, "y": 2}), typed({"y": 2, "x": 1}))

    def test_exact_six_nodes(self):
        self.assertEqual(junit(ET.tostring(census())), sorted(NODES))

    def test_junit_wrong_duplicate_skipped_or_failed(self):
        for change in ("duplicate", "module", "skip", "fail", "summary"):
            obj = census()
            cases = list(obj.iter("testcase"))
            if change == "duplicate":
                cases[1].set("name", cases[0].get("name"))
            if change == "module":
                cases[0].set("classname", "other")
            if change == "skip":
                ET.SubElement(cases[0], "skipped")
            if change == "fail":
                ET.SubElement(cases[0], "failure")
            if change == "summary":
                next(obj.iter("testsuite")).set("tests", "7")
            with self.subTest(change=change), self.assertRaises(ValueError):
                junit(ET.tostring(obj))

    def test_direct_four_arms_contract(self):
        for side in ("baseline", "candidate"):
            for arm in ARMS:
                d = direct(side, arm)
                direct_contract(d, side, arm, d["imports"], d["sdk"])

    def test_native_offset_class_and_table_order_tamper(self):
        original = direct("candidate", "timestamp")
        for mutation in ("offset", "native_type", "table", "row_order"):
            data = deepcopy(original)
            if mutation == "offset":
                data["native_rows"][2]["_time"] = "2026-01-02T03:04:07+00:00"
            if mutation == "native_type":
                data["native_types"][0]["_time"] = "builtins.str"
            if mutation == "table":
                data["table_lengths"] = [1, 2]
            if mutation == "row_order":
                data["native_rows"].reverse()
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                direct_contract(
                    data, "candidate", "timestamp", original["imports"], original["sdk"]
                )

    def test_meta_close_and_import_tamper(self):
        original = direct("candidate", "primitive")
        for mutation in ("close", "meta", "sdk", "imports", "item"):
            data = deepcopy(original)
            if mutation == "close":
                data["normal_close_events"] = ["call"]
            if mutation == "meta":
                data["source_items"][0]["meta"]["row_count"] = 2
            if mutation == "sdk":
                data["sdk"] = {"version": "wrong"}
            if mutation == "imports":
                data["imports"] = {}
            if mutation == "item":
                data["source_items"].append(data["source_items"][0])
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                direct_contract(
                    data, "candidate", "primitive", original["imports"], original["sdk"]
                )

    def test_baseline_explicit_failure_not_silent_success(self):
        failed = ("Failed: " + ERROR).encode()
        self.assertEqual(cli_contract("baseline", "timestamp", 1, failed, {})["physical_rows"], 0)
        for rc, log, files in (
            (0, failed, {}),
            (1, b"wrong error", {}),
            (1, failed, {"checked.json": expected_bytes("timestamp")}),
        ):
            with self.assertRaises(ValueError):
                cli_contract("baseline", "timestamp", rc, log, files)

    def test_positive_physical_bytes_and_counters(self):
        log = b"Completed: 3 records in, 3 out, 0 skipped"
        for arm in ARMS:
            raw = expected_bytes(arm)
            self.assertEqual(
                cli_contract("candidate", arm, 0, log, {"checked.json": raw})["physical_rows"], 3
            )
            for altered in (
                {},
                {"checked.json": raw + b"\n"},
                {"checked.json": json.dumps(list(reversed(rows(arm)))).encode()},
                {"other.json": raw},
            ):
                with self.assertRaises(ValueError):
                    cli_contract("candidate", arm, 0, log, altered)
            with self.assertRaises(ValueError):
                cli_contract(
                    "candidate",
                    arm,
                    0,
                    b"Completed: 3 records in, 2 out, 1 skipped",
                    {"checked.json": raw},
                )

    def test_wire_census_and_literal_fixture(self):
        # Independently recorded ordinary primitive annotated CSV, not an SDK mock.
        wire = (
            b"#datatype,string,long,string,string,double,boolean,string,long\r\n"
            b"#group,false,false,true,true,false,false,true,false\r\n"
            b"#default,_result,,,,,,,\r\n"
            b",result,table,_measurement,_field,_value,healthy,sensor,sequence\r\n"
            b",,0,synthetic_sensor,temp,22.25,true,alpha,0\r\n"
            b",,0,synthetic_sensor,temp,18.5,false,alpha,1\r\n"
            b",,1,synthetic_sensor,humidity,51.25,true,beta,2\r\n"
        )
        body = {
            "extern": {"imports": [], "body": []},
            "query": query("primitive"),
            "dialect": {
                "header": True,
                "delimiter": ",",
                "annotations": ["datatype", "group", "default"],
                "commentPrefix": "#",
                "dateTimeFormat": "RFC3339",
            },
        }
        receipts = {
            "response_bytes": len(wire),
            "response_sha256": digest(wire),
            "status": 200,
            "requests": [["/api/v2/query?org=offline-synthetic", deepcopy(body)] for _ in range(3)],
        }
        wire_receipt("primitive", wire, receipts)
        for mutation in ("missing", "wrong_query", "wire", "status"):
            altered = deepcopy(receipts)
            fixture = wire
            if mutation == "missing":
                altered["requests"].pop()
            if mutation == "wrong_query":
                altered["requests"][1][1]["query"] += " altered evidence"
            if mutation == "status":
                altered["status"] = 201
            if mutation == "wire":
                fixture += b"\r\n"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                wire_receipt("primitive", fixture, altered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
