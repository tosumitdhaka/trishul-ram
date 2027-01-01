"""Isolated actual git objects; no product writes, network, branch or tag creation."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from compare import consumer
from guard import PARENT, PIN, TAGOBJ, TREE, R, canon, checkout, classify, git, pin

HERE = Path(os.getenv("TMPDIR", "/tmp")).resolve()


class Controls(unittest.TestCase):
    @classmethod
    def setUpClass(c):
        c.tmp = tempfile.TemporaryDirectory(dir=HERE)
        c.repo = Path(c.tmp.name)
        git(c.repo, "init", "--quiet")

        def obj(cmd, inp):
            return subprocess.check_output(
                ["git", "-C", str(c.repo), *cmd],
                input=inp,
                text=True,
                env={
                    **os.environ,
                    "GIT_AUTHOR_NAME": "Synthetic",
                    "GIT_COMMITTER_NAME": "Synthetic",
                    "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                    "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
                },
            ).strip()

        tree = obj(["mktree"], "")
        c.tag = obj(["commit-tree", tree], "release\n")
        c.b = obj(["commit-tree", tree, "-p", c.tag], "base\n")
        c.h = obj(["commit-tree", tree, "-p", c.tag], "head\n")
        c.m = obj(["commit-tree", tree, "-p", c.b, "-p", c.h], "merge\n")
        git(c.repo, "checkout", "--quiet", "--detach", c.m)

    @classmethod
    def tearDownClass(c):
        c.tmp.cleanup()

    def setUp(self):
        self.env = {"repo": R, "event": "pull_request", "ref": "refs/pull/11/merge", "sha": self.m}

        def node(ref, sha):
            return {"repo": {"full_name": R}, "ref": ref, "sha": sha}

        self.e = {
            "number": 11,
            "action": "synchronize",
            "pull_request": {
                "base": node(PARENT, self.b),
                "head": node("perf/v1.14.3-harness", self.h),
            },
        }

    def go(self):
        return checkout(self.repo, classify(self.e, self.env), self.env["sha"], self.tag)

    def test_valid_child(self):
        self.assertEqual((self.go()["baseline"], self.go()["packets"]), (self.b, ["H"]))

    def test_valid_parent(self):
        p = self.e["pull_request"]
        p["base"]["ref"] = "main"
        p["head"]["ref"] = PARENT
        self.assertEqual(self.go()["baseline"], self.tag)

    def test_tag_trigger(self):
        self.env["event"] = "push"
        with self.assertRaisesRegex(ValueError, "event/repo"):
            self.go()

    def test_fork(self):
        self.e["pull_request"]["head"]["repo"]["full_name"] = "other/trishul-ram"
        with self.assertRaisesRegex(ValueError, "fork"):
            self.go()

    def test_sha_instead_of_merge_ref(self):
        self.env["ref"] = "refs/pull/11/head"
        with self.assertRaisesRegex(ValueError, "merge ref"):
            self.go()

    def test_unknown_prefixed_lane(self):
        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-harness-extra"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()

    def test_old_workflow_branch(self):
        self.e["pull_request"]["head"]["ref"] = "perf/next-harness"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()

    def test_wrong_sha(self):
        self.env["sha"] = self.h
        with self.assertRaisesRegex(ValueError, "drift"):
            self.go()

    def test_parent_order(self):
        p = self.e["pull_request"]
        p["head"]["sha"], p["base"]["sha"] = self.b, self.h
        with self.assertRaisesRegex(ValueError, "parents"):
            self.go()

    def test_stale_base(self):
        self.e["pull_request"]["base"]["sha"] = self.tag
        with self.assertRaisesRegex(ValueError, "parents"):
            self.go()

    def test_missing_baseline_lineage(self):
        with self.assertRaisesRegex(ValueError, "lacks pinned release"):
            checkout(self.repo, classify(self.e, self.env), self.m, self.h)

    def test_consumer(self):
        a = [{"id": i, "v": v} for i, v in enumerate([0, False, "", None, "क"])]
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            root = Path(d)
            f = root / "rows.json"
            for name, b in [
                ("drop", a[:-1]),
                ("duplicate", a + [a[0]]),
                ("reorder", a[::-1]),
                ("typed", [{"id": 0, "v": False}] + a[1:]),
                ("stale", [{"id": -1, "v": 0}] + a[1:]),
            ]:
                with self.subTest(name=name):
                    f.write_bytes(canon(b))
                    with self.assertRaisesRegex(ValueError, "typed rows/order"):
                        consumer(root, "json", a)
            f.write_bytes(canon(a))
            self.assertEqual(consumer(root, "json", a)["visible_rows"], 5)
            (root / "old-part").touch()
            with self.assertRaisesRegex(ValueError, "extra physical output"):
                consumer(root, "json", a)

    def test_tampered_plan_rejected(self):
        from guard import plan_contract

        with (
            patch("guard.subprocess.check_output", return_value=b"unexpected plan"),
            self.assertRaisesRegex(ValueError, "approved plan/map differs"),
        ):
            plan_contract(self.repo, self.m)

    def test_pin_rejects_substituted_objects(self):
        reference = ["tag", TAGOBJ, PIN, TREE]
        for i in range(4):
            with self.subTest(index=i):
                bad = reference.copy()
                bad[i] = "bad"
                with patch("guard.git", side_effect=bad), self.assertRaises(ValueError):
                    pin(self.repo)

    def test_nonfile_or_absent(self):
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            root = Path(d)
            out = root / "out"
            out.mkdir()
            with self.assertRaises(ValueError):
                consumer(out, "json", [])
            (root / "old").write_text("[]")
            (out / "rows.json").symlink_to(root / "old")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                consumer(out, "json", [])

    def test_duplicate_json_keys(self):
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            root = Path(d)
            (root / "rows.json").write_text('[{"id":7,"id":1}]')
            with self.assertRaisesRegex(ValueError, "duplicate key"):
                consumer(root, "json", [{"id": 1}])

    def test_required_capability(self):
        from entry import require_codec

        with self.assertRaisesRegex(RuntimeError, "native"):
            require_codec("msgpack.fallback")
        require_codec("msgpack._cmsgpack")

    def test_timeout(self):
        from compare import deadline

        with self.assertRaisesRegex(ValueError, "timeout"):
            deadline(45_000_000_000)
        deadline(100000000)

    def rejected_cli(self, w, config, expected_error):
        # The workflow's prepare step created this exact tagged read-only fixture source.
        source = Path(os.environ["RUNNER_TEMP"]).resolve() / "perf-v143" / "anchor"
        pin(source)
        self.assertEqual(git(source, "rev-parse", "HEAD"), PIN)
        self.assertEqual(git(source, "rev-parse", "HEAD^{tree}"), TREE)
        entry = Path(__file__).resolve().parent / "entry.py"
        receipt = w / "receipt.json"
        env = {
            "HOME": str(w),
            "TMPDIR": str(w),
            "PATH": "/usr/bin:/bin",
            "TZ": "UTC",
            "LC_ALL": "C.UTF-8",
            "PYTHONHASHSEED": "42",
        }
        result = subprocess.run(
            [sys.executable, "-s", "-P", "-B", str(entry), str(source), str(config), str(receipt)],
            cwd=w,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(expected_error, result.stdout + result.stderr)
        self.assertFalse(receipt.exists(), "false positive receipt from failing CLI")

    def test_real_cli_failure_never_writes_receipt(self):
        for have_output in (False, True):
            with (
                self.subTest(complete_consumer_output=have_output),
                tempfile.TemporaryDirectory(dir=HERE) as d,
            ):
                w = Path(d).resolve()
                out = w / "out"
                out.mkdir()
                expected = [{"id": 42, "key": "seeded", "value": False}]
                if have_output:
                    (out / "rows.json").write_bytes(canon(expected))
                    self.assertEqual(consumer(out, "json", expected)["visible_rows"], 1)
                config = w / "invalid.yml"
                config.write_text("name: [\n")
                self.rejected_cli(w, config, "Config error:")
                if have_output:
                    self.assertEqual(consumer(out, "json", expected)["visible_rows"], 1)

    def test_real_late_sink_failure_despite_correct_first_consumer(self):
        # First sink actually writes the correct file; second sink refuses to overwrite.
        # No mocking of the entry point or producer. A valid first consumer is insufficient.
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            w = Path(d).resolve()
            inp, out, other = (w / n for n in ("input", "out", "other"))
            for directory in (inp, out, other):
                directory.mkdir()
            expected = [{"id": 42, "value": False}]
            (inp / "rows.json").write_bytes(canon(expected))
            (other / "rows.json").write_bytes(b"[]")

            def sink(path, overwrite):
                return {
                    "type": "local",
                    "path": str(path),
                    "filename_template": "rows.json",
                    "overwrite": overwrite,
                }

            config = w / "late.yml"
            config.write_text(
                json.dumps(
                    {
                        "name": "h-late-failure",
                        "source": {
                            "type": "local",
                            "path": str(inp),
                            "file_pattern": "rows.json",
                            "skip_processed": False,
                        },
                        "serializer_in": {"type": "json"},
                        "serializer_out": {"type": "json"},
                        "transforms": [],
                        "sinks": [sink(out, True), sink(other, False)],
                    }
                )
            )
            self.rejected_cli(w, config, "Failed:")
            self.assertEqual(consumer(out, "json", expected)["visible_rows"], 1)
            self.assertEqual((other / "rows.json").read_bytes(), b"[]")

    def test_explicit_recipe_dispatch(self):
        from recipes import H_FILES, LOCAL_HARNESS, LOCAL_PRODUCT, extras, select

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            for path in LOCAL_PRODUCT | LOCAL_HARNESS:
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.touch()
            changed = LOCAL_PRODUCT | LOCAL_HARNESS | H_FILES
            self.assertEqual(select("child", ("N-LOCAL",), changed, changed, root), ["N-LOCAL"])
            self.assertEqual(
                select("parent", (), changed, changed | {"docs/index.md"}, root), ["N-LOCAL"]
            )
            self.assertEqual(extras(["N-LOCAL"]), "msgpack_ser,dev,manager")
            self.assertEqual(select("parent", (), H_FILES, H_FILES, root), [])
            with self.assertRaisesRegex(ValueError, "unowned paths"):
                select("child", ("N-LOCAL",), changed | {"tram/unrelated.py"}, changed, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", ("N-LOCAL",), LOCAL_HARNESS, changed, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), {next(iter(LOCAL_PRODUCT))}, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                select("parent", (), (), changed | {"tram/unrelated.py"}, root)
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", ("AUTH",), changed, changed, root)
            (root / "scripts/perf/v143/case_nlocal.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("N-LOCAL",), changed, changed, root)

    def test_explicit_shard_scope_union(self):
        from recipes import (
            H_FILES,
            LOCAL_HARNESS,
            LOCAL_PRODUCT,
            SHARD_HARNESS,
            SHARD_PRODUCT,
            extras,
            select,
        )

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            for path in LOCAL_PRODUCT | LOCAL_HARNESS | SHARD_PRODUCT | SHARD_HARNESS:
                dest = root / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.touch()
            prior = LOCAL_PRODUCT | LOCAL_HARNESS | H_FILES
            child = SHARD_PRODUCT | SHARD_HARNESS | H_FILES
            combined = prior | child
            self.assertEqual(select("child", ("SHARD-ACK",), child, combined, root), ["SHARD-ACK"])
            self.assertEqual(select("parent", (), child, combined, root), ["N-LOCAL", "SHARD-ACK"])
            self.assertEqual(select("parent", (), prior, prior, root), ["N-LOCAL"])
            self.assertEqual(extras(["SHARD-ACK"]), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["N-LOCAL", "SHARD-ACK"]), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["N-LOCAL"]), "msgpack_ser,dev,manager")
            self.assertEqual(extras([]), "msgpack_ser")
            with self.assertRaisesRegex(ValueError, "unowned paths"):
                select("child", ("SHARD-ACK",), child | LOCAL_PRODUCT, combined, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", ("SHARD-ACK",), SHARD_HARNESS, combined, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {next(iter(SHARD_PRODUCT))}, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                select("parent", (), (), combined | {"tram/unrelated.py"}, root)
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", ("SHARD-ID",), child, combined, root)
            with self.assertRaisesRegex(ValueError, "unknown adapter"):
                extras(["SHARD-ID"])
            (root / "scripts/perf/v143/shard_deployed.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("SHARD-ACK",), child, combined, root)

    def test_native_consumer(self):
        import msgpack

        a = [{"id": 1, "v": True}, {"id": 2, "v": 0}]
        with tempfile.TemporaryDirectory(dir=HERE) as d:
            root = Path(d)
            f = root / "rows.msgpack"
            f.write_bytes(msgpack.packb(a))
            self.assertEqual(consumer(root, "msgpack", a)["visible_rows"], 2)
            for bad in (
                msgpack.packb(a[:-1]),
                msgpack.packb(a[::-1]),
                msgpack.packb(a) + b"x",
                msgpack.packb(a)[:-1],
            ):
                f.write_bytes(bad)
                with self.assertRaises((ValueError, TypeError)):
                    consumer(root, "msgpack", a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
