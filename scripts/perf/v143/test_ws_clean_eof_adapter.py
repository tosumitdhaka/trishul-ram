"""Pure receipt/oracle controls. Fabricated values ONLY in these tests, not in qualifier results."""

import copy
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

import yaml
from guard import digest
from ws_clean_eof_gate import (
    CASES,
    NODES,
    RUNTIME,
    check_case,
    config,
    encode,
    junit_census,
    names,
    physical,
    pip_receipt,
    put,
    rows,
    sdk_oracle,
    verify_raw,
)


class Controls(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.ev = self.root / "evidence"
        self.ev.mkdir()
        self.sdk_path = self.root / "ws-venv/lib/python3.13/site-packages/websockets/__init__.py"
        self.sdk_path.parent.mkdir(parents=True)
        self.sdk_path.write_text("MOCK FILE - NOT REAL SDK")
        v = self.root / "ws-venv"
        self.pip = {"python": "3.13.5", "ws_version": "14.2"}
        self.sdk = {
            "version": "14.2",
            "python": "3.13.5",
            "prefix": str(v),
            "executable": str(v / "bin/python"),
            "module": str(self.sdk_path),
            "distribution_module": str(self.sdk_path),
            "module_sha256": digest(self.sdk_path.read_bytes()),
        }
        self.imports = {"fixture": "test only"}

    def tearDown(self):
        self.temp.cleanup()

    def case(self, side="candidate", name="ws-three", raw=None):
        n, transport, old = CASES[side][name]
        c = (raw or self.root / "raw") / side / name
        c.mkdir(parents=True)
        (c / "out").mkdir()
        put(c / "input.json", rows(n))
        for r, f in zip(rows(n), names(n, transport), strict=True):
            put(c / "out" / f, [r])
        p = 12345 if transport == "ws" else None
        (c / "pipeline.yaml").write_text(yaml.safe_dump(config(c, transport, p), sort_keys=False))
        if transport == "local":
            (c / "input").mkdir()
            for r in rows(n):
                put(c / "input" / f"{r['id']}.json", r)
        files = physical(c, n, transport)
        if transport == "ws":
            events = [
                {"kind": "listener", "host": "127.0.0.1", "port": p},
                {"kind": "accepted", "host": "127.0.0.1"},
            ]
            events.extend(
                {
                    "kind": "sent",
                    "id": r["id"],
                    "bytes": len(encode(r)),
                    "sha256": digest(encode(r)),
                }
                for r in rows(n)
            )
            events.append(
                {
                    "kind": "closed",
                    "code": 1000,
                    "sent": 1000,
                    "received": 1000,
                    "reason": "fixture complete",
                }
            )
        else:
            events = [{"kind": "local-start"}]
        events = [{**e, "ns": i * 100_000_000} for i, e in enumerate(events)]
        deadline = 4 if old else 5 if transport == "ws" else 15
        natural = None if old else 0
        cleanup = "terminate" if old else None
        reaped = -15 if old else 0
        events.extend(
            [
                {
                    "kind": "observation",
                    "ns": events[-1]["ns"] + (4_000_000_001 if old else 100_000_000),
                    "natural_rc": natural,
                    "deadline_seconds": deadline,
                },
                {
                    "kind": "reaped",
                    "ns": events[-1]["ns"] + (4_000_000_002 if old else 100_000_001),
                    "reaped_rc": reaped,
                    "cleanup_signal": cleanup,
                },
            ]
        )
        rec = {
            "sdk": self.sdk,
            "events": events,
            "deadline_seconds": deadline,
            "connections": 1 if transport == "ws" else 0,
            "listener_closed": True if transport == "ws" else None,
            "natural_rc": natural,
            "post_close_timeout": old,
            "cleanup_signal": cleanup,
            "reaped_rc": reaped,
            "before_cleanup": files,
            "after_cleanup": files,
        }
        put(c / "result.json", rec)
        put(
            c / "cli-imports.json",
            {"imports": self.imports, "sdk": self.sdk, "bridge_limits": [2, 16777216]},
        )
        (c / "console.log").write_text(
            "MOCK ONLY\n" if old else f"Completed: {n} records in, {n} out, 0 skipped"
        )
        (c / "probe.log").write_text("mock only")
        return c, rec

    def validate(self, c, side="candidate", name="ws-three"):
        return check_case(c, side, name, self.imports, self.ev, self.pip)

    def mutate_result(self, c, rec, replace, error, side="candidate", name="ws-three"):
        q = copy.deepcopy(rec)
        replace(q)
        (c / "result.json").write_bytes(encode(q))
        with self.assertRaisesRegex(ValueError, error):
            self.validate(c, side, name)
        (c / "result.json").write_bytes(encode(rec))

    def test_positive_mock_receipts(self):
        for side, cases in CASES.items():
            for name, (count, _, _) in cases.items():
                c, _ = self.case(side, name)
                self.assertEqual(self.validate(c, side, name)["rows"], count)

    def test_wrong_physical_type_order_same_count(self):
        c, _ = self.case()
        f = c / "out/item.00001.json"
        old = f.read_bytes()
        f.write_bytes(encode([{"id": False, "reading": 18, "sensor": "sample"}]))
        with self.assertRaisesRegex(ValueError, "typed row"):
            self.validate(c)
        f.write_bytes(old)
        f.write_bytes((c / "out/item.00002.json").read_bytes())
        with self.assertRaisesRegex(ValueError, "typed row"):
            self.validate(c)

    def test_missing_or_extra_physical_file(self):
        c, _ = self.case()
        f = c / "out/item.00001.json"
        old = f.read_bytes()
        f.unlink()
        with self.assertRaisesRegex(ValueError, "file census"):
            self.validate(c)
        f.write_bytes(old)
        (c / "out/extra.json").write_bytes(old)
        with self.assertRaisesRegex(ValueError, "file census"):
            self.validate(c)

    def test_false_old_natural_result_and_deadline(self):
        c, r = self.case("baseline")
        self.mutate_result(c, r, lambda q: q.update(natural_rc=0), "false WS natural", "baseline")
        self.mutate_result(
            c,
            r,
            lambda q: q["events"][-2].update(ns=q["events"][-3]["ns"] + 1),
            "wrong WS deadline",
            "baseline",
        )
        self.mutate_result(
            c, r, lambda q: q.update(cleanup_signal=None), "false WS natural", "baseline"
        )

    def test_false_candidate_counters_or_cleanup(self):
        c, r = self.case()
        self.mutate_result(c, r, lambda q: q.update(natural_rc=None), "false WS natural")
        self.mutate_result(c, r, lambda q: q.update(listener_closed=False), "listener cleanup")
        (c / "console.log").write_text("Completed: 3 records in, 2 out, 0 skipped")
        with self.assertRaisesRegex(ValueError, "terminal WS counters"):
            self.validate(c)

    def test_mutated_handshake_or_fixture_endpoint(self):
        c, r = self.case()
        self.mutate_result(c, r, lambda q: q["events"][-3].update(received=1001), "handshake")
        self.mutate_result(
            c, r, lambda q: q["events"][0].update(host="wrong-loopback"), "loopback endpoint"
        )
        self.mutate_result(
            c, r, lambda q: q["events"][2].update(sha256="0" * 64), "sent ordinary frame"
        )

    def test_raw_config_or_input_mutation(self):
        c, _ = self.case()
        f = c / "pipeline.yaml"
        original = f.read_text()
        y = yaml.safe_load(original)
        y["pipeline"]["source"]["reconnect"] = True
        f.write_text(yaml.safe_dump(y, sort_keys=False))
        with self.assertRaisesRegex(ValueError, "raw config"):
            self.validate(c)
        f.write_text(original)
        (c / "input.json").write_bytes(encode(rows(2)))
        with self.assertRaisesRegex(ValueError, "raw input"):
            self.validate(c)

    def test_wrong_sdk_path_version_or_source_receipt(self):
        c, r = self.case()
        for key, val in (
            ("version", "14.1"),
            ("module", "/foreign/path"),
            ("executable", "different"),
        ):
            self.mutate_result(
                c, r, lambda q, k=key, v=val: q["sdk"].update({k: v}), "wrong WS SDK"
            )
        (c / "cli-imports.json").write_bytes(
            encode(
                {"imports": {"wrong": "source"}, "sdk": self.sdk, "bridge_limits": [2, 16777216]}
            )
        )
        with self.assertRaisesRegex(ValueError, "CLI source"):
            self.validate(c)
        with self.assertRaisesRegex(ValueError, "SDK"):
            sdk_oracle({**self.sdk, "module_sha256": "0" * 64}, self.ev, self.pip)

    def test_required_junit_exact_nodes(self):
        suite = ET.Element("testsuite", tests="10", errors="0", failures="0", skipped="0")
        for classname, name in sorted(NODES):
            ET.SubElement(suite, "testcase", classname=classname, name=name)
        self.assertEqual(len(junit_census(ET.tostring(suite))), 10)
        suite.set("skipped", "1")
        with self.assertRaisesRegex(ValueError, "counts/skips"):
            junit_census(ET.tostring(suite))
        suite.set("skipped", "0")
        suite[0].set("name", "wrong")
        with self.assertRaisesRegex(ValueError, "node census"):
            junit_census(ET.tostring(suite))

    def test_required_pip_and_raw_manifest(self):
        # Explicit test-only report controls; actual run insists on the real
        # installer report + actual environment file and source receipts.
        pkg = self.root / "ws-pkg"
        anchor = self.root / "anchor"
        for f in (*RUNTIME, "pyproject.toml"):
            for root in (pkg, anchor):
                path = root / f
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("test-only source " + f)
        report = {
            "version": "1",
            "pip_version": "mock",
            "environment": {"python_version": "3.13", "python_full_version": "3.13.5"},
            "install": [
                {
                    "metadata": {"name": "tram", "version": "1.14.2"},
                    "requested": True,
                    "is_direct": True,
                    "requested_extras": ["dev", "websocket"],
                    "download_info": {"url": pkg.as_uri()},
                },
                {
                    "metadata": {"name": "websockets", "version": "14.2"},
                    "requested": True,
                    "is_yanked": False,
                    "download_info": {"archive_info": {"hashes": {"sha256": "a" * 64}}},
                },
            ],
        }
        f = self.ev / "ws-pip.json"
        put(f, report)
        check = self.ev / "ws-pip-check.log"
        with self.assertRaisesRegex(ValueError, "missing"):
            pip_receipt(self.ev, anchor)
        check.write_text("No broken requirements found.")
        self.assertEqual(pip_receipt(self.ev, anchor)["ws_version"], "14.2")
        bad = copy.deepcopy(report)
        bad["install"][1]["metadata"]["version"] = "14.1"
        f.write_bytes(encode(bad))
        with self.assertRaisesRegex(ValueError, "wrong installed WS SDK"):
            pip_receipt(self.ev, anchor)
        f.write_bytes(encode(report))
        raw = self.ev / "ws-clean-eof"
        raw.mkdir()
        with self.assertRaisesRegex(ValueError, "root census"):
            verify_raw(self.ev, {}, anchor)
        (raw / "irrelevant").touch()
        with self.assertRaisesRegex(ValueError, "root census"):
            verify_raw(self.ev, {}, anchor)


if __name__ == "__main__":
    unittest.main(verbosity=2)
