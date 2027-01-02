"""Fail-closed data-only receipt controls, not claimed as SDK or actual CLI execution."""

from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from guard import digest
from protobuf_local_identity_gate import (
    LABELS,
    MODULES,
    NODES,
    PAIRS,
    RECEIPT,
    RICH_EXPECT,
    SDK,
    SIMPLE_ROWS,
    SIMPLE_WIRE,
    canon,
    check_oracle,
    cli_specs,
    validate_cli_receipt,
    validate_direct,
    verify_junit,
    verify_protobuf_local_identity,
    verify_sdk,
)


class GateControls(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_junit(self, nodes=NODES, omitted=False, skip=False, wrong=False):
        path = self.root / "junit.xml"
        ns = sorted(nodes)
        if omitted:
            ns = ns[:-1]
        prefix = "tests.unit.test_protobuf_local_schema_identity" if not wrong else "other"
        tx = "".join(f'<testcase classname="{prefix}" name="{name}"/>' for name in ns)
        path.write_text(
            f'<testsuites><testsuite tests="{len(ns)}" errors="0" failures="0" skipped="{int(skip)}">{tx}</testsuite></testsuites>'
        )
        return path

    def test_focused_exact_nodes(self):
        self.assertEqual(verify_junit(self.write_junit()), sorted(NODES))
        self.assertEqual(len(NODES), 10)

    def test_focused_reject_missing_skip_wrong_identity(self):
        for kwargs in (
            {"omitted": True},
            {"skip": True},
            {"wrong": True},
            {"nodes": set(NODES) - {next(iter(NODES))} | {"wrong"}},
        ):
            with self.assertRaises(ValueError):
                verify_junit(self.write_junit(**kwargs))

    def test_exact_actual_cli_inventory(self):
        cases = cli_specs(self.root)
        self.assertEqual(len(cases), 98)
        self.assertEqual(sum(k.startswith("single") for k in cases), 50)
        self.assertEqual(sum(k.startswith("sibling") for k in cases), 36)
        self.assertEqual(sum(k.startswith("sibling/candidate") for k in cases), 16)
        self.assertEqual(sum(x["rc"] for x in cases.values()), 4)
        self.assertEqual(sum(k.startswith("rich") for k in cases), 8)
        self.assertEqual(sum(k.startswith("imported") for k in cases), 4)
        self.assertEqual(len(PAIRS), 8)

    def command_fixture(self, rc=0):
        root = self.root
        case = root / "case"
        case.mkdir(exist_ok=True)
        inp = root / "source"
        inp.write_bytes(b"test-only")
        file = {"filename": "part.pb", "bytes": 74, "sha256": SIMPLE_WIRE["A"]}
        files = [] if rc else [file]
        spec = {
            "outputs": [{**file, "rows": 3}] if not rc else [],
            "rc": rc,
            "rows": 3,
            "input": str(inp),
            "decode": {"kind": "sibling", "format": "length_delimited"},
        }
        record = {
            "argv": [str(root / "bin/tram"), "run", str(case / "pipeline.json")],
            "source": str(root),
            "exit_status": rc,
            "files": files,
            "input_sha256": digest(inp.read_bytes()),
        }
        text = (
            "Duplicate generated _compile_proto AddSerializedFile duplicate file name record.proto"
            if rc
            else "Completed: 3 records in, 3 out, 0 skipped"
        )
        return case, spec, record, files, text, root, root

    def test_command_binds_expected_output_and_old_red(self):
        self.assertIsNone(validate_cli_receipt(*self.command_fixture()))
        self.assertIsNone(validate_cli_receipt(*self.command_fixture(1)))
        traced = list(self.command_fixture(1))
        traced[4] += '\n│ f"[green]✓[/green] Completed: {result.records_in} records in, " │'
        self.assertIsNone(validate_cli_receipt(*traced))
        # A printed numeric summary must invalidate old red even for all-zero counters.
        for summary in (
            "✓ Completed: 3 records in, 3 out, 0 skipped",
            "Completed: 0 records in, 0 out, 0 skipped\r",
        ):
            contradicted = traced.copy()
            contradicted[4] += "\n" + summary
            with self.assertRaises(ValueError):
                validate_cli_receipt(*contradicted)

        bad = list(self.command_fixture())
        bad[3] = []
        with self.assertRaises(ValueError):
            validate_cli_receipt(*bad)
        bad = list(self.command_fixture())
        bad[3] = [{**bad[3][0], "sha256": "0" * 64}]
        with self.assertRaises(ValueError):
            validate_cli_receipt(*bad)

    def test_command_reject_status_root_counters_or_red_error(self):
        for key, value in (("exit_status", 1), ("source", "wrong"), ("argv", ["wrong"])):
            bad = list(self.command_fixture())
            bad[2] = {**bad[2], key: value}
            with self.assertRaises(ValueError):
                validate_cli_receipt(*bad)
        bad = list(self.command_fixture())
        bad[4] = "3 records in, 3 out, 1 skipped"
        with self.assertRaises(ValueError):
            validate_cli_receipt(*bad)
        bad = list(self.command_fixture(1))
        bad[4] = "not the actual known duplicate descriptor"
        with self.assertRaises(ValueError):
            validate_cli_receipt(*bad)

    def test_independent_oracle_reject_wrong_rows_hash_or_file(self):
        expected = digest(canon(SIMPLE_ROWS))
        spec = {
            "oracle_hash": expected,
            "rows": 3,
            "rc": 0,
            "decode": {"kind": "sibling", "format": "length_delimited"},
        }
        files = [{"filename": "part.pb", "sha256": SIMPLE_WIRE["A"], "bytes": 74}]
        row = {
            "files": files,
            "typed_sha256": expected,
            "typed_rows": deepcopy(SIMPLE_ROWS),
            "file_rows": [3],
            "rows": 3,
        }
        check_oracle("case", spec, row, files)
        for key, value in (
            ("typed_rows", []),
            ("file_rows", [2, 1]),
            ("typed_sha256", "0" * 64),
            ("rows", 2),
            ("files", []),
        ):
            with self.assertRaises(ValueError):
                check_oracle("case", spec, {**row, key: value}, files)
        # Same reported hash, altered typed value.
        bad = deepcopy(row)
        bad["typed_rows"][0]["row_id"] = True
        with self.assertRaises(ValueError):
            check_oracle("case", spec, bad, files)

    def test_independent_rich_deterministic_wire(self):
        key = next(iter(RICH_EXPECT))
        rows = [r["typed_json"] for r in RICH_EXPECT[key]]
        expected = digest(canon(rows))
        files = [{"filename": "part.pb", "bytes": 20, "sha256": "a" * 64}]
        spec = {
            "oracle_hash": expected,
            "rows": len(rows),
            "rc": 0,
            "decode": {"kind": "rich", "format": "length_delimited", "key": key},
        }
        record = {
            "files": files,
            "typed_sha256": expected,
            "typed_rows": rows,
            "file_rows": [len(rows)],
            "rows": len(rows),
            "deterministic_sha256": [r["deterministic_sha"] for r in RICH_EXPECT[key]],
        }
        check_oracle("rich", spec, record, files)
        with self.assertRaises(ValueError):
            check_oracle("rich", spec, {**record, "deterministic_sha256": ["0" * 64]}, files)

    def test_direct_reject_wrong_metadata_and_global_pool(self):
        # Construct test-only physical bytes, patch digest using known expected
        # test data; no actual compiler, provider, or product test claim.
        folder = self.root / "direct/candidate/A-to-B"
        folder.mkdir(parents=True)
        arms = []
        by_label = {}
        for i, label in enumerate(("A", "B", "A")):
            name, pkg, ids = LABELS[label]
            payload = label.encode()
            (folder / f"{i}.pb").write_bytes(payload)
            by_label[label] = digest(payload)
            arms.append(
                {
                    "label": label,
                    "status": "OK",
                    "name": pkg + ".Record",
                    "file": name,
                    "fields": ids,
                    "rows": SIMPLE_ROWS,
                    "pool": ord(label),
                    "default_pool": False,
                    "registered_default": False,
                    "cache_count": 1 if i == 0 else 2,
                }
            )
        obj = {"pair": ["A", "B"], "side": "candidate", "arms": arms}
        with patch("protobuf_local_identity_gate.SIMPLE_WIRE", by_label):
            validate_direct(self.root, "candidate", "A", "B", obj)
            for field, value in (
                ("name", "wrong"),
                ("file", "other.proto"),
                ("fields", [99]),
                ("default_pool", True),
                ("registered_default", True),
                ("pool", ord("A")),
            ):
                bad = deepcopy(obj)
                bad["arms"][1][field] = value
                with self.assertRaises(ValueError):
                    validate_direct(self.root, "candidate", "A", "B", bad)

    def test_sdk_receipt_reject_versions_source_or_missing_module(self):
        venv = self.root / "venv"
        venv.mkdir()
        modules = {}
        for i, name in enumerate(MODULES):
            p = venv / str(i)
            p.write_text("test-only SDK module " + name)
            modules[name] = {"file": str(p), "sha256": digest(p.read_bytes())}
        obj = {
            "versions": SDK,
            "compiler": "libprotoc 33.5",
            "backend": "upb",
            "python": "3.13.test",
            "prefix": str(venv),
            "executable": str(venv / "bin/python"),
            "modules": modules,
        }
        verify_sdk(obj, venv)
        for field, value in (
            ("versions", {}),
            ("compiler", "wrong"),
            ("backend", "wrong"),
            ("modules", {}),
            ("prefix", "wrong"),
        ):
            with self.assertRaises(ValueError):
                verify_sdk({**obj, field: value}, venv)
        bad = deepcopy(obj)
        bad["modules"][MODULES[0]]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            verify_sdk(bad, venv)

    def test_completion_reject_stale_or_missing_receipt(self):
        with patch("protobuf_local_identity_gate.verify_raw", return_value={"test-only": 1}):
            with self.assertRaises(ValueError):
                verify_protobuf_local_identity(self.root, None, None, None, None)
            (self.root / RECEIPT).write_text(json.dumps({"test-only": 1}))
            self.assertEqual(
                verify_protobuf_local_identity(self.root, None, None, None, None), {"test-only": 1}
            )
            (self.root / RECEIPT).write_text(json.dumps({"test-only": 2}))
            with self.assertRaises(ValueError):
                verify_protobuf_local_identity(self.root, None, None, None, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
