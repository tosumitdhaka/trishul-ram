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
from guard import (
    MAINTENANCE_BRANCH,
    PARENT,
    PIN,
    REG,
    TAGOBJ,
    TREE,
    R,
    canon,
    checkout,
    classify,
    git,
    pin,
)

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

    def test_drawer_maintenance_exact_branch_and_baseline(self):
        self.assertEqual(MAINTENANCE_BRANCH, "qa/v1.14.3-drawer-readiness")
        self.assertNotIn(MAINTENANCE_BRANCH, REG)
        self.e["pull_request"]["head"]["ref"] = MAINTENANCE_BRANCH
        d = self.go()
        self.assertEqual(
            (d["mode"], d["packets"], d["base"], d["head"], d["baseline"]),
            ("child", [], self.b, self.h, self.b),
        )

    def test_drawer_maintenance_context_rejects_drift(self):
        for part, key, value, error in (
            ("head", "ref", MAINTENANCE_BRANCH + "-extra", "not registered"),
            ("base", "ref", "main", "not registered"),
            ("head", "repo", {"full_name": "other/trishul-ram"}, "fork"),
            ("base", "sha", self.tag, "parents"),
            ("head", "sha", self.b, "parents"),
        ):
            with self.subTest(part=part, key=key, value=value):
                self.setUp()
                self.e["pull_request"]["head"]["ref"] = MAINTENANCE_BRANCH
                self.e["pull_request"][part][key] = value
                with self.assertRaisesRegex(ValueError, error):
                    self.go()

    def test_drawer_maintenance_exact_paths_and_regular_files(self):
        from recipes import select

        expected = {
            "tests/browser/checks/a11y.mjs",
            "scripts/perf/v143/guard.py",
            "scripts/perf/v143/recipes.py",
            "scripts/perf/v143/test_guard.py",
            "scripts/perf/v143/README.md",
        }
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            for path in expected:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            self.assertEqual(select("child", (), expected, expected, root), [])
            with self.assertRaisesRegex(ValueError, "empty child diff"):
                select("child", (), set(), expected, root)
            with self.assertRaisesRegex(ValueError, "unscoped child"):
                select("child", [], expected, expected, root)
            for missing in sorted(expected):
                with (
                    self.subTest(missing=missing),
                    self.assertRaisesRegex(ValueError, "maintenance diff must be exact"),
                ):
                    select("child", (), expected - {missing}, expected, root)
            for extra in (
                "tests/browser/checks/editor.mjs",
                "tram/ui/src/main.js",
                ".github/workflows/ci.yml",
                ".github/workflows/perf-v143.yml",
                "scripts/perf/v143/ci.py",
            ):
                with (
                    self.subTest(extra=extra),
                    self.assertRaisesRegex(ValueError, "maintenance diff must be exact"),
                ):
                    select("child", (), expected | {extra}, expected, root)
            for path in sorted(expected):
                p = root / path
                p.unlink()
                with (
                    self.subTest(path=path, kind="missing"),
                    self.assertRaisesRegex(ValueError, "nonregular drawer maintenance file"),
                ):
                    select("child", (), expected, expected, root)
                p.mkdir()
                with (
                    self.subTest(path=path, kind="directory"),
                    self.assertRaisesRegex(ValueError, "nonregular drawer maintenance file"),
                ):
                    select("child", (), expected, expected, root)
                p.rmdir()
                p.symlink_to(root / next(iter(sorted(expected - {path}))))
                with (
                    self.subTest(path=path, kind="symlink"),
                    self.assertRaisesRegex(ValueError, "nonregular drawer maintenance file"),
                ):
                    select("child", (), expected, expected, root)
                p.unlink()
                p.touch()

    def test_drawer_fixture_does_not_widen_other_children_or_parent_census(self):
        from recipes import ADAPTERS, DEDICATED, H_FILES, extras, route, select

        fixture = "tests/browser/checks/a11y.mjs"
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            combined = set(H_FILES)
            for spec in ADAPTERS.values():
                combined.update(spec["required"] | spec["files"])
            for path in combined | {fixture}:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            with self.assertRaisesRegex(ValueError, "unowned paths"):
                select("child", ("H",), H_FILES | {fixture}, combined, root)
            for adapter, spec in ADAPTERS.items():
                with (
                    self.subTest(adapter=adapter),
                    self.assertRaisesRegex(ValueError, "unowned paths"),
                ):
                    select(
                        "child",
                        (spec.get("packet", adapter),),
                        spec["required"] | spec["files"] | {fixture},
                        combined,
                        root,
                    )
            before = select("parent", (), (), combined, root)
            after = select("parent", (), {fixture}, combined | {fixture}, root)
            self.assertEqual(before, list(ADAPTERS))
            self.assertEqual(after, before)
            for job in ("standard", *DEDICATED):
                self.assertEqual(route(after, job), route(before, job))
                self.assertEqual(extras(after, job), extras(before, job))
            with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                select("parent", (), (), combined | {"tests/browser/checks/editor.mjs"}, root)
            with self.assertRaisesRegex(ValueError, "unknown selector kind"):
                select("unexpected", (), (), combined, root)

    def test_mocked_readiness_exact_branch_is_not_a_frozen_packet(self):
        from guard import MOCKED_MAINTENANCE_BRANCH, MOCKED_MAINTENANCE_WORK

        self.assertEqual(
            MOCKED_MAINTENANCE_BRANCH, "perf/v1.14.3-mocked-readiness-test-maintenance"
        )
        self.assertNotIn(MOCKED_MAINTENANCE_BRANCH, REG)
        self.assertTrue(all(MOCKED_MAINTENANCE_WORK != v for v in REG.values()))
        self.e["pull_request"]["head"]["ref"] = MOCKED_MAINTENANCE_BRANCH
        self.assertEqual(
            classify(self.e, self.env),
            ("child", MOCKED_MAINTENANCE_WORK, self.b, self.h),
        )
        for part, key, value, error in (
            ("head", "ref", MOCKED_MAINTENANCE_BRANCH + "-extra", "not registered"),
            ("head", "ref", "QA-MOCKED-READINESS", "not registered"),
            ("base", "ref", "main", "not registered"),
            ("head", "repo", {"full_name": "other/trishul-ram"}, "fork"),
        ):
            with self.subTest(part=part, key=key, value=value):
                self.setUp()
                self.e["pull_request"]["head"]["ref"] = MOCKED_MAINTENANCE_BRANCH
                self.e["pull_request"][part][key] = value
                with self.assertRaisesRegex(ValueError, error):
                    classify(self.e, self.env)
        self.setUp()
        self.e["pull_request"]["head"]["ref"] = MAINTENANCE_BRANCH
        self.assertEqual(classify(self.e, self.env), ("child", (), self.b, self.h))

    def test_mocked_readiness_actual_git_fixture_preimage_head_and_merge(self):
        from guard import (
            MOCKED_FIXTURE,
            MOCKED_FIXTURE_NEW_BLOB,
            MOCKED_FIXTURE_NEW_SHA,
            MOCKED_FIXTURE_OLD_BLOB,
            MOCKED_MAINTENANCE_WORK,
            digest,
        )

        after = (Path(__file__).resolve().parents[3] / MOCKED_FIXTURE).read_bytes()
        insertion = (
            b"            # Separate mock delivery readiness from the post-delivery progress deadline.\n"
            b'            assert initial_deliveries.wait(2), "mock initial deliveries not ready"\n'
        )
        self.assertEqual(after.count(insertion), 1)
        before = after.replace(insertion, b"", 1)
        self.assertEqual(digest(after), MOCKED_FIXTURE_NEW_SHA)
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            git(root, "init", "--quiet")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Synthetic fixture proof",
                "GIT_COMMITTER_NAME": "Synthetic fixture proof",
                "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            }

            def obj(args, value):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], input=value, env=env
                ).decode().strip()

            def fixture_tree(blob, mode="100644"):
                leaf = obj(
                    ["mktree"],
                    f"{mode} blob {blob}\ttest_stream_amqp_progress.py\n".encode(),
                )
                unit = obj(["mktree"], f"040000 tree {leaf}\tunit\n".encode())
                return obj(["mktree"], f"040000 tree {unit}\ttests\n".encode())

            old = obj(["hash-object", "-w", "--stdin"], before)
            new = obj(["hash-object", "-w", "--stdin"], after)
            wrong = obj(["hash-object", "-w", "--stdin"], b"not reviewed fixture bytes\n")
            self.assertEqual(old, MOCKED_FIXTURE_OLD_BLOB)
            self.assertEqual(new, MOCKED_FIXTURE_NEW_BLOB)
            empty = obj(["mktree"], b"")
            release = obj(["commit-tree", empty], b"synthetic released reference\n")
            old_tree, new_tree, wrong_tree = map(fixture_tree, (old, new, wrong))
            executable_tree = fixture_tree(old, "100755")
            for case, bt, ht, mt, error in (
                ("exact", old_tree, new_tree, new_tree, None),
                ("wrong-base", wrong_tree, new_tree, new_tree, "base fixture"),
                ("missing-base", empty, new_tree, new_tree, "base fixture"),
                ("base-wrong-mode", executable_tree, new_tree, new_tree, "base fixture"),
                ("wrong-head", old_tree, wrong_tree, new_tree, "head fixture"),
                ("wrong-merge", old_tree, new_tree, wrong_tree, "merged fixture"),
                ("missing-merge", old_tree, new_tree, empty, "merged fixture"),
            ):
                with self.subTest(case=case):
                    b = obj(["commit-tree", bt, "-p", release], case.encode() + b" base\n")
                    h = obj(["commit-tree", ht, "-p", b], case.encode() + b" head\n")
                    merge = obj(
                        ["commit-tree", mt, "-p", b, "-p", h], case.encode() + b" merge\n"
                    )
                    git(root, "checkout", "--quiet", "--detach", merge)
                    classification = ("child", MOCKED_MAINTENANCE_WORK, b, h)
                    if error:
                        with self.assertRaisesRegex(ValueError, error):
                            checkout(root, classification, merge, release)
                    else:
                        d = checkout(root, classification, merge, release)
                        self.assertEqual(
                            (d["mode"], d["packets"], d["baseline"], d["merge"]),
                            ("child", list(MOCKED_MAINTENANCE_WORK), b, merge),
                        )

    def test_mocked_readiness_exact_child_paths_regular_bytes_and_no_mixed_route(self):
        from guard import MOCKED_FIXTURE, MOCKED_MAINTENANCE_WORK
        from recipes import ADAPTERS, H_FILES, MOCKED_MAINTENANCE_FILES, select

        expected = {
            "tests/unit/test_stream_amqp_progress.py",
            "scripts/perf/v143/guard.py",
            "scripts/perf/v143/recipes.py",
            "scripts/perf/v143/test_guard.py",
            "scripts/perf/v143/README.md",
        }
        self.assertEqual(MOCKED_MAINTENANCE_FILES, expected)
        verified = (Path(__file__).resolve().parents[3] / MOCKED_FIXTURE).read_bytes()
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            for path in expected:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(verified if path == MOCKED_FIXTURE else b"data-only\n")
            self.assertEqual(
                select("child", MOCKED_MAINTENANCE_WORK, expected, expected, root), []
            )
            for missing in sorted(expected):
                with (
                    self.subTest(missing=missing),
                    self.assertRaisesRegex(ValueError, "maintenance diff must be exact"),
                ):
                    select("child", MOCKED_MAINTENANCE_WORK, expected - {missing}, expected, root)
            for extra in (
                "tests/unit/test_executor.py",
                "tests/browser/checks/a11y.mjs",
                "tram/pipeline/executor.py",
                ".github/workflows/perf-v143.yml",
                "scripts/perf/v143/ci.py",
            ):
                with (
                    self.subTest(extra=extra),
                    self.assertRaisesRegex(ValueError, "maintenance diff must be exact"),
                ):
                    select("child", MOCKED_MAINTENANCE_WORK, expected | {extra}, expected, root)
            with self.assertRaisesRegex(ValueError, "unscoped child"):
                select("child", MOCKED_MAINTENANCE_WORK + ("H",), expected, expected, root)
            with self.assertRaisesRegex(ValueError, "drawer maintenance diff must be exact"):
                select("child", (), expected, expected, root)
            with self.assertRaisesRegex(ValueError, "unowned paths"):
                select("child", ("H",), H_FILES | {MOCKED_FIXTURE}, expected, root)
            for adapter, spec in ADAPTERS.items():
                with (
                    self.subTest(adapter=adapter),
                    self.assertRaisesRegex(ValueError, "unowned paths"),
                ):
                    select(
                        "child",
                        (spec.get("packet", adapter),),
                        spec["required"] | spec["files"] | {MOCKED_FIXTURE},
                        expected,
                        root,
                    )
            for path in sorted(expected):
                p = root / path
                content = p.read_bytes()
                p.unlink()
                with self.assertRaisesRegex(ValueError, "nonregular mocked readiness maintenance"):
                    select("child", MOCKED_MAINTENANCE_WORK, expected, expected, root)
                p.mkdir()
                with self.assertRaisesRegex(ValueError, "nonregular mocked readiness maintenance"):
                    select("child", MOCKED_MAINTENANCE_WORK, expected, expected, root)
                p.rmdir()
                alias = root / "fixture-alias"
                alias.write_bytes(content)
                p.symlink_to(alias)
                with self.assertRaisesRegex(ValueError, "nonregular mocked readiness maintenance"):
                    select("child", MOCKED_MAINTENANCE_WORK, expected, expected, root)
                p.unlink()
                alias.unlink()
                p.write_bytes(content)
            p = root / MOCKED_FIXTURE
            p.write_bytes(verified + b"\n")
            with self.assertRaisesRegex(ValueError, "wrong reviewed mocked readiness fixture bytes"):
                select("child", MOCKED_MAINTENANCE_WORK, expected, expected, root)

    def test_mocked_readiness_exact_cumulative_fixture_keeps_all_prior_routes(self):
        from guard import MOCKED_FIXTURE, MOCKED_MAINTENANCE_WORK
        from recipes import (
            ADAPTERS,
            DEDICATED,
            DRAWER_FIXTURE,
            H_FILES,
            MOCKED_MAINTENANCE_FILES,
            QUALIFICATIONS,
            extras,
            qualification_extras,
            route,
            select,
        )

        verified = (Path(__file__).resolve().parents[3] / MOCKED_FIXTURE).read_bytes()
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            combined = set(H_FILES) | {DRAWER_FIXTURE}
            for spec in ADAPTERS.values():
                combined.update(spec["required"] | spec["files"])
            for path in combined | {MOCKED_FIXTURE}:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(verified if path == MOCKED_FIXTURE else b"data-only\n")
            before = select("parent", (), (), combined, root)
            cumulative = combined | {MOCKED_FIXTURE}
            self.assertTrue(MOCKED_MAINTENANCE_FILES <= cumulative)
            after = select("parent", (), {MOCKED_FIXTURE}, cumulative, root)
            self.assertEqual(before, list(ADAPTERS))
            self.assertEqual(after, before)
            for job in ("standard", *DEDICATED):
                self.assertEqual(route(after, job), route(before, job))
                self.assertEqual(extras(after, job), extras(before, job))
            for qualification in QUALIFICATIONS:
                self.assertEqual(
                    qualification_extras(after, qualification),
                    qualification_extras(before, qualification),
                )
            with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                select("parent", (), (), cumulative | {"tests/unit/arbitrary.py"}, root)
            with self.assertRaisesRegex(ValueError, "incomplete or unscoped cumulative"):
                select("parent", MOCKED_MAINTENANCE_WORK, (), cumulative, root)
            with self.assertRaisesRegex(ValueError, "incomplete or unscoped cumulative"):
                select(
                    "parent", (), (), cumulative - {"scripts/perf/v143/README.md"}, root
                )
            p = root / MOCKED_FIXTURE
            p.write_bytes(verified + b"\n")
            with self.assertRaisesRegex(ValueError, "wrong reviewed mocked readiness fixture bytes"):
                select("parent", (), (), cumulative, root)
            p.unlink()
            with self.assertRaisesRegex(ValueError, "missing or nonregular mocked readiness fixture"):
                select("parent", (), (), cumulative, root)

    def test_local_provenance_correction_exact_event_and_inverse_routes(self):
        from guard import LOCAL_PROVENANCE_CORRECTION_BRANCH as branch
        from guard import LOCAL_PROVENANCE_CORRECTION_KIND as kind
        from guard import (
            MOCKED_MAINTENANCE_BRANCH,
            MOCKED_MAINTENANCE_WORK,
        )
        self.assertNotIn(branch, REG)
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(classify(self.e, self.env), (kind, (), self.b, self.h))
        for part, key, value, error in (
            ("head", "ref", branch + "-extra", "not registered"),
            ("head", "ref", kind, "not registered"),
            ("base", "ref", "main", "not registered"),
            ("base", "ref", "another-base", "not registered"),
            ("head", "repo", {"full_name": "other/trishul-ram"}, "fork"),
            ("base", "repo", {"full_name": "other/trishul-ram"}, "fork"),
        ):
            with self.subTest(part=part, key=key, value=value):
                self.setUp()
                self.e["pull_request"]["head"]["ref"] = branch
                self.e["pull_request"][part][key] = value
                with self.assertRaisesRegex(ValueError, error):
                    classify(self.e, self.env)
        self.setUp()
        self.e["pull_request"]["head"]["ref"] = branch
        with self.assertRaisesRegex(ValueError, "not PR merge ref"):
            classify(self.e, {**self.env, "ref": "refs/heads/" + branch})
        self.setUp()
        self.assertEqual(classify(self.e, self.env), ("child", ("H",), self.b, self.h))
        self.e["pull_request"]["head"]["ref"] = MOCKED_MAINTENANCE_BRANCH
        self.assertEqual(classify(self.e, self.env), ("child", MOCKED_MAINTENANCE_WORK, self.b, self.h))
        self.e["pull_request"]["base"]["ref"] = "main"
        self.e["pull_request"]["head"]["ref"] = PARENT
        self.assertEqual(classify(self.e, self.env), ("parent", (), self.b, self.h))

    def test_local_provenance_correction_actual_git_admission_guards(self):
        from guard import LOCAL_PROVENANCE_BLOBS
        from guard import LOCAL_PROVENANCE_CORRECTION_BRANCH as branch
        from guard import LOCAL_PROVENANCE_CORRECTION_FILES as paths
        from guard import LOCAL_PROVENANCE_CORRECTION_KIND as kind
        self.assertEqual(len(paths), 8)
        # Tiny Git-data fixture, not a product checkout or runtime qualification.
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            git(root, "init", "--quiet")
            env = {**os.environ, "GIT_AUTHOR_NAME": "Synthetic metadata",
                   "GIT_COMMITTER_NAME": "Synthetic metadata", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                   "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"}

            def obj(args, value=b""):
                return subprocess.check_output(["git", "-C", str(root), *args], input=value, env=env).decode().strip()

            def tree():
                git(root, "add", "--all")
                return git(root, "write-tree")

            def commit(tree_id, parents=()):
                return obj(["commit-tree", tree_id, *[x for parent in parents for x in ("-p", parent)]], b"synthetic metadata only\n")

            old = {}
            for path in sorted(paths):
                f = root / path
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("old " + path + "\n")
                old[path] = git(root, "hash-object", path)
            base_tree = tree()
            release = commit(obj(["mktree"]))
            base = commit(base_tree, (release,))
            new = {}
            for path in sorted(paths):
                f = root / path
                f.write_text("new " + path + "\n")
                new[path] = git(root, "hash-object", path)
            head_tree = tree()
            sample = sorted(LOCAL_PROVENANCE_BLOBS)[0]
            sample_path = root / sample
            text = sample_path.read_text()
            sample_path.write_text("unexpected admitted file bytes\n")
            wrong_blob_tree = tree()
            sample_path.write_text(text)
            missing = sorted(paths)[0]
            (root / missing).write_text("old " + missing + "\n")
            missing_diff_tree = tree()
            (root / missing).write_text("new " + missing + "\n")
            outside = root / "other-file"
            outside.write_text("extra\n")
            extra_diff_tree = tree()
            outside.unlink()
            git(root, "add", "--all")
            git(root, "update-index", "--chmod=+x", sample)
            wrong_mode_tree = git(root, "write-tree")
            git(root, "update-index", "--chmod=-x", sample)
            wrong_base = commit(obj(["mktree"]), (release,))
            fixtures = {path: (old[path], new[path]) for path in LOCAL_PROVENANCE_BLOBS}
            cases = (
                (base, (base,), head_tree, head_tree, (), None),
                (wrong_base, (wrong_base,), head_tree, head_tree, (), "base tree"),
                (base, (release,), head_tree, head_tree, (), "sole parent"),
                (base, (base,), head_tree, wrong_blob_tree, (), "merged tree"),
                (base, (base,), wrong_blob_tree, wrong_blob_tree, (), "head blob"),
                (base, (base,), missing_diff_tree, missing_diff_tree, (), "diff must be exact"),
                (base, (base,), extra_diff_tree, extra_diff_tree, (), "diff must be exact"),
                (base, (base,), wrong_mode_tree, wrong_mode_tree, (), "nonregular"),
                (base, (base,), head_tree, head_tree, ("H",), "mixed"),
            )
            with patch("guard.LOCAL_PROVENANCE_BASE_TREE", base_tree), patch("guard.LOCAL_PROVENANCE_BLOBS", fixtures):
                for b, hp, ht, mt, ids, error in cases:
                    with self.subTest(error=error):
                        h = commit(ht, hp)
                        merge = commit(mt, (b, h))
                        git(root, "checkout", "--quiet", "--detach", merge)
                        classification = (kind, ids, b, h)
                        if error is not None:
                            with self.assertRaisesRegex(ValueError, error):
                                checkout(root, classification, merge, release)
                            continue
                        d = checkout(root, classification, merge, release)
                        self.assertEqual((d["base"], d["head"], d["merge"], d["baseline"], d["packets"]),
                                         (b, h, merge, release, []))
                        self.assertEqual((d["event_mode"], d["event_base_ref"], d["event_head_ref"],
                                          d["corrective_base_tree"], d["mode"], d["comparison_mode"]),
                                         (kind, PARENT, branch, base_tree, "parent", "pinned-release-cumulative"))
                        for wrong in ((kind, (), release, h), (kind, (), b, b)):
                            with self.assertRaisesRegex(ValueError, "parents"):
                                checkout(root, wrong, merge, release)
                        # Ordinary parent and child contexts retain exactly their old keys/baselines.
                        for regular, baseline, mode in ((("parent", (), b, h), release, "parent"),
                                                        (("child", ("H",), b, h), b, "child")):
                            old_context = checkout(root, regular, merge, release)
                            self.assertEqual((old_context["baseline"], old_context["mode"]), (baseline, mode))
                            self.assertNotIn("event_mode", old_context)
                            self.assertNotIn("comparison_mode", old_context)

    def test_local_provenance_correction_exact_selector_census_and_no_mixed_admission(self):
        from guard import LOCAL_PROVENANCE_CORRECTION_FILES as paths
        from guard import LOCAL_PROVENANCE_CORRECTION_KIND as kind
        from guard import (
            MOCKED_FIXTURE,
            MOCKED_MAINTENANCE_WORK,
        )
        from recipes import (
            ADAPTERS,
            DRAWER_FIXTURE,
            H_FILES,
            LOCAL_EMPTY_PACKET,
            LOCAL_EMPTY_STABILITY,
            MOCKED_MAINTENANCE_FILES,
            QUALIFICATIONS,
            extras,
            route,
            select,
        )
        from recipes import LOCAL_PROVENANCE_CUMULATIVE_ADAPTERS as census
        self.assertEqual(paths, {".github/workflows/perf-v143.yml", *("scripts/perf/v143/" + p for p in (
            "README.md", "ci.py", "guard.py", "recipes.py", "test_guard.py",
            "local_empty_stability_gate.py", "test_local_empty_stability_adapter.py",
        ))})
        self.assertEqual(census, ("N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID", "FRONTIER",
                                  "S3-ADVISORY", "LIFE-SRC.elasticsearch-source", "SORT-POLICY",
                                  "PARQUET-PART-ADVISORY", "WS-CLEAN-EOF", "INFLUX-PRECISION",
                                  "INFLUX-SOURCE-NATIVE-TIME", "LOCAL-EMPTY-STABILITY"))
        verified = (Path(__file__).resolve().parents[3] / MOCKED_FIXTURE).read_bytes()
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            common = set(H_FILES) | {DRAWER_FIXTURE} | set(MOCKED_MAINTENANCE_FILES) | set(paths)
            cumulative = common | set().union(*(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in census))
            for path in cumulative:
                f = root / path
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(verified if path == MOCKED_FIXTURE else b"synthetic metadata-only\n")
            active = select(kind, (), paths, cumulative, root)
            self.assertEqual(active, list(census))
            self.assertEqual(active, select("parent", (), (), cumulative, root))
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(route(active, "standard"), [x for x in census if x not in ("AUTH", "FRONTIER")])
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(route(active, "frontier-linux"), ["FRONTIER"])
            self.assertEqual([p for p in route(active, "standard") if p in QUALIFICATIONS],
                             ["S3-ADVISORY", "LIFE-SRC.elasticsearch-source", "WS-CLEAN-EOF", "INFLUX-PRECISION",
                              "INFLUX-SOURCE-NATIVE-TIME", LOCAL_EMPTY_STABILITY])
            local = ADAPTERS[LOCAL_EMPTY_STABILITY]
            self.assertEqual(select("child", (LOCAL_EMPTY_PACKET,), local["required"] | local["files"], cumulative, root),
                             [LOCAL_EMPTY_STABILITY])
            for missing in paths:
                with self.assertRaisesRegex(ValueError, "diff must be exact"):
                    select(kind, (), paths - {missing}, cumulative, root)
            for extra in (MOCKED_FIXTURE, "tram/connectors/local/source.py", ".github/workflows/ci.yml"):
                with self.assertRaisesRegex(ValueError, "diff must be exact"):
                    select(kind, (), paths | {extra}, cumulative, root)
            for packets in (("H",), (LOCAL_EMPTY_PACKET,), MOCKED_MAINTENANCE_WORK):
                with self.assertRaisesRegex(ValueError, "mixed"):
                    select(kind, packets, paths, cumulative, root)
                with self.assertRaises(ValueError):
                    select("child", packets, paths, cumulative, root)
            with self.assertRaisesRegex(ValueError, "baseline"):
                select(kind, (), paths, cumulative - {MOCKED_FIXTURE}, root)
            without_sort = common | set().union(*(ADAPTERS[p]["required"] | ADAPTERS[p]["files"]
                                                   for p in census if p != "SORT-POLICY"))
            with self.assertRaisesRegex(ValueError, "cumulative census"):
                select(kind, (), paths, without_sort, root)
            p = root / sorted(paths)[0]
            p.unlink()
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select(kind, (), paths, cumulative, root)
            p.symlink_to(root / MOCKED_FIXTURE)
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select(kind, (), paths, cumulative, root)
            p.unlink()
            p.touch()
            (root / MOCKED_FIXTURE).write_bytes(verified + b"\n")
            with self.assertRaisesRegex(ValueError, "wrong reviewed mocked readiness fixture bytes"):
                select(kind, (), paths, cumulative, root)

    def test_local_provenance_correction_workflow_predicate_matrix(self):
        # Parse only the actual simple Boolean job predicates; never execute a workflow.
        import ast
        import re

        from guard import LOCAL_PROVENANCE_CORRECTION_BRANCH as branch
        wf = (Path(__file__).resolve().parents[3] / ".github/workflows/perf-v143.yml").read_text()
        def predicate(job):
            match = re.search(rf"(?ms)^  {re.escape(job)}:\n.*?^    if: >-\n((?:^      [^\n]*\n)+)", wf)
            self.assertIsNotNone(match)
            return " ".join(line.strip() for line in match.group(1).splitlines())
        expressions = {job: predicate(job) for job in ("run", "auth-postgres", "frontier-linux")}
        same = "github.repository == 'tosumitdhaka/trishul-ram' && "
        head_same = "github.event.pull_request.head.repo.full_name == github.repository && "
        base_same = "github.event.pull_request.base.repo.full_name == github.repository && "
        parent = "(github.base_ref == 'main' && github.head_ref == 'perf/v1.14.3-integration')"
        correction = f"(github.base_ref == 'perf/v1.14.3-integration' && github.head_ref == '{branch}')"
        auth = "(github.base_ref == 'perf/v1.14.3-integration' && github.head_ref == 'perf/v1.14.3-auth')"
        frontier = "(github.base_ref == 'perf/v1.14.3-integration' && github.head_ref == 'perf/v1.14.3-frontier')"
        self.assertEqual(expressions["run"], same + head_same + f"({parent} || github.base_ref == 'perf/v1.14.3-integration')")
        self.assertEqual(expressions["auth-postgres"], same + base_same + head_same + f"({parent} || {auth} || {correction})")
        self.assertEqual(expressions["frontier-linux"], "${{ !cancelled() && " + same + base_same + head_same + f"({parent} || {frontier} || {correction})" + " }}")

        def condition(expression, repo, base_repo, head_repo, br, hr, cancelled):
            expression = expression.removeprefix("${{").removesuffix("}}").strip()
            values = {
                "github.event.pull_request.base.repo.full_name": base_repo,
                "github.event.pull_request.head.repo.full_name": head_repo,
                "github.repository": repo, "github.base_ref": br, "github.head_ref": hr,
            }
            for key, value in sorted(values.items(), key=lambda item: -len(item[0])):
                expression = expression.replace(key, repr(value))
            expression = expression.replace("!cancelled()", repr(not cancelled)).replace("&&", " and ").replace("||", " or ")
            def boolean(node):
                if isinstance(node, ast.Constant) and type(node.value) in (str, bool):
                    return node.value
                if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                    return boolean(node.left) == boolean(node.comparators[0])
                if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
                    values = [boolean(x) for x in node.values]
                    return all(values) if isinstance(node.op, ast.And) else any(values)
                self.fail("unexpected non-Boolean workflow predicate node: " + ast.dump(node))
            return boolean(ast.parse(expression, mode="eval").body)

        # This matrix tests explicit job predicates and guard admission separately.
        # The old standard job intentionally schedules ordinary integration-target
        # heads; for unknown refs or a wrong base repo, classify fails closed.
        # Cancellation below denotes the explicit !cancelled predicate, not
        # GitHub's implicit job success/cancellation status functions.
        cases = (
            (R,R,R,PARENT,branch,False,(True,True,True),True),
            (R,R,R,PARENT,branch,True,(True,True,False),True),
            (R,R,R,"main",PARENT,False,(True,True,True),True),
            (R,R,R,"main",PARENT,True,(True,True,False),True),
            (R,R,R,PARENT,"perf/v1.14.3-auth",False,(True,True,False),True),
            (R,R,R,PARENT,"perf/v1.14.3-frontier",False,(True,False,True),True),
            (R,R,R,PARENT,"perf/v1.14.3-frontier",True,(True,False,False),True),
            (R,R,R,PARENT,"perf/v1.14.3-mocked-readiness-test-maintenance",False,(True,False,False),True),
            (R,R,R,PARENT,"perf/v1.14.3-protobuf-local-schema-identity",False,(True,False,False),True),
            (R,R,R,PARENT,branch+"-suffix",False,(True,False,False),False),
            (R,R,R,PARENT,"perf/unknown",False,(True,False,False),False),
            (R,R,"fork/trishul-ram",PARENT,branch,False,(False,False,False),False),
            (R,"fork/trishul-ram",R,PARENT,branch,False,(True,False,False),False),
            ("other/repo",R,R,PARENT,branch,False,(False,False,False),False),
            (R,R,R,"main",branch,False,(False,False,False),False),
            (R,R,R,"other-base",branch,False,(False,False,False),False),
        )
        for repo, base_repo, head_repo, br, hr, cancelled, expected, admitted in cases:
            with self.subTest(base=br, head=hr, repo=repo, base_repo=base_repo, head_repo=head_repo, cancelled=cancelled):
                self.assertEqual(tuple(condition(expr,repo,base_repo,head_repo,br,hr,cancelled) for expr in expressions.values()),expected)
                self.setUp()
                self.env["repo"] = repo
                self.e["pull_request"]["base"].update(ref=br,repo={"full_name":base_repo})
                self.e["pull_request"]["head"].update(ref=hr,repo={"full_name":head_repo})
                if admitted:
                    classify(self.e, self.env)
                else:
                    with self.assertRaises(ValueError):
                        classify(self.e, self.env)

    def test_local_provenance_correction_exact_nonforce_lint_followup_lineage(self):
        from contextlib import ExitStack

        from guard import LOCAL_PROVENANCE_BLOBS, LOCAL_PROVENANCE_LINT_BLOBS
        from guard import LOCAL_PROVENANCE_CORRECTION_FILES as paths
        from guard import LOCAL_PROVENANCE_CORRECTION_KIND as kind

        # Actual synthetic local Git objects verify the one allowed two-commit
        # lineage. Nothing here executes product code or a hosted workflow.
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            git(root, "init", "--quiet")
            env = {**os.environ, "GIT_AUTHOR_NAME": "Synthetic lint metadata",
                   "GIT_COMMITTER_NAME": "Synthetic lint metadata", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                   "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"}

            def obj(args, value=b""):
                return subprocess.check_output(["git", "-C", str(root), *args], input=value, env=env).decode().strip()

            def commit(tree_id, parents=(), label="synthetic lint metadata"):
                return obj(["commit-tree", tree_id, *[x for parent in parents for x in ("-p", parent)]], (label+"\n").encode())

            def tree(contents, executable=None):
                for path, content in contents.items():
                    f = root / path
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(content)
                git(root, "add", "--all")
                if executable is not None:
                    git(root, "update-index", "--chmod=+x", executable)
                result = git(root, "write-tree")
                if executable is not None:
                    git(root, "update-index", "--chmod=-x", executable)
                return result

            def blob(tree_id,path):
                return git(root,"rev-parse",tree_id+":"+path)

            old = {p:"base "+p+"\n" for p in paths}
            initial_contents = {p:"initial "+p+"\n" for p in paths}
            followup_contents = {**initial_contents, **{p:"lint "+p+"\n" for p in LOCAL_PROVENANCE_LINT_BLOBS}}
            base_tree = tree(old)
            release = commit(obj(["mktree"]),label="release")
            base = commit(base_tree,(release,),"base")
            initial_tree = tree(initial_contents)
            initial = commit(initial_tree,(base,),"approved initial")
            final_tree = tree(followup_contents)
            final = commit(final_tree,(initial,),"lint followup")
            other = commit(initial_tree,(base,),"unrelated same-tree ancestor")
            other_head = commit(final_tree,(other,),"unreviewed followup")
            wrong_base = commit(base_tree,(release,),"unreviewed same-tree base")
            wrong_initial_parent = commit(initial_tree,(release,),"wrong parent")
            wrong_initial_head = commit(final_tree,(wrong_initial_parent,),"wrong initial parent followup")
            extra_path = "scripts/perf/v143/README.md"
            guard_path = "scripts/perf/v143/guard.py"
            ci_path = "scripts/perf/v143/ci.py"
            missing_tree = tree({**followup_contents,guard_path:initial_contents[guard_path]})
            extra_tree = tree({**followup_contents,extra_path:"unapproved extra lint change\n"})
            wrong_blob_tree = tree({**followup_contents,ci_path:"wrong final lint blob\n"})
            wrong_mode_tree = tree(followup_contents,executable=guard_path)
            fixtures = {p:(blob(base_tree,p),blob(initial_tree,p)) for p in LOCAL_PROVENANCE_BLOBS}
            lint_fixtures = {p:(blob(initial_tree,p), None if p == guard_path else blob(final_tree,p))
                             for p in LOCAL_PROVENANCE_LINT_BLOBS}
            constants = {"LOCAL_PROVENANCE_BASE_TREE":base_tree,"LOCAL_PROVENANCE_BLOBS":fixtures,
                         "LOCAL_PROVENANCE_LINT_BASE":base,"LOCAL_PROVENANCE_LINT_INITIAL_HEAD":initial,
                         "LOCAL_PROVENANCE_LINT_INITIAL_TREE":initial_tree,"LOCAL_PROVENANCE_LINT_BLOBS":lint_fixtures}
            cases = [
                (base,initial,initial_tree,(),{},None),
                (base,final,final_tree,(),{},None),
                (base,other_head,final_tree,(),{},"sole parent or the exact"),
                (wrong_base,final,final_tree,(),{},"lint followup base"),
                (base,wrong_initial_head,final_tree,(),{"LOCAL_PROVENANCE_LINT_INITIAL_HEAD":wrong_initial_parent},"initial sole parent"),
                (base,final,final_tree,(),{"LOCAL_PROVENANCE_LINT_INITIAL_TREE":base_tree},"initial tree"),
                (base,final,final_tree,(),{"LOCAL_PROVENANCE_LINT_BLOBS":{**lint_fixtures,guard_path:("0"*40,None)}},"intermediate blob"),
                (base,commit(missing_tree,(initial,),"missing guard"),missing_tree,(),{},"lint followup diff"),
                (base,commit(extra_tree,(initial,),"extra path"),extra_tree,(),{},"lint followup diff"),
                (base,commit(wrong_blob_tree,(initial,),"wrong lint blob"),wrong_blob_tree,(),{},"followup blob"),
                (base,commit(wrong_mode_tree,(initial,),"executable guard"),wrong_mode_tree,(),{},"nonregular"),
                (base,commit(final_tree,(final,),"arbitrary third commit"),final_tree,(),{},"sole parent or the exact"),
                (base,final,final_tree,("H",),{},"mixed"),
                (base,final,wrong_blob_tree,(),{},"merged tree"),
            ]
            tree(initial_contents)
            for index,(b,h,mt,ids,overrides,error) in enumerate(cases):
                with self.subTest(index=index,error=error), ExitStack() as stack:
                    for name,value in {**constants,**overrides}.items():
                        stack.enter_context(patch("guard."+name,value))
                    merge = commit(mt,(b,h),f"synthetic merge {index}")
                    git(root,"checkout","--quiet","--detach",merge)
                    if error is not None:
                        with self.assertRaisesRegex(ValueError,error):
                            checkout(root,(kind,ids,b,h),merge,release)
                        continue
                    d = checkout(root,(kind,ids,b,h),merge,release)
                    self.assertEqual((d["head"],d["base"],d["baseline"],d["event_mode"]),(h,b,release,kind))
                    if h == initial:
                        self.assertNotIn("corrective_followup",d)
                    else:
                        self.assertEqual((d["corrective_followup"],d["corrective_intermediate"],d["corrective_intermediate_tree"]),
                                         ("lint-only-181",initial,initial_tree))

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
            with self.assertRaisesRegex(ValueError, "incomplete"):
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

    def test_dedicated_auth_routing_and_scope(self):
        from types import SimpleNamespace

        from ci import lane_scope, run_adapters
        from recipes import (
            AUTH_HARNESS,
            AUTH_PRODUCT,
            H_FILES,
            LOCAL_HARNESS,
            LOCAL_PRODUCT,
            SHARD_HARNESS,
            SHARD_PRODUCT,
            extras,
            route,
            select,
        )

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            for path in (
                AUTH_PRODUCT
                | AUTH_HARNESS
                | LOCAL_PRODUCT
                | LOCAL_HARNESS
                | SHARD_PRODUCT
                | SHARD_HARNESS
            ):
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            before = LOCAL_PRODUCT | LOCAL_HARNESS | SHARD_PRODUCT | SHARD_HARNESS | H_FILES
            child = AUTH_PRODUCT | AUTH_HARNESS | H_FILES
            combined = before | child
            self.assertEqual(select("child", ("AUTH",), child, combined, root), ["AUTH"])
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, ["N-LOCAL", "SHARD-ACK", "AUTH"])
            self.assertEqual(route(active, "standard"), ["N-LOCAL", "SHARD-ACK"])
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["AUTH"]), "msgpack_ser")
            self.assertEqual(extras(active, "auth-postgres"), "dev,manager")
            for incomplete in ({next(iter(AUTH_PRODUCT))}, AUTH_HARNESS):
                with self.assertRaisesRegex(ValueError, "partial|explicit reviewed"):
                    select("parent", (), (), before | incomplete, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), {"tram/models/pipeline.py"}, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select("child", ("AUTH",), child | SHARD_PRODUCT, combined, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/private-future.py"}, root)
            with self.assertRaisesRegex(ValueError, "not applicable"):
                lane_scope({"active_adapters": ["N-LOCAL"]}, "auth-postgres")
            ev = root / "evidence"
            ev.mkdir()
            invocations = []

            def fake_import(name):
                receipts = {
                    "case_nlocal": "nlocal-complete.json",
                    "case_shard_ack": "shard-complete.json",
                    "case_auth": "auth-report.json",
                }

                def run(*args):
                    invocations.append(name)
                    (ev / receipts[name]).touch()

                return SimpleNamespace(run=run)

            d = {"active_adapters": active}
            with (
                patch("ci.verify_auth", return_value={"focused_tests": 8}) as proof,
                patch("ci.importlib.import_module", side_effect=fake_import),
            ):
                a, result = run_adapters(d, "standard", root, root, root, ev, root)
                self.assertEqual(a, ["N-LOCAL", "SHARD-ACK"])
                self.assertIsNone(result)
                proof.assert_not_called()
                self.assertEqual(invocations, ["case_nlocal", "case_shard_ack"])
                self.assertFalse((ev / "auth-report.json").exists())
                a, result = run_adapters(d, "auth-postgres", root, root, root, ev, root)
                self.assertEqual(a, ["AUTH"])
                self.assertEqual(result, {"focused_tests": 8})
                self.assertEqual(invocations, ["case_nlocal", "case_shard_ack", "case_auth"])
                proof.assert_called_once_with(ev, d)
            (root / "scripts/perf/v143/auth_trial.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("AUTH",), child, combined, root)

    def test_auth_receipt_census_rejects_stale_or_incomplete_evidence(self):
        import copy
        import xml.etree.ElementTree as ET

        from auth_gate import BACKENDS, CASES, PROVENANCE, TESTS, verify_auth
        from guard import digest

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            d = {k: "exact-" + k for k in PROVENANCE}
            d["baseline"] = "a" * 40
            d["baseline_tree"] = "b" * 40
            d["merge"] = "c" * 40
            d["candidate_tree"] = "d" * 40

            def write(name, data):
                (root / name).write_text(json.dumps(data))

            def lines(name, records):
                p = root / name
                p.write_text("".join(json.dumps(r) + "\n" for r in records))
                return digest(p.read_bytes())

            design = {
                "provenance": d,
                "anchor": [PIN, TREE],
                "blocks": 8,
                "reps": 6,
                "warmups_per_block": 1,
                "backends": list(BACKENDS),
            }
            write("auth-design.json", design)
            xml = ET.Element("testsuite")
            for name in sorted(TESTS):
                ET.SubElement(xml, "testcase", name=name)
            ET.ElementTree(xml).write(root / "auth-focused.xml")

            def rows(backends, study):
                out = []
                for backend in backends:
                    for block in range(8):
                        for side in ("A", "B"):
                            b = {"backend": backend, "version": "3.46.1", "file": "history.sqlite"}
                            if backend == "postgresql":
                                b = {
                                    "backend": backend,
                                    "database": "tram_auth_history_test",
                                    "schema": "auth_bench_"
                                    + f"{block * 2 + (side == 'B') + (0 if study == 'initial' else 16):032x}",
                                    "version": "PostgreSQL 17.12",
                                }
                            out.append(
                                {
                                    "backend": b,
                                    "block": block,
                                    "side": side,
                                    "study": study,
                                    "source": [d["baseline"], d["baseline_tree"]]
                                    if side == "A"
                                    else [d["merge"], d["candidate_tree"]],
                                    "modules": {
                                        "tram/api/routers/runs.py": "a" * 64,
                                        "tram/pipeline/manager.py": "b" * 64,
                                    },
                                    "fixtures": {"queue": "c" * 64, "terminal": "d" * 64},
                                    "cases": {
                                        k: {
                                            "actual": 5,
                                            "expect": 5,
                                            "required_observed": 5,
                                            "samples_ns": [10] * 6,
                                            "probe": {"history_statements": 1},
                                        }
                                        for k in CASES
                                    },
                                }
                            )
                return out

            first = rows(BACKENDS, "initial")
            initial_sha = lines("auth-raw.jsonl", first)
            summary = {
                b: {k: {"equal_consumer_work": True, "paired_median_B_over_A": 1.0} for k in CASES}
                for b in BACKENDS
            }
            summary["sqlite"]["admin_count"]["paired_median_B_over_A"] = 1.1
            summary["sqlite"]["sparse_page0"] = {
                "equal_consumer_work": False,
                "paired_median_B_over_A": None,
            }
            triggers = {"sqlite": ["admin_count"]}
            repeated = {"sqlite": copy.deepcopy(summary["sqlite"])}
            repeat_rows = rows(["sqlite"], "repeat")
            repeat_sha = lines("auth-repeat-raw.jsonl", repeat_rows)
            plan = {
                "raw_sha256": initial_sha,
                "triggered_profiles": triggers,
                "backends": ["sqlite"],
                "max_studies_per_backend": 2,
                "same_blocks_and_seeds": True,
                "threshold": 1.05,
            }
            write("auth-repeat-plan.json", plan)
            dispositions = {}
            for k, row in summary["sqlite"].items():
                r = row["paired_median_B_over_A"]
                dispositions[k] = {
                    "initial_paired_B_over_A": r,
                    "repeat_paired_B_over_A": r,
                    "status": "persistent-adverse-review-required"
                    if k == "admin_count"
                    else "incorrect-to-correct; no speed comparison"
                    if r is None
                    else "neither-study-triggered",
                }
            report = {
                "provenance": d,
                "tested": sorted(TESTS),
                "summary": summary,
                "raw_sha256": initial_sha,
                "repeat": {
                    "triggered_profiles": triggers,
                    "backends": ["sqlite"],
                    "summary": repeated,
                    "raw_sha256": repeat_sha,
                    "arm_receipts": 16,
                    "disposition": {"sqlite": dispositions},
                    "pending_adverse_profiles": ["sqlite/admin_count"],
                },
                "performance_disposition": "review-required",
            }
            write("auth-report.json", report)
            self.assertEqual(
                verify_auth(root, d)["pending_adverse_profiles"], ["sqlite/admin_count"]
            )
            (root / "auth-repeat-raw.jsonl").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                verify_auth(root, d)
            lines("auth-repeat-raw.jsonl", repeat_rows)
            bad = copy.deepcopy(first)
            bad[0]["source"][0] = "0" * 40
            lines("auth-raw.jsonl", bad)
            with self.assertRaisesRegex(ValueError, "source/tree drift"):
                verify_auth(root, d)
            bad = copy.deepcopy(first)
            bad[-1]["backend"]["version"] = "PostgreSQL 16.9"
            lines("auth-raw.jsonl", bad)
            with self.assertRaisesRegex(ValueError, "PostgreSQL identity"):
                verify_auth(root, d)
            lines("auth-raw.jsonl", first)
            ET.SubElement(xml[0], "skipped")
            ET.ElementTree(xml).write(root / "auth-focused.xml")
            with self.assertRaisesRegex(ValueError, "focused"):
                verify_auth(root, d)
            xml[0].remove(xml[0][0])
            ET.ElementTree(xml).write(root / "auth-focused.xml")
            report["repeat"]["pending_adverse_profiles"] = []
            write("auth-report.json", report)
            with self.assertRaisesRegex(ValueError, "signals lost"):
                verify_auth(root, d)

            # No initial trigger requires no repeat, not a missing planned repeat.
            summary["sqlite"]["admin_count"]["paired_median_B_over_A"] = 1.0
            plan.update(triggered_profiles={}, backends=[])
            report.update(performance_disposition="no-initial-threshold-trigger")
            report["repeat"] = {
                "triggered_profiles": {},
                "backends": [],
                "summary": {},
                "raw_sha256": None,
                "arm_receipts": 0,
                "disposition": {},
                "pending_adverse_profiles": [],
            }
            (root / "auth-repeat-raw.jsonl").unlink()
            write("auth-repeat-plan.json", plan)
            write("auth-report.json", report)
            self.assertEqual(verify_auth(root, d)["repeat_arms"], 0)
            lines("auth-repeat-raw.jsonl", repeat_rows)
            with self.assertRaisesRegex(ValueError, "unexpected AUTH repeat"):
                verify_auth(root, d)

    def test_window_shared_exclusive_scope_and_job_routing(self):
        from types import SimpleNamespace

        from ci import run_adapters
        from recipes import (
            AUTH_HARNESS,
            AUTH_PRODUCT,
            H_FILES,
            LOCAL_HARNESS,
            LOCAL_PRODUCT,
            SHARD_HARNESS,
            SHARD_PRODUCT,
            WINDOW_HARNESS,
            WINDOW_PRODUCT,
            extras,
            route,
            select,
        )

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            prior = (
                LOCAL_PRODUCT
                | LOCAL_HARNESS
                | SHARD_PRODUCT
                | SHARD_HARNESS
                | AUTH_PRODUCT
                | AUTH_HARNESS
                | H_FILES
            )
            child = WINDOW_PRODUCT | WINDOW_HARNESS | H_FILES
            combined = prior | child
            for path in combined:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            # Prior Local/Shard already touched both shared runtime files.
            self.assertEqual(
                select("parent", (), prior, prior, root), ["N-LOCAL", "SHARD-ACK", "AUTH"]
            )
            self.assertEqual(select("child", ("WINDOW",), child, combined, root), ["WINDOW"])
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW"])
            self.assertEqual(route(active, "standard"), ["N-LOCAL", "SHARD-ACK", "WINDOW"])
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["WINDOW"]), "msgpack_ser,dev,manager")
            self.assertEqual(extras(active, "auth-postgres"), "dev,manager")
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {"tram/transforms/window_aggregate.py"}, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {"tram/pipeline/state_store.py"}, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", ("WINDOW",), WINDOW_HARNESS, combined, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select("child", ("WINDOW",), child | {"tram/api/routers/runs.py"}, combined, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/private-future.py"}, root)
            ev = root / "evidence"
            ev.mkdir()
            calls = []

            def fake_import(name):
                paths = {
                    "case_nlocal": "nlocal-complete.json",
                    "case_shard_ack": "shard-complete.json",
                    "case_window": "window-complete.json",
                    "case_auth": "auth-report.json",
                }

                def run(*args):
                    calls.append(name)
                    (ev / paths[name]).touch()

                return SimpleNamespace(run=run)

            d = {"active_adapters": active}
            with (
                patch("ci.verify_window", return_value={"focused_tests": 241}) as window_proof,
                patch("ci.verify_auth", return_value={"focused_tests": 8}) as auth_proof,
                patch("ci.importlib.import_module", side_effect=fake_import),
            ):
                a, result = run_adapters(d, "standard", root, root, root, ev, root)
                self.assertEqual(a, ["N-LOCAL", "SHARD-ACK", "WINDOW"])
                self.assertEqual(result, {"window_receipt_gate": {"focused_tests": 241}})
                window_proof.assert_called_once_with(ev, d, root)
                auth_proof.assert_not_called()
                self.assertEqual(calls, ["case_nlocal", "case_shard_ack", "case_window"])
                a, result = run_adapters(d, "auth-postgres", root, root, root, ev, root)
                self.assertEqual(a, ["AUTH"])
                auth_proof.assert_called_once_with(ev, d)
                self.assertEqual(
                    calls, ["case_nlocal", "case_shard_ack", "case_window", "case_auth"]
                )
            (root / "scripts/perf/v143/window_probe.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("WINDOW",), child, combined, root)

    def test_window_raw_test_and_seed_receipt_controls(self):
        import copy
        import xml.etree.ElementTree as ET

        from guard import digest
        from window_gate import (
            MEMORY,
            SEEDS,
            STAGES,
            TEST_COUNTS,
            UNITS,
            benchmarks,
            test_census,
            verified_files,
        )

        # Explicitly synthetic validator fixture, never a real product receipt.
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            src = root / "src"
            (src / "tests/unit").mkdir(parents=True)
            xml = ET.Element("testsuite")
            hashes = {}
            for module, count in TEST_COUNTS.items():
                p = src / "tests/unit" / (module + ".py")
                p.write_text("# synthetic hash control")
                hashes[module] = digest(p.read_bytes())
                for i in range(count):
                    ET.SubElement(
                        xml, "testcase", classname="tests.unit." + module, name=f"synthetic_{i}"
                    )
            ET.ElementTree(xml).write(raw / "tests.xml")
            (raw / "oracle-controls.log").write_text("Ran 4 tests in 0.01s\n\nOK\n")
            report = {
                "tests": TEST_COUNTS,
                "test_file_sha256": hashes,
                "seeds": list(SEEDS),
                "pairs_per_seed": 8,
                "one_warmup_per_arm": True,
                "benchmark": {},
            }
            test_census(raw, report, src)
            ET.SubElement(xml[0], "skipped")
            ET.ElementTree(xml).write(raw / "tests.xml")
            with self.assertRaisesRegex(ValueError, "failed WINDOW JUnit"):
                test_census(raw, report, src)
            xml[0].remove(xml[0][0])
            ET.ElementTree(xml).write(raw / "tests.xml")
            p = src / "tests/unit/test_window_aggregate_structured.py"
            p.write_text("# wrong tested hash")
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                test_census(raw, report, src)
            p.write_text("# synthetic hash control")

            def same(x):
                return {"median": x, "MAD": 0, "min": x, "max": x}

            def study(seed, mode, attempt, adverse):
                fixture = digest(str(seed).encode())
                output = "b" * 64
                states = {"A": "c" * 64, "B": "c" * 64 if mode == "legacy" else "d" * 64}
                sizes = {"A": 248335, "B": 248335 if mode == "legacy" else 254857}

                def arm(side):
                    times = {
                        stage: {
                            unit: 110 if side == "B" and stage in adverse else 100 for unit in UNITS
                        }
                        for stage in STAGES
                    }
                    return {
                        "seed": seed,
                        "mode": "legacy" if side == "A" else mode,
                        "rows": 10000,
                        "groups": 1300,
                        "fixture_sha256": fixture,
                        "ordered_output_sha256": output,
                        "state_sha256": states[side],
                        "state_bytes": sizes[side],
                        **{k: 100 for k in MEMORY if k != "state_bytes"},
                        "timing": times,
                    }

                a, b = arm("A"), arm("B")
                rows = [{"warmups": [a, b]}] + [
                    {
                        "index": i,
                        "order": ["A", "B"] if (i % 2 == 0) == (seed != 143) else ["B", "A"],
                        "runs": {"A": a, "B": b},
                    }
                    for i in range(8)
                ]
                name = f"{mode}-{seed}-{attempt}.jsonl"
                (raw / name).write_text("".join(json.dumps(x) + "\n" for x in rows))
                summary = {
                    stage + "/" + u: {
                        "baseline": same(100),
                        "candidate": same(b["timing"][stage][u]),
                        "paired_B_over_A": same(b["timing"][stage][u] / 100),
                    }
                    for stage in STAGES
                    for u in UNITS
                }
                memory = {k: {"A": same(a[k]), "B": same(b[k])} for k in MEMORY}
                return {
                    "summary": summary,
                    "memory": memory,
                    "raw": name,
                    "pairs": 8,
                    "trigger_metrics": [
                        k for k, v in summary.items() if v["paired_B_over_A"]["median"] > 1.05
                    ],
                    "fixture_sha256": fixture,
                    "ordered_output_sha256": output,
                }

            for seed in SEEDS:
                first = study(seed, "legacy", 1, {"apply"} if seed == 42 else set())
                repeat = study(seed, "legacy", 2, {"apply", "serialize"}) if seed == 42 else None
                cost = study(seed, "v2", 1, set(STAGES))
                v = {
                    "default": first,
                    "default_repeat": repeat,
                    "explicit_v2_cost": cost,
                    "repeated_default_adverses": sorted(
                        set(first["trigger_metrics"]) & set(repeat["trigger_metrics"])
                    )
                    if repeat
                    else [],
                }
                report["benchmark"][str(seed)] = v
                (raw / f"estimates-{seed}.json").write_text(json.dumps(v))
            outcome = benchmarks(raw, report)
            self.assertEqual(outcome["performance_disposition"], "review-required")
            self.assertEqual(
                outcome["default_phase_adverse"]["42"]["repeat_only"],
                ["serialize/cpu_ns", "serialize/wall_ns"],
            )
            manifest = {p.name: digest(p.read_bytes()) for p in raw.iterdir()}
            verified_files(raw, manifest)
            p = raw / "legacy-42-2.jsonl"
            original = p.read_bytes()
            p.unlink()
            with self.assertRaisesRegex(ValueError, "missing WINDOW receipt"):
                benchmarks(raw, report)
            p.write_bytes(original)
            records = [json.loads(x) for x in original.splitlines()]
            records[1]["runs"]["B"]["seed"] = 143
            p.write_text("".join(json.dumps(x) + "\n" for x in records))
            with self.assertRaisesRegex(ValueError, "wrong WINDOW arm"):
                benchmarks(raw, report)
            with self.assertRaisesRegex(ValueError, "stale WINDOW raw"):
                verified_files(raw, manifest)
            p.write_bytes(original)
            wrong = copy.deepcopy(report)
            wrong["benchmark"]["42"]["default_repeat"] = None
            (raw / "estimates-42.json").write_text(json.dumps(wrong["benchmark"]["42"]))
            with self.assertRaisesRegex(ValueError, "repeat required"):
                benchmarks(raw, wrong)
            (raw / "estimates-42.json").write_text(json.dumps(report["benchmark"]["42"]))
            (raw / "legacy-143-2.jsonl").write_bytes(original)
            with self.assertRaisesRegex(ValueError, "extra studies"):
                benchmarks(raw, report)

    def test_slots_real_packet_partial_adapter_scope(self):
        from types import SimpleNamespace

        from ci import run_adapters
        from recipes import (
            ADAPTERS,
            AUTH_HARNESS,
            AUTH_PRODUCT,
            H_FILES,
            LOCAL_HARNESS,
            LOCAL_PRODUCT,
            SHARD_HARNESS,
            SHARD_PRODUCT,
            SLOTS_ID_HARNESS,
            SLOTS_ID_PRODUCT,
            WINDOW_HARNESS,
            WINDOW_PRODUCT,
            extras,
            route,
            select,
        )

        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-slots-id"
        self.assertEqual(self.go()["packets"], ["SLOTS"])
        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-slots"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        self.assertEqual(ADAPTERS["SLOTS-ID"]["packet"], "SLOTS")
        self.assertIn("partial A0101", ADAPTERS["SLOTS-ID"]["scope"])
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            prior = (
                LOCAL_PRODUCT
                | LOCAL_HARNESS
                | SHARD_PRODUCT
                | SHARD_HARNESS
                | AUTH_PRODUCT
                | AUTH_HARNESS
                | WINDOW_PRODUCT
                | WINDOW_HARNESS
                | H_FILES
            )
            child = SLOTS_ID_PRODUCT | SLOTS_ID_HARNESS | H_FILES
            combined = prior | child
            for path in combined:
                q = root / path
                q.parent.mkdir(parents=True, exist_ok=True)
                q.touch()
            self.assertEqual(
                select("parent", (), prior, prior, root), ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW"]
            )
            self.assertEqual(select("child", ("SLOTS",), child, combined, root), ["SLOTS-ID"])
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", ("SLOTS-ID",), child, combined, root)
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID"])
            self.assertEqual(
                route(active, "standard"), ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID"]
            )
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["SLOTS-ID"]), "msgpack_ser,dev,manager")
            self.assertEqual(extras(active, "auth-postgres"), "dev,manager")
            for path in ("tests/unit/test_slot_identity.py", "tram/api/routers/health.py"):
                with self.assertRaisesRegex(ValueError, "partial"):
                    select("parent", (), (), prior | {path}, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", ("SLOTS",), SLOTS_ID_HARNESS, combined, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select(
                    "child",
                    ("SLOTS",),
                    child | {"tram/transforms/window_aggregate.py"},
                    combined,
                    root,
                )
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/agent/worker_pool.py"}, root)
            ev = root / "evidence"
            ev.mkdir()
            calls = []

            def fake_import(name):
                paths = {
                    "case_nlocal": "nlocal-complete.json",
                    "case_shard_ack": "shard-complete.json",
                    "case_window": "window-complete.json",
                    "case_auth": "auth-report.json",
                    "case_slots_id": "slots-id-complete.json",
                }

                def run(*args):
                    calls.append(name)
                    (ev / paths[name]).touch()

                return SimpleNamespace(run=run)

            d = {"active_adapters": active}
            with (
                patch("ci.verify_window", return_value={"focused_tests": 241}) as window_proof,
                patch("ci.verify_auth", return_value={"focused_tests": 8}) as auth_proof,
                patch("ci.verify_slots", return_value={"focused_tests": 368}) as slots_proof,
                patch("ci.importlib.import_module", side_effect=fake_import),
            ):
                a, result = run_adapters(d, "standard", root, root, root, ev, root)
                self.assertEqual(a, ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID"])
                self.assertEqual(
                    result,
                    {
                        "window_receipt_gate": {"focused_tests": 241},
                        "slots_id_receipt_gate": {"focused_tests": 368},
                    },
                )
                window_proof.assert_called_once_with(ev, d, root)
                slots_proof.assert_called_once_with(ev, d, root, root, root)
                auth_proof.assert_not_called()
                self.assertEqual(
                    calls, ["case_nlocal", "case_shard_ack", "case_window", "case_slots_id"]
                )
                a, result = run_adapters(d, "auth-postgres", root, root, root, ev, root)
                self.assertEqual(a, ["AUTH"])
                auth_proof.assert_called_once_with(ev, d)
            (root / "scripts/perf/v143/slots_probe.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("SLOTS",), child, combined, root)

    def test_slots_id_receipt_file_node_identity_and_seed_negatives(self):
        import copy
        import random
        import xml.etree.ElementTree as ET

        from guard import digest
        from slots_gate import (
            CENSUS,
            NODES,
            PROFILES,
            SEEDS,
            raw_manifest,
            scale,
            timing,
            worker,
            xml_census,
        )

        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            raw = root / "raw"
            raw.mkdir()
            src = root / "src"
            (src / "tests/unit").mkdir(parents=True)
            # Synthetic same-count XML is NOT the exact approved node census.
            xml = ET.Element("testsuite")
            hashes = {}
            for module, count in CENSUS.items():
                rel = "tests/unit/" + module + ".py"
                p = src / rel
                p.write_text("# synthetic test fingerprint")
                hashes[rel] = digest(p.read_bytes())
                for i in range(count):
                    ET.SubElement(
                        xml, "testcase", classname="tests.unit." + module, name=f"fake_{i}"
                    )
            ET.ElementTree(xml).write(raw / "focused.xml")
            report = {
                "test_files": hashes,
                "tests": {"counts": CENSUS, "unique": 368, "node_digest": NODES},
            }
            with self.assertRaisesRegex(ValueError, "exact 368 node census"):
                xml_census(raw, report, src)
            ET.SubElement(xml[0], "skipped")
            ET.ElementTree(xml).write(raw / "focused.xml")
            with self.assertRaisesRegex(ValueError, "skipped SLOTS-ID"):
                xml_census(raw, report, src)
            # Exact control on slot scale ledger: reject wrong run mapping or inflated total.
            ids = [f"slot-w{i}" for i in range(11)]
            rows = [
                {
                    "index": i,
                    "run": rid,
                    "worker": worker(i),
                    "records": 7 * int(i == 10),
                    "stale": False,
                }
                for i, rid in enumerate(ids)
            ]
            view = {"n": 11, "active": 11, "records": 7, "rows": rows}
            empty = copy.deepcopy(view)
            empty["active"] = 1
            for i, x in enumerate(empty["rows"]):
                x["stale"] = i != 10
            ledger = {
                "n": 11,
                "high": 10,
                "expected_ids": ids,
                "accepted": [[f"http://127.0.0.1:{20000 + i}", rid] for i, rid in enumerate(ids)],
                "mapped_ids": ids.copy(),
                "restores": 2,
                "relaunches": 0,
                "durable_readonly": True,
                "read_calls": [22, 22],
                "live": view,
                "empty": empty,
            }
            self.assertEqual(scale(ledger, True)["distinct"], 11)
            bad = copy.deepcopy(ledger)
            bad["mapped_ids"][1] = ids[10]
            with self.assertRaisesRegex(ValueError, "durable identity"):
                scale(bad, True)
            bad = copy.deepcopy(ledger)
            bad["live"]["records"] = 14
            with self.assertRaisesRegex(ValueError, "physical read ledger"):
                scale(bad, True)
            proof = {
                s: {"ref": [s * 40, "t" * 40], "modules": {"m": "a" * 64}, "fixture": "b" * 64}
                for s in ("A", "B")
            }

            def study(seed, attempt, adverse):
                rng = random.Random(seed)
                counts = [rng.randint(1, 99) for _ in range(4)]
                h = digest(
                    canon([(i, worker(i), f"slot-{seed}-{i}", counts[i], False) for i in range(4)])
                )
                profiles = {}
                for k in PROFILES:
                    b = 110 if k in adverse else 100
                    profiles[k] = {
                        "A": {"p50_ms": 0.0001, "p95_ms": 0.0001, "n": 40},
                        "B": {"p50_ms": b / 1e6, "p95_ms": b / 1e6, "n": 40},
                        "paired_B_over_A": b / 100,
                        "paired_ratios": [b / 100] * 8,
                    }
                for i in range(8):
                    for side in ("A", "B"):
                        series = {
                            k: {
                                "ns": [110 if side == "B" and k in adverse else 100] * 5,
                                "warm_ns": 100,
                                "rpc_per_get": 4,
                                "total": sum(counts),
                                "result_sha256": h,
                            }
                            for k in PROFILES
                        }
                        data = {
                            "src": proof[side]["ref"],
                            "modules": proof[side]["modules"],
                            "fixture_sha256": proof[side]["fixture"],
                            "mode": "timing",
                            "peak_rss_kib": 200,
                            "endpoint_kib": {"Rss": 200, "Pss": 100},
                            "value": {"seed": seed, "profiles": series},
                        }
                        (raw / f"timed-{seed}-{attempt}-{i}-{side}.json").write_text(
                            json.dumps(data)
                        )
                orders = ["AB" if i % 2 == 0 else "BA" for i in range(8)]
                dispatch = []
                for block, order in enumerate(orders):
                    for side in order:
                        j = len(dispatch)
                        name = f"timed-{seed}-{attempt}-{block}-{side}.json"
                        dispatch.append(
                            {
                                "ordinal": j,
                                "block": block,
                                "side": side,
                                "raw_file": name,
                                "sha256": digest((raw / name).read_bytes()),
                                "start_monotonic_ns": 10 + 2 * j,
                                "end_monotonic_ns": 11 + 2 * j,
                            }
                        )
                (raw / f"order-{seed}-{attempt}.json").write_text(
                    json.dumps(
                        {
                            "schema": "slots-id-dispatch-v1",
                            "seed": seed,
                            "pass_number": attempt,
                            "dispatch": dispatch,
                        }
                    )
                )
                return {
                    "seed": seed,
                    "pass_number": attempt,
                    "pairs": 8,
                    "pair_orders": orders,
                    "profiles": profiles,
                    "memory_kib": {
                        s: {"peak_rss_kib": 200, "Rss": 200, "Pss": 100} for s in ("A", "B")
                    },
                    "triggers": [k for k in PROFILES if k in adverse],
                }

            total = {"timing": {}}
            for seed in SEEDS:
                initial = study(seed, 1, {"live-placement"} if seed == 42 else set())
                repeat = study(seed, 2, {"live-placement", "live-cluster"}) if seed == 42 else None
                total["timing"][str(seed)] = {
                    "initial": initial,
                    "repeat": repeat,
                    "persistent": ["live-placement"] if repeat else [],
                }
            result = timing(raw, total, proof)
            self.assertEqual(result["performance_disposition"], "review-required")
            self.assertEqual(result["timing_risks"]["42"]["repeat_only"], ["live-cluster"])
            files = {p.name: digest(p.read_bytes()) for p in raw.iterdir()}
            raw_manifest(raw, files)
            f = raw / "timed-42-2-0-A.json"
            original = f.read_bytes()
            f.unlink()
            with self.assertRaisesRegex(ValueError, "missing SLOTS-ID receipt"):
                timing(raw, total, proof)
            f.write_bytes(original)
            bad = json.loads(original)
            bad["value"]["seed"] = 143
            f.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "wrong SLOTS-ID seed"):
                timing(raw, total, proof)
            with self.assertRaisesRegex(ValueError, "stale SLOTS-ID raw"):
                raw_manifest(raw, files)
            bad = json.loads(original)
            bad["value"]["profiles"]["live-placement"]["rpc_per_get"] = 5
            f.write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "equal-work SLOTS-ID"):
                timing(raw, total, proof)
            f.write_bytes(original)
            wrong = copy.deepcopy(total)
            wrong["timing"]["42"]["repeat"] = None
            with self.assertRaisesRegex(ValueError, "unauthorized SLOTS-ID repeat"):
                timing(raw, wrong, proof)
            order_path = raw / "order-42-1.json"
            good_order = order_path.read_bytes()
            broken = json.loads(good_order)
            broken["dispatch"][1]["start_monotonic_ns"] = broken["dispatch"][0][
                "start_monotonic_ns"
            ]
            order_path.write_text(json.dumps(broken))
            with self.assertRaisesRegex(ValueError, "overlapping"):
                timing(raw, total, proof)
            broken = json.loads(good_order)
            broken["dispatch"][0]["sha256"] = "0" * 64
            order_path.write_text(json.dumps(broken))
            with self.assertRaisesRegex(ValueError, "dispatch/order/raw"):
                timing(raw, total, proof)
            order_path.write_bytes(good_order)
            (raw / "timed-143-2-0-A.json").write_bytes(original)
            with self.assertRaisesRegex(ValueError, "extra SLOTS-ID timed"):
                timing(raw, total, proof)

    def test_frontier_exact_packet_and_dedicated_runner(self):
        from types import SimpleNamespace

        from ci import lane_scope, run_adapters
        from recipes import (
            ADAPTERS,
            DEDICATED,
            FRONTIER_HARNESS,
            FRONTIER_PRODUCT,
            H_FILES,
            extras,
            route,
            select,
        )

        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-frontier"
        self.assertEqual(self.go()["packets"], ["FRONTIER"])
        self.e["pull_request"]["head"]["ref"] += "-unreviewed"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        self.assertEqual(ADAPTERS["FRONTIER"]["packet"], "FRONTIER")
        self.assertIn("not A0279", ADAPTERS["FRONTIER"]["scope"])
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            before = H_FILES | set().union(
                *(
                    spec["required"] | spec["files"]
                    for name, spec in ADAPTERS.items()
                    if name
                    not in {
                        "FRONTIER",
                        "S3-ADVISORY",
                        "LIFE-SRC.elasticsearch-source",
                        "SORT-POLICY",
                        "PARQUET-PART-ADVISORY",
                        "WS-CLEAN-EOF",
                        "INFLUX-PRECISION",
                        "INFLUX-SOURCE-NATIVE-TIME",
                        "LOCAL-EMPTY-STABILITY",
                        "PROTOBUF-LOCAL-IDENTITY",
                    }
                )
            )
            child = FRONTIER_PRODUCT | FRONTIER_HARNESS | H_FILES
            combined = before | child
            for path in combined:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            old = select("parent", (), (), before, root)
            self.assertEqual(old, ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID"])
            self.assertEqual(select("child", ("FRONTIER",), child, combined, root), ["FRONTIER"])
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, old + ["FRONTIER"])
            self.assertEqual(
                route(active, "standard"), ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID"]
            )
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(route(active, "frontier-linux"), ["FRONTIER"])
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras(["FRONTIER"]), "msgpack_ser")
            self.assertEqual(extras(active, "auth-postgres"), "dev,manager")
            self.assertEqual(extras(active, "frontier-linux"), "dev,manager,kafka,metrics")
            self.assertEqual(
                {lane: route(active, lane) for lane in DEDICATED},
                {"auth-postgres": ["AUTH"], "frontier-linux": ["FRONTIER"]},
            )
            for path in FRONTIER_PRODUCT:
                with self.assertRaisesRegex(ValueError, "partial parent recipe"):
                    select("parent", (), (), before | {path}, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", ("FRONTIER",), FRONTIER_HARNESS, combined, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select(
                    "child",
                    ("FRONTIER",),
                    child | {"tram/connectors/kafka/sink.py"},
                    combined,
                    root,
                )
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/connectors/kafka/sink.py"}, root)
            with self.assertRaisesRegex(ValueError, "not applicable"):
                lane_scope({"active_adapters": old}, "frontier-linux")
            with self.assertRaisesRegex(ValueError, "not applicable"):
                lane_scope({"active_adapters": ["FRONTIER"]}, "auth-postgres")
            d = {"active_adapters": ["FRONTIER"]}
            ev = root / "evidence"
            ev.mkdir()
            receipt = ev / "frontier-complete.json"
            with (
                patch("ci.verify_frontier", return_value={"status": "review-required"}) as proof,
                patch("ci.verify_auth") as auth_proof,
                patch("ci.importlib.import_module") as load,
            ):
                load.return_value = SimpleNamespace(run=lambda *a: receipt.touch())
                self.assertEqual(
                    run_adapters(d, "standard", root, root, root, ev, root), ([], None)
                )
                load.assert_not_called()
                proof.assert_not_called()
                self.assertEqual(
                    run_adapters(d, "frontier-linux", root, root, root, ev, root),
                    (["FRONTIER"], {"status": "review-required"}),
                )
                load.assert_called_once_with("case_frontier")
                proof.assert_called_once_with(ev, d, root)
                auth_proof.assert_not_called()
                # A gate failure is not caught and converted into a positive receipt.
                proof.side_effect = ValueError("FRONTIER timed/raw identity failed")
                with self.assertRaisesRegex(ValueError, "timed/raw identity"):
                    run_adapters(d, "frontier-linux", root, root, root, ev, root)
                receipt.unlink()
                load.return_value = SimpleNamespace(run=lambda *a: None)
                with self.assertRaisesRegex(ValueError, "required completion receipt"):
                    run_adapters(d, "frontier-linux", root, root, root, ev, root)
            (root / "scripts/perf/v143/frontier_probe.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("FRONTIER",), child, combined, root)

    def test_frontier_workflow_admission_and_artifact_isolation(self):
        import yaml

        root = Path(__file__).resolve().parents[3]
        workflow = yaml.load(
            (root / ".github/workflows/perf-v143.yml").read_text(), Loader=yaml.BaseLoader
        )
        self.assertEqual(set(workflow["on"]), {"pull_request"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        jobs = workflow["jobs"]
        self.assertEqual(set(jobs), {"run", "auth-postgres", "frontier-linux"})
        front = jobs["frontier-linux"]
        self.assertEqual(front["runs-on"], "ubuntu-24.04")
        self.assertEqual(front["timeout-minutes"], "35")
        self.assertEqual(front["needs"], "run")
        self.assertNotIn("services", front)
        # Status-check function avoids silently skipping the dedicated evidence
        # on a failed standard job; cancellation remains explicitly incomplete.
        self.assertIn("!cancelled()", front["if"])
        for s in (
            "github.event.pull_request.base.repo.full_name == github.repository",
            "github.event.pull_request.head.repo.full_name == github.repository",
            "github.base_ref == 'main' && github.head_ref == 'perf/v1.14.3-integration'",
            "github.base_ref == 'perf/v1.14.3-integration' && github.head_ref == 'perf/v1.14.3-frontier'",
        ):
            self.assertIn(s, front["if"])
        self.assertEqual(front["steps"][0]["with"]["persist-credentials"], "false")
        self.assertEqual(front["steps"][0]["with"]["ref"], "${{ github.sha }}")
        self.assertEqual(front["steps"][0]["with"]["fetch-depth"], "0")
        self.assertTrue(
            any(
                x.get("run") == "python scripts/perf/v143/ci.py prepare-frontier"
                for x in front["steps"]
            )
        )
        self.assertTrue(
            any(x.get("run") == "python scripts/perf/v143/ci.py frontier" for x in front["steps"])
        )
        self.assertEqual(front["steps"][-1]["if"], "always()")
        self.assertTrue(front["steps"][-1]["with"]["name"].startswith("perf-v143-frontier-"))
        self.assertEqual(front["steps"][-1]["with"]["retention-days"], "14")
        # Neither previous job imports/runs FRONTIER or gets its deps.
        for prior in ("run", "auth-postgres"):
            self.assertNotIn("frontier", str(jobs[prior]).lower())

    def test_s3_advisory_partial_packet_and_scoped_standard_environment(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ci import lane_scope, run_adapters
        from recipes import (
            ADAPTERS,
            DEDICATED,
            H_FILES,
            S3_ADVISORY,
            S3_ADVISORY_HARNESS,
            S3_ADVISORY_PRODUCT,
            extras,
            route,
            s3_advisory_extras,
            select,
        )

        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-s3-advisory"
        self.assertEqual(self.go()["packets"], ["N-CLOUD.s3-sink"])
        self.e["pull_request"]["head"]["ref"] += "-unreviewed"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        self.assertEqual(ADAPTERS[S3_ADVISORY]["packet"], "N-CLOUD.s3-sink")
        self.assertIn("partial", ADAPTERS[S3_ADVISORY]["scope"])
        self.assertIn("advisory", ADAPTERS[S3_ADVISORY]["scope"])
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            prior = H_FILES | set().union(
                *(
                    spec["required"] | spec["files"]
                    for name, spec in ADAPTERS.items()
                    if name
                    not in {
                        S3_ADVISORY,
                        "LIFE-SRC.elasticsearch-source",
                        "SORT-POLICY",
                        "PARQUET-PART-ADVISORY",
                        "WS-CLEAN-EOF",
                        "INFLUX-PRECISION",
                        "INFLUX-SOURCE-NATIVE-TIME",
                        "LOCAL-EMPTY-STABILITY",
                        "PROTOBUF-LOCAL-IDENTITY",
                    }
                )
            )
            child = S3_ADVISORY_PRODUCT | S3_ADVISORY_HARNESS | H_FILES
            combined = prior | child
            for path in combined:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            old = select("parent", (), (), prior, root)
            self.assertEqual(
                old, ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID", "FRONTIER"]
            )
            self.assertNotIn(S3_ADVISORY, old)
            self.assertIsNone(s3_advisory_extras(old))
            self.assertEqual(
                select("child", ("N-CLOUD.s3-sink",), child, combined, root), [S3_ADVISORY]
            )
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", (S3_ADVISORY,), child, combined, root)
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, old + [S3_ADVISORY])
            self.assertEqual(
                route(active, "standard"),
                ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID", S3_ADVISORY],
            )
            self.assertEqual(
                {lane: route(active, lane) for lane in DEDICATED},
                {"auth-postgres": ["AUTH"], "frontier-linux": ["FRONTIER"]},
            )
            self.assertEqual(extras(active), extras(old))
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras([S3_ADVISORY]), "msgpack_ser")
            self.assertEqual(extras(active, "auth-postgres"), "dev,manager")
            self.assertEqual(extras(active, "frontier-linux"), "dev,manager,kafka,metrics")
            self.assertEqual(s3_advisory_extras(active), "dev,manager,s3")
            self.assertEqual(
                lane_scope({"active_adapters": [S3_ADVISORY]}, "standard"),
                {
                    "lane": "standard",
                    "adapters": [S3_ADVISORY],
                    "extras": "msgpack_ser",
                    "s3_advisory_extras": "dev,manager,s3",
                },
            )
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select(
                    "child", ("N-CLOUD.s3-sink",), child - {"docs/connectors.md"}, combined, root
                )
            with self.assertRaisesRegex(ValueError, "unowned"):
                select(
                    "child",
                    ("N-CLOUD.s3-sink",),
                    child | {"tram/connectors/s3/sink.py"},
                    combined,
                    root,
                )
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/connectors/s3/sink.py"}, root)
            d = {"active_adapters": [S3_ADVISORY]}
            ev = root / "evidence"
            ev.mkdir()
            receipt = ev / "s3-advisory-complete.json"
            proof = Mock(
                return_value={"ordinary_consumer_cases": {"real-sdk": 16, "recorded-client": 16}}
            )
            module = SimpleNamespace(run=lambda *a: receipt.touch(), verify_s3_advisory=proof)
            with patch("ci.importlib.import_module", return_value=module) as load:
                self.assertEqual(
                    run_adapters(d, "standard", root, root, root, ev, root), ([], None)
                )
                load.assert_not_called()
                proof.assert_not_called()
                self.assertEqual(
                    run_adapters(d, "standard", root, root, root, ev, root, advisory=True),
                    ([S3_ADVISORY], {"s3_advisory_receipt_gate": proof.return_value}),
                )
                load.assert_called_once_with("case_s3_advisory")
                proof.assert_called_once_with(ev, d, root, root, root)
                receipt.unlink()
                module.run = lambda *a: None
                with self.assertRaisesRegex(ValueError, "required completion receipt"):
                    run_adapters(d, "standard", root, root, root, ev, root, advisory=True)
            with self.assertRaisesRegex(ValueError, "not selected"):
                run_adapters(
                    {"active_adapters": old}, "standard", root, root, root, ev, root, advisory=True
                )
            (root / "scripts/perf/v143/test_s3_advisory_adapter.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", ("N-CLOUD.s3-sink",), child, combined, root)

    def test_s3_standard_completion_is_mandatory_and_prior_evidence_immutable(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ci import (
            COMPLETE,
            CORE,
            complete_s3,
            put,
            report_hashes,
            standard_contract,
            standard_core,
            verify_standard_completion,
        )
        from recipes import S3_ADVISORY

        d = {
            "active_adapters": ["N-LOCAL", "AUTH", S3_ADVISORY],
            "standard_adapters": ["N-LOCAL", S3_ADVISORY],
            "delegated_adapters": ["AUTH"],
            "delegated_jobs": {"auth-postgres": ["AUTH"]},
        }
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            ev = root / "evidence"
            ev.mkdir()
            prior = ev / "prior"
            prior.mkdir()
            original = prior / "raw.json"
            original.write_text("prior measured raw")
            put(
                ev / CORE,
                {
                    **standard_contract(d, ["N-LOCAL"], pending=True),
                    "reports": report_hashes(ev, core=True),
                },
            )
            self.assertEqual(standard_core(d, ev)["pending_adapters"], [S3_ADVISORY])
            with self.assertRaisesRegex(ValueError, "missing complete"):
                verify_standard_completion(d, root, root, root, ev)
            with self.assertRaisesRegex(ValueError, "missing S3 advisory controls"):
                complete_s3(d, root, root, root, ev, root)
            (ev / "s3-controls.log").write_text("Ran 5 tests\n\nOK\n")
            receipt = ev / "s3-advisory-complete.json"
            proof = Mock(
                return_value={"ordinary_consumer_cases": {"real-sdk": 16, "recorded-client": 16}}
            )
            module = SimpleNamespace(run=lambda *a: None, verify_s3_advisory=proof)
            with patch("ci.still_bound"), patch("ci.importlib.import_module", return_value=module):
                with self.assertRaisesRegex(ValueError, "required completion receipt"):
                    complete_s3(d, root, root, root, ev, root)
                self.assertFalse((ev / COMPLETE).exists())

                def record(*args):
                    receipt.write_text("actual receipt fixture")
                    raw = ev / "s3-advisory"
                    raw.mkdir(exist_ok=True)
                    (raw / "ordinary.json").write_text("actual ordinary mock raw")

                module.run = record
                proof.side_effect = ValueError("raw key/body gate failed")
                with self.assertRaisesRegex(ValueError, "key/body gate"):
                    complete_s3(d, root, root, root, ev, root)
                self.assertFalse((ev / COMPLETE).exists())
                receipt.unlink()
                proof.side_effect = None
                complete_s3(d, root, root, root, ev, root)
                verify_standard_completion(d, root, root, root, ev)
                result = json.loads((ev / COMPLETE).read_text())
                self.assertEqual(result["active_adapters"], ["N-LOCAL", S3_ADVISORY])
                self.assertEqual(result["required_delegated_jobs"], {"auth-postgres": ["AUTH"]})
                self.assertNotIn("pending_adapters", result)
                original.write_text("changed nested prior raw")
                with self.assertRaisesRegex(ValueError, "core evidence drift"):
                    verify_standard_completion(d, root, root, root, ev)
                original.write_text("prior measured raw")
                proof.return_value = {"wrong": "gate"}
                with self.assertRaisesRegex(ValueError, "missing or stale actual S3"):
                    verify_standard_completion(d, root, root, root, ev)
                with self.assertRaisesRegex(ValueError, "premature standard completion"):
                    complete_s3(d, root, root, root, ev, root)
            # No advisory scope means normal complete, and no fake S3-only receipt.
            inactive = {
                "active_adapters": [],
                "standard_adapters": [],
                "delegated_adapters": [],
                "delegated_jobs": {},
            }
            clean = root / "inactive"
            clean.mkdir()
            put(clean / COMPLETE, {**standard_contract(inactive, []), "reports": {}})
            verify_standard_completion(inactive, root, root, root, clean)

    def test_s3_workflow_keeps_ordinary_venv_and_no_new_job(self):
        import yaml

        root = Path(__file__).resolve().parents[3]
        workflow = yaml.load(
            (root / ".github/workflows/perf-v143.yml").read_text(), Loader=yaml.BaseLoader
        )
        self.assertEqual(set(workflow["on"]), {"pull_request"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"run", "auth-postgres", "frontier-linux"})
        job = workflow["jobs"]["run"]
        self.assertNotIn("services", job)
        steps = job["steps"]
        core = next(
            i for i, x in enumerate(steps) if x.get("run") == "python scripts/perf/v143/ci.py run"
        )
        scoped = next(i for i, x in enumerate(steps) if "ci.py s3-profile" in x.get("run", ""))
        self.assertEqual(scoped, core + 1)
        before = steps[core - 2]["run"]
        self.assertIn("msgpack_ser,dev,manager,parquet", before)
        self.assertNotIn("s3", before)
        new = steps[scoped]["run"]
        for token in (
            "set -euo pipefail",
            "none) ;;",
            "dev,manager,s3)",
            '"$root/s3-venv"',
            '"$root/s3-pkg"',
            "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2",
            "scripts/perf/v143/test_s3_advisory_adapter.py -v",
            "scripts/perf/v143/ci.py s3-advisory",
        ):
            self.assertIn(token, new)
        self.assertNotIn("GITHUB_PATH", new)
        es = steps[scoped + 1]["run"]
        self.assertIn("scripts/perf/v143/ci.py es-profile", es)
        self.assertNotIn("scripts/perf/v143/ci.py verify-standard", es)
        self.assertNotIn("ci.py verify-standard", new)
        ws = steps[scoped + 2]["run"]
        self.assertIn("ci.py ws-profile", ws)
        self.assertNotIn("ci.py verify-standard", ws)
        influx = steps[scoped + 3]["run"]
        self.assertIn("ci.py influx-profile", influx)
        self.assertNotIn("ci.py verify-standard", influx)
        native = steps[scoped + 4]["run"]
        self.assertIn("ci.py influx-source-native-time-profile", native)
        self.assertNotIn("ci.py verify-standard", native)
        local = steps[scoped + 5]["run"]
        self.assertIn("ci.py local-empty-stability-profile", local)
        self.assertNotIn("ci.py verify-standard", local)
        protobuf = steps[scoped + 6]["run"]
        self.assertIn("ci.py protobuf-local-identity-profile", protobuf)
        self.assertTrue(protobuf.rstrip().endswith("ci.py verify-standard"))
        self.assertEqual(steps[scoped + 7]["if"], "always()")
        for lane in ("auth-postgres", "frontier-linux"):
            self.assertNotIn("s3-advisory", str(workflow["jobs"][lane]))

    def test_es_lifecycle_exact_packet_and_scoped_standard_environment(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ci import lane_scope, run_adapters
        from recipes import (
            ADAPTERS,
            DEDICATED,
            ES_LIFECYCLE,
            ES_LIFECYCLE_HARNESS,
            ES_LIFECYCLE_PRODUCT,
            H_FILES,
            S3_ADVISORY,
            es_lifecycle_extras,
            extras,
            route,
            select,
        )

        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-es-lifecycle"
        self.assertEqual(self.go()["packets"], ["LIFE-SRC.elasticsearch-source"])
        self.e["pull_request"]["head"]["ref"] += "-unreviewed"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        self.assertEqual(ADAPTERS[ES_LIFECYCLE]["packet"], ES_LIFECYCLE)
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            prior = H_FILES | set().union(
                *(
                    spec["required"] | spec["files"]
                    for name, spec in ADAPTERS.items()
                    if name
                    not in {
                        ES_LIFECYCLE,
                        "SORT-POLICY",
                        "PARQUET-PART-ADVISORY",
                        "WS-CLEAN-EOF",
                        "INFLUX-PRECISION",
                        "INFLUX-SOURCE-NATIVE-TIME",
                        "LOCAL-EMPTY-STABILITY",
                        "PROTOBUF-LOCAL-IDENTITY",
                    }
                )
            )
            child = ES_LIFECYCLE_PRODUCT | ES_LIFECYCLE_HARNESS | H_FILES
            combined = prior | child
            for path in combined:
                p = root / path
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            old = select("parent", (), (), prior, root)
            self.assertEqual(
                old, ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID", "FRONTIER", S3_ADVISORY]
            )
            self.assertEqual(
                select("child", (ES_LIFECYCLE,), child, combined, root), [ES_LIFECYCLE]
            )
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", ("LIFE-SRC",), child, combined, root)
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, old + [ES_LIFECYCLE])
            self.assertEqual(
                route(active, "standard"),
                ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID", S3_ADVISORY, ES_LIFECYCLE],
            )
            self.assertEqual(
                {lane: route(active, lane) for lane in DEDICATED},
                {
                    "auth-postgres": ["AUTH"],
                    "frontier-linux": ["FRONTIER"],
                },
            )
            self.assertEqual(extras(active), extras(old))
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras([ES_LIFECYCLE]), "msgpack_ser")
            self.assertEqual(es_lifecycle_extras(active), "dev,elasticsearch")
            self.assertIsNone(es_lifecycle_extras(old))
            self.assertEqual(
                lane_scope({"active_adapters": [ES_LIFECYCLE]}, "standard"),
                {
                    "lane": "standard",
                    "adapters": [ES_LIFECYCLE],
                    "extras": "msgpack_ser",
                    "es_lifecycle_extras": "dev,elasticsearch",
                },
            )
            for path in ES_LIFECYCLE_PRODUCT:
                with self.assertRaisesRegex(ValueError, "partial"):
                    select("parent", (), (), prior | {path}, root)
            with self.assertRaisesRegex(ValueError, "incomplete"):
                select("child", (ES_LIFECYCLE,), ES_LIFECYCLE_HARNESS, combined, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select(
                    "child",
                    (ES_LIFECYCLE,),
                    child | {"tram/connectors/elasticsearch/sink.py"},
                    combined,
                    root,
                )
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/connectors/elasticsearch/sink.py"}, root)
            d = {"active_adapters": [ES_LIFECYCLE]}
            ev = root / "evidence"
            ev.mkdir()
            receipt = ev / "es-lifecycle-complete.json"
            proof = Mock(return_value={"tests": {"unique": 48}, "ordinary_cases": 9})
            module = SimpleNamespace(run=lambda *a: receipt.touch(), verify_es_lifecycle=proof)
            with patch("ci.importlib.import_module", return_value=module) as load:
                self.assertEqual(
                    run_adapters(d, "standard", root, root, root, ev, root), ([], None)
                )
                load.assert_not_called()
                proof.assert_not_called()
                self.assertEqual(
                    run_adapters(
                        d, "standard", root, root, root, ev, root, qualification=ES_LIFECYCLE
                    ),
                    ([ES_LIFECYCLE], {"es_lifecycle_receipt_gate": proof.return_value}),
                )
                load.assert_called_once_with("case_es_lifecycle")
                proof.assert_called_once_with(ev, d, root)
                receipt.unlink()
                module.run = lambda *a: None
                with self.assertRaisesRegex(ValueError, "required completion receipt"):
                    run_adapters(
                        d, "standard", root, root, root, ev, root, qualification=ES_LIFECYCLE
                    )
            with self.assertRaisesRegex(ValueError, "not selected"):
                run_adapters(
                    {"active_adapters": old},
                    "standard",
                    root,
                    root,
                    root,
                    ev,
                    root,
                    qualification=ES_LIFECYCLE,
                )
            (root / "scripts/perf/v143/es_lifecycle_gate.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing mandatory"):
                select("child", (ES_LIFECYCLE,), child, combined, root)

    def test_ordered_ordinary_qualifications_require_both_and_seal_prior_raw(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from ci import (
            COMPLETE,
            CORE,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import ES_LIFECYCLE, S3_ADVISORY

        def synthetic_record(ev, raw, receipt):
            folder = ev / raw
            folder.mkdir(exist_ok=True)
            (folder / "ordinary.json").write_text("observed ordinary test fixture")
            (ev / receipt).write_text("verified receipt fixture")

        s3 = SimpleNamespace(
            run=lambda *a: synthetic_record(a[3], "s3-advisory", "s3-advisory-complete.json"),
            verify_s3_advisory=Mock(
                return_value={"ordinary_consumer_cases": {"real-sdk": 16, "recorded-client": 16}}
            ),
        )
        es = SimpleNamespace(
            run=lambda *a: synthetic_record(a[3], "es-lifecycle", "es-lifecycle-complete.json"),
            verify_es_lifecycle=Mock(return_value={"tests": {"unique": 48}, "ordinary_cases": 9}),
        )
        d = {
            "active_adapters": ["N-LOCAL", "AUTH", S3_ADVISORY, ES_LIFECYCLE],
            "standard_adapters": ["N-LOCAL", S3_ADVISORY, ES_LIFECYCLE],
            "delegated_adapters": ["AUTH"],
            "delegated_jobs": {"auth-postgres": ["AUTH"]},
        }
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            ev = root / "evidence"
            ev.mkdir()
            prior = ev / "prior"
            prior.mkdir()
            (prior / "raw.json").write_text("prior measured raw")
            put(
                ev / CORE,
                {
                    **standard_contract(d, ["N-LOCAL"], pending=True),
                    "reports": report_hashes(ev, core=True),
                },
            )
            (ev / "s3-controls.log").write_text("Ran 5 tests\n\nOK\n")
            (ev / "es-controls.log").write_text("Ran 10 tests\n\nOK\n")
            modules = {"case_s3_advisory": s3, "case_es_lifecycle": es}
            with (
                patch("ci.still_bound"),
                patch("ci.importlib.import_module", side_effect=modules.__getitem__),
            ):
                # ES may not run first; core alone does not make either pass.
                with self.assertRaisesRegex(ValueError, "missing completed qualification marker"):
                    qualification_profile(ES_LIFECYCLE, d, root, root, root, ev)
                self.assertEqual(
                    qualification_profile(S3_ADVISORY, d, root, root, root, ev), "dev,manager,s3"
                )
                complete_qualification(S3_ADVISORY, d, root, root, root, ev, root)
                self.assertTrue((ev / "standard-s3-qualification.json").is_file())
                self.assertFalse((ev / COMPLETE).exists())
                with self.assertRaisesRegex(ValueError, "missing complete"):
                    verify_standard_completion(d, root, root, root, ev)
                # A same-summary mutation of prior S3 raw cannot be hidden by ES.
                original = ev / "s3-advisory/ordinary.json"
                saved = original.read_bytes()
                original.write_text("changed but same fake summary")
                with self.assertRaisesRegex(ValueError, "stale actual S3"):
                    qualification_profile(ES_LIFECYCLE, d, root, root, root, ev)
                original.write_bytes(saved)
                self.assertEqual(
                    qualification_profile(ES_LIFECYCLE, d, root, root, root, ev),
                    "dev,elasticsearch",
                )
                complete_qualification(ES_LIFECYCLE, d, root, root, root, ev, root)
                self.assertTrue((ev / "standard-es-qualification.json").is_file())
                verify_standard_completion(d, root, root, root, ev)
                complete = json.loads((ev / COMPLETE).read_text())
                self.assertEqual(complete["active_adapters"], d["standard_adapters"])
                self.assertEqual(complete["required_delegated_jobs"], d["delegated_jobs"])
                self.assertEqual(
                    complete["s3_advisory_receipt_gate"], s3.verify_s3_advisory.return_value
                )
                self.assertEqual(
                    complete["es_lifecycle_receipt_gate"], es.verify_es_lifecycle.return_value
                )
                self.assertNotIn("pending_adapters", complete)
                (ev / "es-lifecycle/ordinary.json").write_text("stale ES raw")
                with self.assertRaisesRegex(ValueError, "stale actual ES"):
                    verify_standard_completion(d, root, root, root, ev)

                # ES-only child: explicitly skip S3, keep standard pending,
                # independently attest ES; never synthesize another receipt.
                clean = root / "es-only"
                clean.mkdir()
                solo = {
                    "active_adapters": [ES_LIFECYCLE],
                    "standard_adapters": [ES_LIFECYCLE],
                    "delegated_adapters": [],
                    "delegated_jobs": {},
                }
                put(
                    clean / CORE,
                    {
                        **standard_contract(solo, [], pending=True),
                        "reports": report_hashes(clean, core=True),
                    },
                )
                self.assertIsNone(qualification_profile(S3_ADVISORY, solo, root, root, root, clean))
                self.assertFalse((clean / COMPLETE).exists())
                (clean / "es-controls.log").write_text("Ran 10 tests\n\nOK\n")
                complete_qualification(ES_LIFECYCLE, solo, root, root, root, clean, root)
                verify_standard_completion(solo, root, root, root, clean)
                self.assertFalse((clean / "s3-advisory-complete.json").exists())

    def test_es_workflow_follows_s3_in_separate_unmeasured_environment(self):
        import yaml

        root = Path(__file__).resolve().parents[3]
        workflow = yaml.load(
            (root / ".github/workflows/perf-v143.yml").read_text(), Loader=yaml.BaseLoader
        )
        self.assertEqual(set(workflow["on"]), {"pull_request"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"run", "auth-postgres", "frontier-linux"})
        job = workflow["jobs"]["run"]
        self.assertNotIn("services", job)
        steps = job["steps"]
        normal = next(
            i for i, x in enumerate(steps) if x.get("run") == "python scripts/perf/v143/ci.py run"
        )
        s3 = next(i for i, x in enumerate(steps) if "ci.py s3-profile" in x.get("run", ""))
        es = next(i for i, x in enumerate(steps) if "ci.py es-profile" in x.get("run", ""))
        self.assertEqual((normal + 1, s3 + 1), (s3, es))
        before = steps[normal - 2]["run"]
        self.assertNotIn("elasticsearch", before)
        self.assertNotIn("s3", before)
        self.assertNotIn("es-venv", steps[s3]["run"])
        self.assertNotIn("s3-venv", steps[es]["run"])
        for token in (
            "set -euo pipefail",
            "none) ;;",
            "dev,elasticsearch)",
            '"$root/es-venv"',
            '"$root/es-pkg"',
            "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2",
            "scripts/perf/v143/test_es_lifecycle_adapter.py -v",
            "scripts/perf/v143/ci.py es-lifecycle",
        ):
            self.assertIn(token, steps[es]["run"])
        self.assertNotIn("GITHUB_PATH", steps[es]["run"])
        self.assertNotIn("ci.py verify-standard", steps[es]["run"])
        ws = steps[es + 1]["run"]
        self.assertIn("ci.py ws-profile", ws)
        self.assertNotIn("ci.py verify-standard", ws)
        influx = steps[es + 2]["run"]
        self.assertIn("ci.py influx-profile", influx)
        self.assertNotIn("ci.py verify-standard", influx)
        native = steps[es + 3]["run"]
        self.assertIn("ci.py influx-source-native-time-profile", native)
        self.assertNotIn("ci.py verify-standard", native)
        local = steps[es + 4]["run"]
        self.assertIn("ci.py local-empty-stability-profile", local)
        self.assertNotIn("ci.py verify-standard", local)
        protobuf = steps[es + 5]["run"]
        self.assertIn("ci.py protobuf-local-identity-profile", protobuf)
        self.assertTrue(protobuf.rstrip().endswith("ci.py verify-standard"))
        self.assertEqual(steps[es + 6]["if"], "always()")
        for lane in ("auth-postgres", "frontier-linux"):
            self.assertNotIn("es-lifecycle", str(workflow["jobs"][lane]))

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

    def test_sort_policy_exact_admission_and_full_census(self):
        from types import SimpleNamespace

        from ci import run_adapters
        from recipes import (
            ADAPTERS,
            H_FILES,
            SORT_POLICY,
            SORT_POLICY_HARNESS,
            SORT_POLICY_PRODUCT,
            extras,
            route,
            select,
        )

        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-sort-policy"
        self.assertEqual(self.go()["packets"], ["SORT-POLICY"])
        for wrong in ("perf/v1.14.3-sort-policy-extra", "perf/v1.14.3-sort"):
            self.e["pull_request"]["head"]["ref"] = wrong
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        self.e["pull_request"]["head"]["ref"] = "perf/v1.14.3-sort-policy"
        self.e["pull_request"]["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()

        old = [
            "N-LOCAL",
            "SHARD-ACK",
            "AUTH",
            "WINDOW",
            "SLOTS-ID",
            "FRONTIER",
            "S3-ADVISORY",
            "LIFE-SRC.elasticsearch-source",
        ]
        child = SORT_POLICY_PRODUCT | SORT_POLICY_HARNESS
        prior = H_FILES | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old)
        )
        combined = prior | child
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            for path in combined:
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", (SORT_POLICY,), child, combined, root), [SORT_POLICY])
            active = select("parent", (), child, combined, root)
            self.assertEqual(active, old + [SORT_POLICY])
            self.assertEqual(
                route(active, "standard"),
                [
                    "N-LOCAL",
                    "SHARD-ACK",
                    "WINDOW",
                    "SLOTS-ID",
                    "S3-ADVISORY",
                    "LIFE-SRC.elasticsearch-source",
                    SORT_POLICY,
                ],
            )
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(route(active, "frontier-linux"), ["FRONTIER"])
            self.assertEqual(extras(active), extras(old))
            self.assertEqual(extras([SORT_POLICY]), "msgpack_ser,dev,manager")
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            for path in sorted(child):
                with (
                    self.subTest(missing=path),
                    self.assertRaisesRegex(ValueError, "incomplete|exact"),
                ):
                    select("child", (SORT_POLICY,), child - {path}, combined, root)
                with (
                    self.subTest(parent_missing=path),
                    self.assertRaisesRegex(ValueError, "partial|explicit reviewed"),
                ):
                    select("parent", (), (), combined - {path}, root)
                f = root / path
                f.unlink()
                with self.subTest(file_missing=path), self.assertRaisesRegex(ValueError, "missing"):
                    select("child", (SORT_POLICY,), child, combined, root)
                f.touch()
            for extra in ("tram/transforms/limit.py", ".github/workflows/perf-v143.yml"):
                with self.assertRaisesRegex(ValueError, "unowned|exact"):
                    select("child", (SORT_POLICY,), child | {extra}, combined, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select("parent", (), (), combined | {"tram/transforms/limit.py"}, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {"tram/transforms/sort.py"}, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {"tests/unit/test_sort_policy_contract.py"}, root)
            f = root / "tests/unit/test_sort_policy_contract.py"
            f.unlink()
            f.symlink_to(root / "tram/transforms/sort.py")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select("child", (SORT_POLICY,), child, combined, root)

            # Standard lane must execute the newly admitted module and receive its
            # mandatory receipt. It must not be diverted into a provider qualifier.
            ev = root / "evidence"
            ev.mkdir()
            with patch(
                "ci.importlib.import_module", return_value=SimpleNamespace(run=lambda *a: None)
            ) as load:
                with self.assertRaisesRegex(ValueError, "completion receipt"):
                    run_adapters(
                        {"active_adapters": [SORT_POLICY]}, "standard", root, root, root, ev, root
                    )
                load.assert_called_once_with("case_sort_policy")
            with patch(
                "ci.importlib.import_module",
                return_value=SimpleNamespace(
                    run=lambda *a: (ev / ADAPTERS[SORT_POLICY]["receipt"]).touch()
                ),
            ):
                self.assertEqual(
                    run_adapters(
                        {"active_adapters": [SORT_POLICY]}, "standard", root, root, root, ev, root
                    ),
                    ([SORT_POLICY], None),
                )

    def test_sort_policy_consumer_negative_controls(self):
        from case_sort_policy import encode, expect_rows, matrix, raw_names, verify_raw

        rows, _, _, ids = matrix()["numeric-desc"]
        expected = [next(r for r in rows if r["id"] == i) for i in ids]
        self.assertEqual(expect_rows(encode(expected), rows, ids), len(rows))
        wrong_type = [dict(r) for r in expected]
        wrong_type[0]["key"] = True
        lost_missing = [dict(r) for r in expected]
        lost_missing[-1]["key"] = None
        for data in (expected[::-1], expected[:-1], wrong_type, lost_missing):
            with self.assertRaisesRegex(ValueError, "typed physical"):
                expect_rows(encode(data), rows, ids)
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            with self.assertRaisesRegex(ValueError, "missing or extra"):
                verify_raw(root, {})
            self.assertEqual(len(raw_names()), 210)
            for name in raw_names():
                (root / name).touch()
            (root / "sort-policy-unexpected").touch()
            with self.assertRaisesRegex(ValueError, "missing or extra"):
                verify_raw(root, {})

    def test_census_order_exact_h_branch(self):
        from recipes import H_FILES, select

        branch = "perf/v1.14.3-harness-census-order"
        self.assertEqual(REG[branch], ("H",))
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], ["H"])
        for wrong in (branch + "-unreviewed", "perf/v1.14.3-census-order"):
            self.e["pull_request"]["head"]["ref"] = wrong
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        self.e["pull_request"]["head"]["ref"] = branch
        self.e["pull_request"]["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        paths = {
            "scripts/perf/v143/" + p for p in ("ci.py", "guard.py", "test_guard.py", "README.md")
        }
        self.assertTrue(paths <= H_FILES)
        self.assertEqual(select("child", ("H",), paths, paths, self.repo), [])
        with self.assertRaisesRegex(ValueError, "unowned paths"):
            select("child", ("H",), paths | {"tram/transforms/sort.py"}, paths, self.repo)

    def test_qualified_census_and_actual_execution_order_are_distinct(self):
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            qualified_execution_order,
            qualified_scope,
            report_hashes,
            standard_contract,
            standard_core,
            verify_standard_completion,
        )
        from recipes import ADAPTERS, DEDICATED, route
        from recipes import ES_LIFECYCLE as ES
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT

        def context(active):
            standard = route(active, "standard")
            return {
                "active_adapters": active,
                "standard_adapters": standard,
                "delegated_adapters": [p for p in active if p not in standard],
                "delegated_jobs": {
                    lane: route(active, lane) for lane in DEDICATED if route(active, lane)
                },
            }

        def synthetic_record(ev, packet):
            name = QUALIFIER[packet]["raw"]
            folder = ev / name
            folder.mkdir()
            (folder / "ordinary.json").write_text("test-only ordinary mock receipt " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            "case_s3_advisory": SimpleNamespace(
                run=lambda *a: synthetic_record(a[3], S3),
                verify_s3_advisory=lambda *a: {"fixture": "S3"},
            ),
            "case_es_lifecycle": SimpleNamespace(
                run=lambda *a: synthetic_record(a[3], ES),
                verify_es_lifecycle=lambda *a: {"fixture": "ES"},
            ),
        }
        cases = [
            (["N-LOCAL", S3, ES], ["N-LOCAL"], [S3, ES]),
            (
                ["N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID", "FRONTIER", S3, ES, SORT],
                ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID", SORT],
                [S3, ES],
            ),
            (["N-LOCAL", S3, "WINDOW", "AUTH", ES, SORT], ["N-LOCAL", "WINDOW", SORT], [S3, ES]),
            ([S3, SORT], [SORT], [S3]),
            ([ES, SORT], [SORT], [ES]),
            ([S3, ES], [], [S3, ES]),
            ([ES], [], [ES]),
        ]
        with (
            tempfile.TemporaryDirectory(dir=HERE) as folder,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(folder)
            for i, (active, ordinary, selected) in enumerate(cases):
                with self.subTest(active=active):
                    d = context(active)
                    ev = root / str(i)
                    ev.mkdir()
                    prior = ev / "prior"
                    prior.mkdir()
                    ordinary_raw = prior / "ordinary.txt"
                    ordinary_raw.write_text("unchanged nested standard evidence")
                    core = {
                        **standard_contract(d, ordinary, pending=True),
                        "reports": report_hashes(ev, core=True),
                    }
                    put(ev / CORE, core)
                    self.assertEqual(qualified_scope(d), (ordinary, selected))
                    self.assertEqual(standard_core(d, ev), core)
                    for packet in selected:
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                    if len(selected) == 2:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            complete_qualification(ES, d, root, root, root, ev, root)
                    for packet in (S3, ES):
                        if packet not in selected:
                            self.assertIsNone(
                                qualification_profile(packet, d, root, root, root, ev)
                            )
                            continue
                        self.assertIsNotNone(qualification_profile(packet, d, root, root, root, ev))
                        complete_qualification(packet, d, root, root, root, ev, root)
                        self.assertEqual((ev / COMPLETE).exists(), packet == selected[-1])
                    verify_standard_completion(d, root, root, root, ev)
                    result = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(result["active_adapters"], d["standard_adapters"])
                    self.assertEqual(result["execution_order"], ordinary + selected)
                    self.assertEqual(result["delegated_adapters"], d["delegated_adapters"])
                    self.assertEqual(result["required_delegated_jobs"], d["delegated_jobs"])
                    self.assertNotIn("pending_adapters", result)
                    self.assertEqual(
                        qualified_execution_order(d, core, [{"packet": p} for p in selected]),
                        ordinary + selected,
                    )

            # No-qualifier workflow retains exactly the previous receipt contract.
            for n, active in enumerate(([], ["N-LOCAL", "AUTH", SORT])):
                clean = root / f"no-qualifier-{n}"
                clean.mkdir()
                d = context(active)
                old = {**standard_contract(d, d["standard_adapters"]), "reports": {}}
                put(clean / COMPLETE, old)
                self.assertEqual(json.loads((clean / COMPLETE).read_text()), old)
                self.assertNotIn("execution_order", old)
                self.assertFalse((clean / CORE).exists())
                verify_standard_completion(d, root, root, root, clean)
                (clean / COMPLETE).write_text(
                    json.dumps({**old, "execution_order": d["standard_adapters"]})
                )
                with self.assertRaisesRegex(ValueError, "unexpected qualified execution order"):
                    verify_standard_completion(d, root, root, root, clean)

    def test_qualified_census_rejects_incomplete_or_permuted_evidence(self):
        from copy import deepcopy
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualified_execution_order,
            qualified_scope,
            report_hashes,
            standard_contract,
            standard_core,
            verify_standard_completion,
        )
        from recipes import ADAPTERS
        from recipes import ES_LIFECYCLE as ES
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT

        d = {
            "active_adapters": ["N-LOCAL", S3, "AUTH", "WINDOW", ES, SORT],
            "standard_adapters": ["N-LOCAL", S3, "WINDOW", ES, SORT],
            "delegated_adapters": ["AUTH"],
            "delegated_jobs": {"auth-postgres": ["AUTH"]},
        }
        ordinary = ["N-LOCAL", "WINDOW", SORT]
        selected = [S3, ES]

        for field, variants in (
            (
                "active_adapters",
                [d["active_adapters"] + [SORT], d["active_adapters"] + ["unknown"]],
            ),
            (
                "standard_adapters",
                [
                    d["standard_adapters"][:-1],
                    d["standard_adapters"] + [SORT],
                    d["standard_adapters"][::-1],
                    d["standard_adapters"] + ["AUTH"],
                ],
            ),
            ("delegated_adapters", [[], ["AUTH", "AUTH"], ["AUTH", SORT]]),
            ("delegated_jobs", [{}, {"auth-postgres": ["AUTH", "AUTH"]}]),
        ):
            for variant in variants:
                invalid = {**d, field: variant}
                with self.subTest(field=field, variant=variant), self.assertRaises(ValueError):
                    qualified_scope(invalid)
        invalid = deepcopy(d)
        for key in ("active_adapters", "standard_adapters"):
            invalid[key] = [ES if p == S3 else S3 if p == ES else p for p in invalid[key]]
        with self.assertRaisesRegex(ValueError, "qualification substep order drift"):
            qualified_scope(invalid)

        def mock_record(ev, packet):
            spec = QUALIFIER[packet]
            raw = ev / spec["raw"]
            raw.mkdir()
            (raw / "ordinary.json").write_text("immutable fixture " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("receipt " + packet)

        modules = {
            "case_s3_advisory": SimpleNamespace(
                run=lambda *a: mock_record(a[3], S3),
                verify_s3_advisory=lambda *a: {"fixture": "S3"},
            ),
            "case_es_lifecycle": SimpleNamespace(
                run=lambda *a: mock_record(a[3], ES),
                verify_es_lifecycle=lambda *a: {"fixture": "ES"},
            ),
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as folder,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(folder)
            ev = root / "evidence"
            ev.mkdir()
            (ev / "prior").mkdir()
            raw = ev / "prior/ordinary.txt"
            raw.write_text("immutable nested ordinary evidence")
            core = {
                **standard_contract(d, ordinary, pending=True),
                "reports": report_hashes(ev, core=True),
            }
            put(ev / CORE, core)
            for packet in selected:
                spec = QUALIFIER[packet]
                (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")

            # The actual ordinary-core and qualifier sequence cannot be forged,
            # even with apparently complete but differently ordered inventories.
            for bad in (
                ordinary[:-1],
                ordinary + [SORT],
                ordinary[::-1],
                ordinary + ["AUTH"],
                ordinary + [S3],
            ):
                with self.assertRaisesRegex(ValueError, "ordinary execution order"):
                    qualified_execution_order(
                        d, {**core, "active_adapters": bad}, [{"packet": p} for p in selected]
                    )
            for bad in ([S3], [S3, S3], [ES, S3], [S3, ES, SORT], [S3, "AUTH"]):
                with self.assertRaisesRegex(ValueError, "qualification execution order"):
                    qualified_execution_order(d, core, [{"packet": p} for p in bad])

            # Corrupted core must fail before the first qualification executes.
            for field, variants in (
                (
                    "active_adapters",
                    (ordinary[:-1], ordinary + [SORT], ordinary[::-1], ordinary + ["AUTH"]),
                ),
                ("pending_adapters", ([S3], [S3, S3], [ES, S3], [S3, ES, SORT])),
            ):
                for variant in variants:
                    (ev / CORE).write_text(json.dumps({**core, field: variant}))
                    with self.assertRaisesRegex(ValueError, "wrong standard core scope"):
                        complete_qualification(S3, d, root, root, root, ev, root)
                    self.assertFalse((ev / ADAPTERS[S3]["receipt"]).exists())
            (ev / CORE).write_text(json.dumps(core))
            standard_core(d, ev)
            complete_qualification(S3, d, root, root, root, ev, root)
            before_es = (ev / QUALIFIER[S3]["marker"]).read_bytes()
            complete_qualification(ES, d, root, root, root, ev, root)
            self.assertEqual((ev / QUALIFIER[S3]["marker"]).read_bytes(), before_es)
            verify_standard_completion(d, root, root, root, ev)
            complete = json.loads((ev / COMPLETE).read_text())
            order = ordinary + selected
            registered = d["standard_adapters"]
            for field, variants in (
                (
                    "active_adapters",
                    [registered[:-1], registered + [SORT], order, registered + ["AUTH"]],
                ),
                (
                    "execution_order",
                    [order[:-1], order + [SORT], registered, order[::-1], order + ["AUTH"]],
                ),
            ):
                for variant in variants:
                    (ev / COMPLETE).write_text(json.dumps({**complete, field: variant}))
                    with self.assertRaisesRegex(ValueError, "census|execution order"):
                        verify_standard_completion(d, root, root, root, ev)
            without = {k: v for k, v in complete.items() if k != "execution_order"}
            (ev / COMPLETE).write_text(json.dumps(without))
            with self.assertRaisesRegex(ValueError, "execution order"):
                verify_standard_completion(d, root, root, root, ev)

            # Recompute the outer hash manifest after mutations so rejection must
            # come from independent core and marker checks, not just stale outer hashes.
            def rehash():
                (ev / COMPLETE).write_text(
                    json.dumps({**complete, "reports": report_hashes(ev, final=True)})
                )

            for file, error in (
                (raw, "core evidence drift"),
                (ev / QUALIFIER[S3]["raw"] / "ordinary.json", "stale actual S3"),
                (ev / QUALIFIER[ES]["raw"] / "ordinary.json", "stale actual ES"),
            ):
                saved = file.read_bytes()
                file.write_bytes(saved + b" tampered")
                rehash()
                with self.assertRaisesRegex(ValueError, error):
                    verify_standard_completion(d, root, root, root, ev)
                file.write_bytes(saved)
            for packet, other in ((S3, ES), (ES, S3)):
                marker = ev / QUALIFIER[packet]["marker"]
                saved = marker.read_bytes()
                bad = json.loads(saved)
                bad["packet"] = other
                marker.write_text(json.dumps(bad))
                rehash()
                with self.assertRaisesRegex(ValueError, "missing or stale actual"):
                    verify_standard_completion(d, root, root, root, ev)
                marker.unlink()
                rehash()
                with self.assertRaisesRegex(ValueError, "missing completed qualification marker"):
                    verify_standard_completion(d, root, root, root, ev)
                marker.write_bytes(saved)
            rehash()
            verify_standard_completion(d, root, root, root, ev)

    def test_parquet_part_advisory_exact_recipe_and_cumulative_census(self):
        from types import SimpleNamespace

        from ci import qualified_execution_order, qualified_scope, run_adapters
        from recipes import (
            ADAPTERS,
            H_FILES,
            LOCAL_HARNESS,
            LOCAL_PRODUCT,
            PARQUET_PART_ADVISORY,
            PARQUET_PART_HARNESS,
            PARQUET_PART_PRODUCT,
            extras,
            route,
            select,
        )

        alias = PARQUET_PART_ADVISORY
        packet = "CODEC-CONTRACT.parquet-serializer"
        branch = "perf/v1.14.3-parquet-part-advisory"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], [packet])
        for wrong in (branch + "-extra", "perf/v1.14.3-parquet", "perf/v1.14.3-e06"):
            self.e["pull_request"]["head"]["ref"] = wrong
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        self.e["pull_request"]["head"]["ref"] = branch
        self.e["pull_request"]["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()

        old = [
            "N-LOCAL",
            "SHARD-ACK",
            "AUTH",
            "WINDOW",
            "SLOTS-ID",
            "FRONTIER",
            "S3-ADVISORY",
            "LIFE-SRC.elasticsearch-source",
            "SORT-POLICY",
        ]
        prior = H_FILES | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old)
        )
        child = PARQUET_PART_PRODUCT | PARQUET_PART_HARNESS
        combined = prior | child
        self.assertEqual(
            list(ADAPTERS),
            old + [alias, "WS-CLEAN-EOF", "INFLUX-PRECISION", "INFLUX-SOURCE-NATIVE-TIME", "LOCAL-EMPTY-STABILITY", "PROTOBUF-LOCAL-IDENTITY"],
        )
        self.assertEqual(ADAPTERS["N-LOCAL"]["required"], LOCAL_PRODUCT)
        self.assertEqual(
            ADAPTERS["N-LOCAL"]["activation"],
            LOCAL_PRODUCT - {"tram/models/pipeline.py", "docs/connectors.md"},
        )
        self.assertEqual(
            ADAPTERS[alias]["activation"], {"tests/unit/test_parquet_part_contract.py"}
        )
        self.assertEqual(ADAPTERS[alias]["packet"], packet)
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            for name in combined:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", (packet,), child, combined, root), [alias])
            self.assertEqual(select("parent", (), (), child, root), [alias])
            self.assertEqual(select("parent", (), (), combined, root), old + [alias])
            self.assertEqual(
                select("parent", (), (), LOCAL_PRODUCT | LOCAL_HARNESS, root), ["N-LOCAL"]
            )
            self.assertEqual(
                route(old + [alias], "standard"),
                [
                    "N-LOCAL",
                    "SHARD-ACK",
                    "WINDOW",
                    "SLOTS-ID",
                    "S3-ADVISORY",
                    "LIFE-SRC.elasticsearch-source",
                    "SORT-POLICY",
                    alias,
                ],
            )
            for job in ("standard", "auth-postgres", "frontier-linux"):
                self.assertEqual(extras(old + [alias], job), extras(old, job))
            self.assertEqual(extras([alias]), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(route(old + [alias], "auth-postgres"), ["AUTH"])
            self.assertEqual(route(old + [alias], "frontier-linux"), ["FRONTIER"])
            active = old + [alias]
            standard = route(active, "standard")
            d = {
                "active_adapters": active,
                "standard_adapters": standard,
                "delegated_adapters": ["AUTH", "FRONTIER"],
                "delegated_jobs": {"auth-postgres": ["AUTH"], "frontier-linux": ["FRONTIER"]},
            }
            ordinary = ["N-LOCAL", "SHARD-ACK", "WINDOW", "SLOTS-ID", "SORT-POLICY", alias]
            qualifications = ["S3-ADVISORY", "LIFE-SRC.elasticsearch-source"]
            self.assertEqual(qualified_scope(d), (ordinary, qualifications))
            self.assertEqual(
                qualified_execution_order(
                    d, {"active_adapters": ordinary}, [{"packet": p} for p in qualifications]
                ),
                ordinary + qualifications,
            )
            with self.assertRaisesRegex(ValueError, "execution order drift"):
                qualified_execution_order(
                    d, {"active_adapters": ordinary[::-1]}, [{"packet": p} for p in qualifications]
                )
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), {"docs/connectors.md"}, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), {"tests/unit/test_parquet_part_contract.py"}, root)
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", ("E06-CODEC.parquet-serializer",), child, combined, root)
            for name in sorted(child):
                with (
                    self.subTest(missing_child=name),
                    self.assertRaisesRegex(ValueError, "incomplete|exact"),
                ):
                    select("child", (packet,), child - {name}, combined, root)
                with (
                    self.subTest(missing_parent=name),
                    self.assertRaisesRegex(ValueError, "partial|explicit reviewed"),
                ):
                    select("parent", (), (), child - {name}, root)
                f = root / name
                f.unlink()
                with self.subTest(missing_file=name), self.assertRaisesRegex(ValueError, "missing"):
                    select("child", (packet,), child, combined, root)
                f.touch()
            for extra in (
                "tram/serializers/parquet_serializer.py",
                ".github/workflows/perf-v143.yml",
            ):
                with self.assertRaisesRegex(ValueError, "unowned|exact"):
                    select("child", (packet,), child | {extra}, combined, root)
            with self.assertRaisesRegex(ValueError, "explicit reviewed"):
                select(
                    "parent", (), (), combined | {"tram/serializers/parquet_serializer.py"}, root
                )
            f = root / "tests/unit/test_parquet_part_contract.py"
            f.unlink()
            f.symlink_to(root / "docs/connectors.md")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select("child", (packet,), child, combined, root)
            f.unlink()
            f.touch()

            # Standard lane must run the exact admitted module and require receipt.
            ev = root / "evidence"
            ev.mkdir()
            with patch(
                "ci.importlib.import_module", return_value=SimpleNamespace(run=lambda *a: None)
            ) as load:
                with self.assertRaisesRegex(ValueError, "completion receipt"):
                    run_adapters(
                        {"active_adapters": [alias]}, "standard", root, root, root, ev, root
                    )
                load.assert_called_once_with("case_parquet_part_advisory")
            with patch(
                "ci.importlib.import_module",
                return_value=SimpleNamespace(
                    run=lambda *a: (ev / ADAPTERS[alias]["receipt"]).touch()
                ),
            ):
                self.assertEqual(
                    run_adapters(
                        {"active_adapters": [alias]}, "standard", root, root, root, ev, root
                    ),
                    ([alias], None),
                )

    def test_exact_shared_connector_guide_context_matrix(self):
        from copy import deepcopy

        from case_s3_advisory import (
            ADAPTER,
            GUIDE_ANCHOR,
            GUIDE_INSERT,
            GUIDE_INSERT_OFFSET,
            PARQUET_SCOPE,
            PARQUET_SCOPE_ALIAS,
            PARQUET_SCOPE_PACKET,
            verify_shared_guide,
        )
        from local_empty_guide import project_local_guide
        from recipes import LOCAL_EMPTY_PACKET, LOCAL_EMPTY_SCOPE, LOCAL_EMPTY_STABILITY

        full = (Path(__file__).resolve().parents[3] / "docs/connectors.md").read_bytes()
        local_context = {
            "mode": "parent", "registered_work": [],
            "active_adapters": [ADAPTER, PARQUET_SCOPE_ALIAS, LOCAL_EMPTY_STABILITY],
            "packet_scopes": {
                ADAPTER: {"packet": "N-CLOUD.s3-sink",
                          "scope": "partial A0617 L017 advisory lint/docs only; not runtime naming or provider delivery"},
                PARQUET_SCOPE_ALIAS: {"packet": PARQUET_SCOPE_PACKET, "scope": PARQUET_SCOPE},
                LOCAL_EMPTY_STABILITY: {"packet": LOCAL_EMPTY_PACKET, "scope": LOCAL_EMPTY_SCOPE},
            },
        }
        verify_shared_guide(full, local_context)
        actual = project_local_guide(full, local_context)
        self.assertEqual(actual.count(GUIDE_ANCHOR), 1)
        self.assertEqual(actual.index(GUIDE_ANCHOR) + len(GUIDE_ANCHOR), GUIDE_INSERT_OFFSET)
        self.assertEqual(actual.count(GUIDE_INSERT), 1)
        old = actual.replace(GUIDE_INSERT, b"")
        child = {
            "mode": "child",
            "registered_work": ["N-CLOUD.s3-sink"],
            "active_adapters": [ADAPTER],
            "packet_scopes": {},
        }
        parent = {
            "mode": "parent",
            "registered_work": [],
            "active_adapters": [ADAPTER],
            "packet_scopes": {},
        }
        combined = deepcopy(parent)
        combined["active_adapters"].append(PARQUET_SCOPE_ALIAS)
        combined["packet_scopes"][PARQUET_SCOPE_ALIAS] = {
            "packet": PARQUET_SCOPE_PACKET,
            "scope": PARQUET_SCOPE,
        }
        verify_shared_guide(old, child)
        verify_shared_guide(old, parent)
        verify_shared_guide(actual, combined)
        with self.assertRaisesRegex(ValueError, "guide drift"):
            verify_shared_guide(full, combined)
        for data, context in ((actual, child), (actual, parent), (old, combined)):
            with self.assertRaisesRegex(ValueError, "guide drift"):
                verify_shared_guide(data, context)
        for bad in (
            actual + GUIDE_INSERT,
            old + GUIDE_INSERT,
            actual.replace(GUIDE_INSERT, GUIDE_INSERT.replace(b"all null", b"all NULL")),
            actual.replace(b"#", b"+", 1),
        ):
            with self.assertRaisesRegex(ValueError, "guide drift"):
                verify_shared_guide(bad, combined)
        with self.assertRaisesRegex(ValueError, "guide drift"):
            verify_shared_guide(old.replace(b"#", b"+", 1), parent)

        cases = []
        for key in ("packet", "scope"):
            c = deepcopy(combined)
            c["packet_scopes"][PARQUET_SCOPE_ALIAS][key] += "-unreviewed"
            cases.append(c)
        missing = deepcopy(combined)
        missing["packet_scopes"].clear()
        cases.append(missing)
        unmarked = deepcopy(combined)
        unmarked["active_adapters"].remove(PARQUET_SCOPE_ALIAS)
        cases.append(unmarked)
        wrongmode = deepcopy(combined)
        wrongmode["mode"] = "child"
        cases.append(wrongmode)
        wrongregistered = deepcopy(combined)
        wrongregistered["registered_work"] = [PARQUET_SCOPE_PACKET]
        cases.append(wrongregistered)
        duplicate = deepcopy(combined)
        duplicate["active_adapters"].append(PARQUET_SCOPE_ALIAS)
        cases.append(duplicate)
        wrongalias = deepcopy(combined)
        wrongalias["active_adapters"].remove(PARQUET_SCOPE_ALIAS)
        wrongalias["active_adapters"].append(PARQUET_SCOPE_PACKET)
        wrongalias["packet_scopes"][PARQUET_SCOPE_PACKET] = wrongalias["packet_scopes"].pop(
            PARQUET_SCOPE_ALIAS
        )
        cases.append(wrongalias)
        for context in cases:
            for data in (actual, old):
                with self.assertRaisesRegex(ValueError, "Parquet advisory"):
                    verify_shared_guide(data, context)

    def test_ws_clean_eof_exact_admission_and_three_qualifier_workflow(self):
        import yaml
        from ci import lane_scope
        from recipes import (
            ADAPTERS,
            H_FILES,
            WS_CLEAN_EOF_HARNESS,
            WS_CLEAN_EOF_PACKET,
            WS_CLEAN_EOF_PRODUCT,
            extras,
            route,
            select,
            ws_clean_eof_extras,
        )
        from recipes import WS_CLEAN_EOF as WS

        branch = "perf/v1.14.3-ws-clean-eof"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], [WS_CLEAN_EOF_PACKET])
        self.e["pull_request"]["head"]["ref"] += "-unreviewed"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        self.assertEqual(ADAPTERS[WS]["packet"], "LIFE-SRC.websocket-source")
        self.assertIn("partial A0441", ADAPTERS[WS]["scope"])
        old = [
            "N-LOCAL",
            "SHARD-ACK",
            "AUTH",
            "WINDOW",
            "SLOTS-ID",
            "FRONTIER",
            "S3-ADVISORY",
            "LIFE-SRC.elasticsearch-source",
            "SORT-POLICY",
            "PARQUET-PART-ADVISORY",
        ]
        prior = H_FILES | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old)
        )
        child = WS_CLEAN_EOF_PRODUCT | WS_CLEAN_EOF_HARNESS
        combined = prior | child
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            for name in combined:
                f = root / name
                f.parent.mkdir(parents=True, exist_ok=True)
                f.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", (WS_CLEAN_EOF_PACKET,), child, combined, root), [WS])
            with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                select("child", (WS,), child, combined, root)
            active = select("parent", (), (), combined, root)
            self.assertEqual(active, old + [WS])
            self.assertEqual(
                list(ADAPTERS), old + [WS, "INFLUX-PRECISION", "INFLUX-SOURCE-NATIVE-TIME", "LOCAL-EMPTY-STABILITY", "PROTOBUF-LOCAL-IDENTITY"]
            )
            self.assertEqual(route(active, "standard"), route(old, "standard") + [WS])
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(route(active, "frontier-linux"), ["FRONTIER"])
            self.assertEqual(extras(active), extras(old))
            self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
            self.assertEqual(extras([WS]), "msgpack_ser")
            self.assertEqual(ws_clean_eof_extras(active), "dev,websocket")
            self.assertIsNone(ws_clean_eof_extras(old))
            self.assertEqual(
                lane_scope({"active_adapters": [WS]}, "standard"),
                {
                    "lane": "standard",
                    "adapters": [WS],
                    "extras": "msgpack_ser",
                    "ws_clean_eof_extras": "dev,websocket",
                },
            )
            for path in sorted(child):
                with (
                    self.subTest(missing=path),
                    self.assertRaisesRegex(ValueError, "incomplete|exact"),
                ):
                    select("child", (WS_CLEAN_EOF_PACKET,), child - {path}, combined, root)
                with (
                    self.subTest(parent_missing=path),
                    self.assertRaisesRegex(ValueError, "partial|explicit reviewed"),
                ):
                    select("parent", (), (), combined - {path}, root)
                f = root / path
                f.unlink()
                with self.assertRaisesRegex(ValueError, "missing"):
                    select("child", (WS_CLEAN_EOF_PACKET,), child, combined, root)
                f.touch()
            for extra in ("tram/connectors/websocket/sink.py", "scripts/perf/v143/compare.py"):
                with self.assertRaisesRegex(ValueError, "unowned|exact"):
                    select("child", (WS_CLEAN_EOF_PACKET,), child | {extra}, combined, root)
            with self.assertRaisesRegex(ValueError, "partial"):
                select("parent", (), (), prior | {"tram/connectors/websocket/source.py"}, root)
            test = root / "tests/unit/test_websocket_normal_close.py"
            test.unlink()
            test.symlink_to(root / "tram/connectors/websocket/source.py")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select("child", (WS_CLEAN_EOF_PACKET,), child, combined, root)
        wf = yaml.load(
            (Path(__file__).resolve().parents[3] / ".github/workflows/perf-v143.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(set(wf["jobs"]), {"run", "auth-postgres", "frontier-linux"})
        steps = wf["jobs"]["run"]["steps"]
        normal = next(
            i for i, x in enumerate(steps) if x.get("run") == "python scripts/perf/v143/ci.py run"
        )
        s3, es, ws, influx, native, local, protobuf, upload = steps[normal + 1 : normal + 9]
        self.assertIn("ci.py s3-profile", s3["run"])
        self.assertIn("ci.py es-profile", es["run"])
        for previous in (s3, es):
            self.assertNotIn("verify-standard", previous["run"])
            self.assertNotIn("ws-venv", previous["run"])
        for token in (
            "ci.py ws-profile",
            "none) ;;",
            "dev,websocket)",
            "set -euo pipefail",
            '"$root/ws-venv"',
            '"$root/ws-pkg"',
            "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2",
            "ws-pip.json",
            "websockets==14.2",
            "pip check | tee",
            "ws-pip-check.log",
            "test_ws_clean_eof_adapter.py -v",
            "ci.py ws-clean-eof",
        ):
            self.assertIn(token, ws["run"])
        self.assertNotIn("GITHUB_PATH", ws["run"])
        self.assertNotIn("dev,websocket", steps[normal - 2]["run"])
        self.assertNotIn("ci.py verify-standard", ws["run"])
        self.assertIn("ci.py influx-profile", influx["run"])
        self.assertNotIn("ci.py verify-standard", influx["run"])
        self.assertIn("ci.py influx-source-native-time-profile", native["run"])
        self.assertNotIn("ci.py verify-standard", native["run"])
        self.assertIn("ci.py local-empty-stability-profile", local["run"])
        self.assertIn("ci.py local-empty-stability-run", local["run"])
        self.assertNotIn("ci.py verify-standard", local["run"])
        self.assertIn("ci.py protobuf-local-identity-profile", protobuf["run"])
        self.assertTrue(protobuf["run"].rstrip().endswith("ci.py verify-standard"))
        self.assertEqual(upload["if"], "always()")

    def test_ws_all_eight_qualification_subsets_and_parquet_ordinary_marker(self):
        from itertools import combinations
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import S3_ADVISORY as S3
        from recipes import WS_CLEAN_EOF as WS

        qualifiers = (S3, ES, WS)
        previous = [
            "N-LOCAL",
            "SHARD-ACK",
            "AUTH",
            "WINDOW",
            "SLOTS-ID",
            "FRONTIER",
            S3,
            ES,
            "SORT-POLICY",
            "PARQUET-PART-ADVISORY",
            WS,
        ]

        def mock_record(ev, packet):
            spec = QUALIFIER[packet]
            raw = ev / spec["raw"]
            raw.mkdir()
            (raw / "ordinary.json").write_text("MOCK receipt " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("MOCK receipt " + packet)

        modules = {
            "case_s3_advisory": SimpleNamespace(
                run=lambda *a: mock_record(a[3], S3), verify_s3_advisory=lambda *a: {"mock": "S3"}
            ),
            "case_es_lifecycle": SimpleNamespace(
                run=lambda *a: mock_record(a[3], ES), verify_es_lifecycle=lambda *a: {"mock": "ES"}
            ),
            "case_ws_clean_eof": SimpleNamespace(
                run=lambda *a: mock_record(a[3], WS), verify_ws_clean_eof=lambda *a: {"mock": "WS"}
            ),
        }
        # The now-integrated Parquet recipe remains an ordinary adapter. Its
        # mock marker exercises immutable core evidence only; no product
        # qualification claim. Use the real registered recipe and receipt path.
        parquet = "PARQUET-PART-ADVISORY"
        self.assertEqual(ADAPTERS[parquet]["receipt"], "parquet-part-complete.json")
        with (
            tempfile.TemporaryDirectory(dir=HERE) as folder,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(folder)
            for i, selected in enumerate(
                sub for n in range(4) for sub in combinations(qualifiers, n)
            ):
                active = [p for p in previous if p not in qualifiers or p in selected]
                standard = route(active, "standard")
                ordinary = [p for p in standard if p not in qualifiers]
                d = {
                    "active_adapters": active,
                    "standard_adapters": standard,
                    "delegated_adapters": [p for p in active if p not in standard],
                    "delegated_jobs": {
                        lane: route(active, lane) for lane in DEDICATED if route(active, lane)
                    },
                }
                self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                ev = root / str(i)
                ev.mkdir()
                (ev / ADAPTERS[parquet]["receipt"]).write_text(
                    "MOCK Parquet ordinary marker, not certification"
                )
                (ev / "prior").mkdir()
                (ev / "prior" / "ordinary.json").write_text("MOCK raw")
                if selected:
                    put(
                        ev / CORE,
                        {
                            **standard_contract(d, ordinary, pending=True),
                            "reports": report_hashes(ev, core=True),
                        },
                    )
                else:
                    put(
                        ev / COMPLETE,
                        {**standard_contract(d, standard), "reports": report_hashes(ev)},
                    )
                for packet in qualifiers:
                    profile = qualification_profile(packet, d, root, root, root, ev)
                    if packet not in selected:
                        self.assertIsNone(profile)
                        continue
                    self.assertIsNotNone(profile)
                    spec = QUALIFIER[packet]
                    (ev / spec["controls"]).write_text(
                        f"MOCK controls\nRan {spec['count']} tests\n\nOK\n"
                    )
                    (ev / spec["pip"]).write_text("MOCK pip")
                    if packet == WS:
                        (ev / spec["pip_check"]).write_text("MOCK pip check")
                    complete_qualification(packet, d, root, root, root, ev, root)
                    self.assertEqual((ev / COMPLETE).exists(), packet == selected[-1])
                verify_standard_completion(d, root, root, root, ev)
                complete = json.loads((ev / COMPLETE).read_text())
                self.assertEqual(complete["active_adapters"], standard)
                if selected:
                    self.assertEqual(complete["execution_order"], ordinary + list(selected))
                else:
                    self.assertNotIn("execution_order", complete)
                for spec in ("s3", "es", "ws"):
                    packet = {"s3": S3, "es": ES, "ws": WS}[spec]
                    self.assertEqual(
                        (ev / QUALIFIER[packet]["marker"]).exists(), packet in selected
                    )
                if tuple(selected) == qualifiers:

                    def rehash():
                        (ev / COMPLETE).write_text(
                            json.dumps({**complete, "reports": report_hashes(ev, final=True)})
                        )

                    for f, error in (
                        (ev / "ws-pip.json", "missing qualification artifact"),
                        (ev / "ws-pip-check.log", "missing qualification artifact"),
                        (
                            ev / "standard-ws-qualification.json",
                            "missing completed qualification marker",
                        ),
                    ):
                        saved = f.read_bytes()
                        f.unlink()
                        rehash()
                        with self.assertRaisesRegex(ValueError, error):
                            verify_standard_completion(d, root, root, root, ev)
                        f.write_bytes(saved)
                    for f, error in (
                        (ev / "ws-clean-eof/ordinary.json", "stale actual WS"),
                        (ev / "es-lifecycle/ordinary.json", "stale actual ES"),
                        (ev / "s3-advisory/ordinary.json", "stale actual S3"),
                        (ev / ADAPTERS[parquet]["receipt"], "core evidence drift"),
                    ):
                        saved = f.read_bytes()
                        f.write_bytes(saved + b" changed")
                        rehash()
                        with self.assertRaisesRegex(ValueError, error):
                            verify_standard_completion(d, root, root, root, ev)
                        f.write_bytes(saved)
                    rehash()
                    verify_standard_completion(d, root, root, root, ev)

    def test_influx_precision_exact_recipe_scope_and_untimed_workflow(self):
        import yaml
        from ci import lane_scope
        from recipes import (
            ADAPTERS,
            DEDICATED,
            H_FILES,
            INFLUX_HARNESS,
            INFLUX_PRECISION,
            INFLUX_PRODUCT,
            extras,
            route,
            select,
        )

        alias = INFLUX_PRECISION
        branch = "perf/v1.14.3-influx-precision"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], ["PRECISION"])
        for other in (branch + "-extra", "perf/v1.14.3-e13", "perf/v1.14.3-codec"):
            self.e["pull_request"]["head"]["ref"] = other
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        self.e["pull_request"]["head"]["ref"] = branch
        self.e["pull_request"]["base"]["ref"] = "main"
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.go()
        old = [
            "N-LOCAL",
            "SHARD-ACK",
            "AUTH",
            "WINDOW",
            "SLOTS-ID",
            "FRONTIER",
            "S3-ADVISORY",
            "LIFE-SRC.elasticsearch-source",
            "SORT-POLICY",
            "PARQUET-PART-ADVISORY",
            "WS-CLEAN-EOF",
        ]
        self.assertEqual(list(ADAPTERS), old + [alias, "INFLUX-SOURCE-NATIVE-TIME", "LOCAL-EMPTY-STABILITY", "PROTOBUF-LOCAL-IDENTITY"])
        self.assertEqual(ADAPTERS[alias]["packet"], "PRECISION")
        self.assertEqual(
            ADAPTERS[alias]["activation"], {"tests/integration/test_influxdb_precision.py"}
        )
        prior = H_FILES | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old)
        )
        child = INFLUX_PRODUCT | INFLUX_HARNESS
        combined = prior | child
        with tempfile.TemporaryDirectory(dir=HERE) as folder:
            root = Path(folder)
            for path in combined:
                f = root / path
                f.parent.mkdir(parents=True, exist_ok=True)
                f.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", ("PRECISION",), child, combined, root), [alias])
            self.assertEqual(select("parent", (), (), combined, root), old + [alias])
            self.assertEqual(select("parent", (), (), child, root), [alias])
            self.assertEqual(extras([alias]), "msgpack_ser")
            self.assertEqual(
                lane_scope({"active_adapters": [alias]}, "standard"),
                {
                    "lane": "standard",
                    "adapters": [alias],
                    "extras": "msgpack_ser",
                    "influx_precision_extras": "dev,influxdb",
                },
            )
            for job in ("standard", *DEDICATED):
                self.assertEqual(extras(old + [alias], job), extras(old, job))
            self.assertEqual(route(old + [alias], "auth-postgres"), ["AUTH"])
            self.assertEqual(route(old + [alias], "frontier-linux"), ["FRONTIER"])
            for path in sorted(child):
                with (
                    self.subTest(missing=path),
                    self.assertRaisesRegex(ValueError, "incomplete|exact"),
                ):
                    select("child", ("PRECISION",), child - {path}, combined, root)
                with (
                    self.subTest(parent_missing=path),
                    self.assertRaisesRegex(ValueError, "partial|explicit reviewed"),
                ):
                    select("parent", (), (), child - {path}, root)
                f = root / path
                f.unlink()
                with self.assertRaisesRegex(ValueError, "missing"):
                    select("child", ("PRECISION",), child, combined, root)
                f.touch()
            f = root / "tests/integration/test_influxdb_precision.py"
            f.unlink()
            f.symlink_to(root / "tram/connectors/influxdb/sink.py")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select("child", ("PRECISION",), child, combined, root)
            f.unlink()
            f.touch()
            for other in ("E13-QUERY", "OUTCOME", "CODEC-CONTRACT"):
                with self.assertRaisesRegex(ValueError, "lacks a reviewed"):
                    select("child", (other,), child, combined, root)
            with self.assertRaisesRegex(ValueError, "unowned"):
                select(
                    "child",
                    ("PRECISION",),
                    child | {"tram/connectors/influxdb/source.py"},
                    combined,
                    root,
                )
        workflow = yaml.load(
            (Path(__file__).resolve().parents[3] / ".github/workflows/perf-v143.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(set(workflow["jobs"]), {"run", "auth-postgres", "frontier-linux"})
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        steps = workflow["jobs"]["run"]["steps"]
        normal = next(
            i for i, x in enumerate(steps) if x.get("run") == "python scripts/perf/v143/ci.py run"
        )
        s3 = next(i for i, x in enumerate(steps) if "ci.py s3-profile" in x.get("run", ""))
        es = next(i for i, x in enumerate(steps) if "ci.py es-profile" in x.get("run", ""))
        ws = next(i for i, x in enumerate(steps) if "ci.py ws-profile" in x.get("run", ""))
        influx = next(i for i, x in enumerate(steps) if "ci.py influx-profile" in x.get("run", ""))
        self.assertEqual([s3, es, ws, influx], [normal + 1, normal + 2, normal + 3, normal + 4])
        self.assertNotIn("verify-standard", steps[ws]["run"])
        step = steps[influx]["run"]
        for token in (
            "set -euo pipefail",
            "none) ;;",
            "dev,influxdb)",
            '"$root/influx-venv"',
            '"$root/influx-pkg"',
            "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2",
            "influxdb-client==1.50.0",
            '--report "$root/evidence/influx-pip.json"',
            'pip check > "$root/evidence/influx-pip-check.log"',
            "test_influx_precision_adapter.py -v",
            "ci.py influx-precision",
        ):
            self.assertIn(token, step)
        self.assertNotIn("ci.py verify-standard", step)
        native = steps[influx + 1]["run"]
        self.assertIn("ci.py influx-source-native-time-profile", native)
        self.assertNotIn("ci.py verify-standard", native)
        local = steps[influx + 2]["run"]
        self.assertIn("ci.py local-empty-stability-profile", local)
        self.assertNotIn("ci.py verify-standard", local)
        protobuf = steps[influx + 3]["run"]
        self.assertIn("ci.py protobuf-local-identity-profile", protobuf)
        self.assertTrue(protobuf.rstrip().endswith("python scripts/perf/v143/ci.py verify-standard"))
        self.assertNotIn("GITHUB_PATH", step)
        self.assertNotIn("influx", steps[normal - 2]["run"])
        for priorstep in (s3, es, ws):
            self.assertNotIn("influx-venv", steps[priorstep]["run"])
        self.assertEqual(steps[influx + 4]["if"], "always()")
        for lane in ("auth-postgres", "frontier-linux"):
            self.assertNotIn("influx-precision", str(workflow["jobs"][lane]))

    def test_all_four_qualification_subsets_keep_order_and_mandatory_evidence(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            qualified_execution_order,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_PRECISION as I
        from recipes import S3_ADVISORY as S3
        from recipes import WS_CLEAN_EOF as WS

        qualifiers = (S3, ES, WS, I)

        def mockrun(ev, p):
            raw = ev / QUALIFIER[p]["raw"]
            raw.mkdir()
            (raw / "data.json").write_text("test-only synthetic receipt " + p)
            (ev / ADAPTERS[p]["receipt"]).write_text("test-only mock gate receipt")

        modules = {
            "case_s3_advisory": SimpleNamespace(
                run=lambda *a: mockrun(a[3], S3), verify_s3_advisory=lambda *a: {"fixture": S3}
            ),
            "case_es_lifecycle": SimpleNamespace(
                run=lambda *a: mockrun(a[3], ES), verify_es_lifecycle=lambda *a: {"fixture": ES}
            ),
            "case_ws_clean_eof": SimpleNamespace(
                run=lambda *a: mockrun(a[3], WS), verify_ws_clean_eof=lambda *a: {"fixture": WS}
            ),
            "case_influx_precision": SimpleNamespace(
                run=lambda *a: mockrun(a[3], I), verify_influx_precision=lambda *a: {"fixture": I}
            ),
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as folder,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(folder)
            for n, flags in enumerate(product((False, True), repeat=4)):
                selected = [p for p, flag in zip(qualifiers, flags, strict=True) if flag]
                active = [
                    "N-LOCAL",
                    "AUTH",
                    "FRONTIER",
                    *([S3] if flags[0] else []),
                    *([ES] if flags[1] else []),
                    "SORT-POLICY",
                    "PARQUET-PART-ADVISORY",
                    *([WS] if flags[2] else []),
                    *([I] if flags[3] else []),
                ]
                standard = route(active, "standard")
                d = {
                    "active_adapters": active,
                    "standard_adapters": standard,
                    "delegated_adapters": ["AUTH", "FRONTIER"],
                    "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                }
                ordinary = ["N-LOCAL", "SORT-POLICY", "PARQUET-PART-ADVISORY"]
                ev = root / str(n)
                ev.mkdir()
                put(
                    ev / (CORE if selected else COMPLETE),
                    {**standard_contract(d, ordinary, pending=bool(selected)), "reports": {}},
                )
                for p in qualifiers:
                    if p not in selected:
                        self.assertIsNone(qualification_profile(p, d, root, root, root, ev))
                if selected:
                    core = json.loads((ev / CORE).read_text())
                    for p in selected[1:]:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            qualification_profile(p, d, root, root, root, ev)
                    for p in selected:
                        spec = QUALIFIER[p]
                        self.assertIsNotNone(qualification_profile(p, d, root, root, root, ev))
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if p in (WS, I):
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(p, d, root, root, root, ev, root)
                        self.assertEqual((ev / COMPLETE).exists(), p == selected[-1])
                    result = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(result["active_adapters"], standard)
                    self.assertEqual(result["execution_order"], ordinary + selected)
                    self.assertEqual(
                        qualified_execution_order(d, core, [{"packet": p} for p in selected]),
                        ordinary + selected,
                    )
                verify_standard_completion(d, root, root, root, ev)
                if I in selected:
                    marker = ev / QUALIFIER[I]["marker"]
                    saved_marker = marker.read_bytes()
                    for key, wrong in (
                        ("packet", S3),
                        ("context_sha256", "0" * 64),
                        ("gate", {"fixture": ES}),
                        ("artifacts", {}),
                    ):
                        mutated = json.loads(saved_marker)
                        mutated[key] = wrong
                        marker.write_text(json.dumps(mutated))
                        result = json.loads((ev / COMPLETE).read_text())
                        result["reports"] = report_hashes(ev, final=True)
                        (ev / COMPLETE).write_text(json.dumps(result))
                        with self.assertRaisesRegex(ValueError, "missing or stale actual"):
                            verify_standard_completion(d, root, root, root, ev)
                    marker.write_bytes(saved_marker)
                    result = json.loads((ev / COMPLETE).read_text())
                    result["reports"] = report_hashes(ev, final=True)
                    (ev / COMPLETE).write_text(json.dumps(result))
                    if len(selected) > 1:
                        with self.assertRaisesRegex(ValueError, "qualification execution order"):
                            qualified_execution_order(
                                d, core, [{"packet": p} for p in reversed(selected)]
                            )
                    for path in (
                        QUALIFIER[I]["marker"],
                        QUALIFIER[I]["pip"],
                        QUALIFIER[I]["pip_check"],
                        QUALIFIER[I]["raw"] + "/data.json",
                    ):
                        f = ev / path
                        saved = f.read_bytes()
                        f.unlink()
                        # Even with final outer hashes recomputed, each missing
                        # independent marker/raw/install file must still fail.
                        result = json.loads((ev / COMPLETE).read_text())
                        result["reports"] = report_hashes(ev, final=True)
                        (ev / COMPLETE).write_text(json.dumps(result))
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        f.write_bytes(saved)
                        result["reports"] = report_hashes(ev, final=True)
                        (ev / COMPLETE).write_text(json.dumps(result))
                    verify_standard_completion(d, root, root, root, ev)
                else:
                    f = ev / QUALIFIER[I]["pip_check"]
                    f.touch()
                    result = json.loads((ev / COMPLETE).read_text())
                    result["reports"] = report_hashes(ev, final=True)
                    (ev / COMPLETE).write_text(json.dumps(result))
                    with self.assertRaisesRegex(ValueError, "unexpected qualification"):
                        verify_standard_completion(d, root, root, root, ev)
                    f.unlink()

    def test_influx_source_native_time_child_and_full_parent_scope(self):
        from recipes import (
            ADAPTERS,
            H_FILES,
            INFLUX_SOURCE_HARNESS,
            INFLUX_SOURCE_PACKET,
            INFLUX_SOURCE_PRODUCT,
            INFLUX_SOURCE_TEST_MAINTENANCE,
            extras,
            route,
            select,
        )
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX

        branch = "perf/v1.14.3-influx-source-native-time"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], [INFLUX_SOURCE_PACKET])
        for wrong in (branch + "-extra", "perf/v1.14.3-influx-source"):
            self.e["pull_request"]["head"]["ref"] = wrong
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        self.assertEqual(INFLUX_SOURCE_PACKET, "LIFE-SRC.influxdb-source")
        self.assertEqual(
            ADAPTERS[INFLUX]["activation"], {"tests/unit/test_influxdb_source_native_timestamps.py"}
        )
        old = [p for p in ADAPTERS if p not in {INFLUX, "LOCAL-EMPTY-STABILITY", "PROTOBUF-LOCAL-IDENTITY"}]
        self.assertEqual(list(ADAPTERS), old + [INFLUX, "LOCAL-EMPTY-STABILITY", "PROTOBUF-LOCAL-IDENTITY"])
        prior = H_FILES | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old)
        )
        self.assertEqual(INFLUX_SOURCE_TEST_MAINTENANCE, {"tests/unit/test_executor.py"})
        child = INFLUX_SOURCE_PRODUCT | INFLUX_SOURCE_TEST_MAINTENANCE | INFLUX_SOURCE_HARNESS
        self.assertEqual(len(child), 13)
        with tempfile.TemporaryDirectory(dir=HERE) as location:
            root = Path(location)
            for path in prior | child:
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("parent", (), (), prior | child, root), old + [INFLUX])
            self.assertEqual(
                select("child", (INFLUX_SOURCE_PACKET,), child, prior | child, root), [INFLUX]
            )
            self.assertEqual(extras([INFLUX]), "msgpack_ser")
            for lane in ("standard", "auth-postgres", "frontier-linux"):
                self.assertEqual(extras(old, lane), extras(old + [INFLUX], lane))
            self.assertEqual(route([INFLUX], "standard"), [INFLUX])
            self.assertEqual(route([INFLUX], "auth-postgres"), [])
            for missing in child:
                with (
                    self.subTest(missing=missing),
                    self.assertRaisesRegex(ValueError, "exact|incomplete"),
                ):
                    select("child", (INFLUX_SOURCE_PACKET,), child - {missing}, prior | child, root)
                with self.assertRaisesRegex(ValueError, "partial|explicit reviewed"):
                    select("parent", (), (), child - {missing}, root)
            for extra in (
                "tram/connectors/influxdb/sink.py",
                "tests/unit/test_influxdb_connectors.py",
            ):
                with self.assertRaisesRegex(ValueError, "unowned|exact"):
                    select("child", (INFLUX_SOURCE_PACKET,), child | {extra}, prior | child, root)
            test = root / "tests/unit/test_influxdb_source_native_timestamps.py"
            test.unlink()
            test.symlink_to(root / "tram/connectors/influxdb/source.py")
            with self.assertRaisesRegex(ValueError, "nonregular"):
                select("child", (INFLUX_SOURCE_PACKET,), child, prior | child, root)

    def test_influx_source_native_time_all_sixteen_qualifier_combinations_and_readback(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX
        from recipes import PARQUET_PART_ADVISORY as PARQUET
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT
        from recipes import WS_CLEAN_EOF as WS

        quals = [S3, ES, WS, INFLUX]

        def mock_record(ev, packet):
            folder = ev / QUALIFIER[packet]["raw"]
            folder.mkdir()
            (folder / "ordinary.txt").write_text("synthetic test-only raw " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            ADAPTERS[packet]["module"]: SimpleNamespace(
                run=lambda *a, p=packet: mock_record(a[3], p),
                **{fn: lambda *a, p=packet: {"fixture": p}},
            )
            for packet, fn in zip(
                quals,
                (
                    "verify_s3_advisory",
                    "verify_es_lifecycle",
                    "verify_ws_clean_eof",
                    "verify_influx_source_native_time",
                ),
                strict=True,
            )
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as location,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(location)
            for flags in product((False, True), repeat=4):
                with self.subTest(flags=flags):
                    chosen = [p for p, flag in zip(quals, flags, strict=True) if flag]
                    active = [
                        p
                        for p in ADAPTERS
                        if p in {"N-LOCAL", "AUTH", "FRONTIER", SORT, PARQUET, *chosen}
                    ]
                    standard = route(active, "standard")
                    ordinary = [p for p in standard if p not in quals]
                    d = {
                        "active_adapters": active,
                        "standard_adapters": standard,
                        "delegated_adapters": ["AUTH", "FRONTIER"],
                        "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                    }
                    self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                    ev = root / str(flags)
                    ev.mkdir()
                    (ev / "ordinary.json").write_text("frozen test-only common evidence")
                    put(
                        ev / (CORE if chosen else COMPLETE),
                        {
                            **standard_contract(d, ordinary, pending=bool(chosen)),
                            "reports": report_hashes(ev, core=bool(chosen)),
                        },
                    )
                    if INFLUX in chosen and chosen[0] != INFLUX:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            qualification_profile(INFLUX, d, root, root, root, ev)
                    for packet in quals:
                        profile = qualification_profile(packet, d, root, root, root, ev)
                        if packet not in chosen:
                            self.assertIsNone(profile)
                            continue
                        self.assertEqual(profile, ADAPTERS[packet]["extras"])
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if "pip_check" in spec:
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(packet, d, root, root, root, ev, root)
                    verify_standard_completion(d, root, root, root, ev)
                    final = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(final["active_adapters"], standard)
                    self.assertEqual(
                        final.get("execution_order"), ordinary + chosen if chosen else None
                    )
                    for packet in chosen:
                        raw = ev / QUALIFIER[packet]["raw"] / "ordinary.txt"
                        saved = raw.read_bytes()
                        raw.write_text("tampered while mock summary unchanged")
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        raw.write_bytes(saved)
                    for packet in (WS, INFLUX):
                        if packet not in chosen:
                            continue
                        check = ev / QUALIFIER[packet]["pip_check"]
                        saved = check.read_bytes()
                        check.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(ValueError, "missing qualification artifact"):
                            verify_standard_completion(d, root, root, root, ev)
                        check.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)
                        marker = ev / QUALIFIER[packet]["marker"]
                        saved = marker.read_bytes()
                        marker.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            verify_standard_completion(d, root, root, root, ev)
                        marker.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)

    def test_all_thirtytwo_precision_and_source_qualifier_combinations(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_PRECISION as PRECISION
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX
        from recipes import PARQUET_PART_ADVISORY as PARQUET
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT
        from recipes import WS_CLEAN_EOF as WS

        quals = [S3, ES, WS, PRECISION, INFLUX]

        def mock_record(ev, packet):
            folder = ev / QUALIFIER[packet]["raw"]
            folder.mkdir()
            (folder / "ordinary.txt").write_text("synthetic test-only raw " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            ADAPTERS[packet]["module"]: SimpleNamespace(
                run=lambda *a, p=packet: mock_record(a[3], p),
                **{fn: lambda *a, p=packet: {"fixture": p}},
            )
            for packet, fn in zip(
                quals,
                (
                    "verify_s3_advisory",
                    "verify_es_lifecycle",
                    "verify_ws_clean_eof",
                    "verify_influx_precision",
                    "verify_influx_source_native_time",
                ),
                strict=True,
            )
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as location,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(location)
            for flags in product((False, True), repeat=5):
                with self.subTest(flags=flags):
                    chosen = [p for p, flag in zip(quals, flags, strict=True) if flag]
                    active = [
                        p
                        for p in ADAPTERS
                        if p in {"N-LOCAL", "AUTH", "FRONTIER", SORT, PARQUET, *chosen}
                    ]
                    standard = route(active, "standard")
                    ordinary = [p for p in standard if p not in quals]
                    d = {
                        "active_adapters": active,
                        "standard_adapters": standard,
                        "delegated_adapters": ["AUTH", "FRONTIER"],
                        "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                    }
                    self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                    ev = root / str(flags)
                    ev.mkdir()
                    (ev / "ordinary.json").write_text("frozen test-only common evidence")
                    put(
                        ev / (CORE if chosen else COMPLETE),
                        {
                            **standard_contract(d, ordinary, pending=bool(chosen)),
                            "reports": report_hashes(ev, core=bool(chosen)),
                        },
                    )
                    if INFLUX in chosen and chosen[0] != INFLUX:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            qualification_profile(INFLUX, d, root, root, root, ev)
                    for packet in quals:
                        profile = qualification_profile(packet, d, root, root, root, ev)
                        if packet not in chosen:
                            self.assertIsNone(profile)
                            continue
                        self.assertEqual(profile, ADAPTERS[packet]["extras"])
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if "pip_check" in spec:
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(packet, d, root, root, root, ev, root)
                    verify_standard_completion(d, root, root, root, ev)
                    final = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(final["active_adapters"], standard)
                    self.assertEqual(
                        final.get("execution_order"), ordinary + chosen if chosen else None
                    )
                    for packet in chosen:
                        raw = ev / QUALIFIER[packet]["raw"] / "ordinary.txt"
                        saved = raw.read_bytes()
                        raw.write_text("tampered while mock summary unchanged")
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        raw.write_bytes(saved)
                    for packet in (WS, PRECISION, INFLUX):
                        if packet not in chosen:
                            continue
                        check = ev / QUALIFIER[packet]["pip_check"]
                        saved = check.read_bytes()
                        check.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(ValueError, "missing qualification artifact"):
                            verify_standard_completion(d, root, root, root, ev)
                        check.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)
                        marker = ev / QUALIFIER[packet]["marker"]
                        saved = marker.read_bytes()
                        marker.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            verify_standard_completion(d, root, root, root, ev)
                        marker.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)

    def test_local_empty_stability_exact_child_and_parent_recipe(self):
        from recipes import (
            ADAPTERS,
            H_FILES,
            LOCAL_EMPTY_HARNESS,
            LOCAL_EMPTY_PACKET,
            LOCAL_EMPTY_PRODUCT,
            extras,
            route,
            select,
        )
        from recipes import LOCAL_EMPTY_STABILITY as LOCAL

        branch = "perf/v1.14.3-local-empty-stability"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], [LOCAL_EMPTY_PACKET])
        for wrong in (branch + "-extra", "perf/v1.14.3-local-suffix"):
            self.e["pull_request"]["head"]["ref"] = wrong
            with self.assertRaisesRegex(ValueError, "not registered"):
                self.go()
        old = list(ADAPTERS)[:-2]
        self.assertEqual(list(ADAPTERS), old + [LOCAL, "PROTOBUF-LOCAL-IDENTITY"])
        self.assertEqual(LOCAL_EMPTY_PACKET, "E09-FILES.local-source")
        self.assertEqual(ADAPTERS[LOCAL]["activation"], {"tests/unit/test_local_empty_stability.py"})
        prior = H_FILES | set().union(*(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old))
        child = LOCAL_EMPTY_PRODUCT | LOCAL_EMPTY_HARNESS
        self.assertEqual(len(child), 17)
        with tempfile.TemporaryDirectory(dir=HERE) as loc:
            root=Path(loc)
            for path in prior | child:
                f=root/path
                f.parent.mkdir(parents=True,exist_ok=True)
                f.touch()
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", (LOCAL_EMPTY_PACKET,), child, prior|child, root), [LOCAL])
            self.assertEqual(select("parent", (), (), prior|child, root), old+[LOCAL])
            self.assertEqual(extras([LOCAL]), "msgpack_ser")
            self.assertEqual(extras(old+[LOCAL]), extras(old))
            self.assertEqual(route([LOCAL],"auth-postgres"), [])
            for omitted in child:
                with self.assertRaisesRegex(ValueError,"exact|incomplete"):
                    select("child",(LOCAL_EMPTY_PACKET,),child-{omitted},prior|child,root)
                if omitted not in prior:
                    with self.assertRaisesRegex(ValueError,"partial|explicit reviewed"):
                        select("parent",(),(),(prior|child)-{omitted},root)
            for extra in ("tram/connectors/local/sink.py","tram/pipeline/process_sharding.py"):
                with self.assertRaisesRegex(ValueError,"unowned|exact"):
                    select("child",(LOCAL_EMPTY_PACKET,),child|{extra},prior|child,root)
            focused=root/"tests/unit/test_local_empty_stability.py"
            focused.unlink()
            focused.symlink_to(root/"tram/connectors/local/source.py")
            with self.assertRaisesRegex(ValueError,"nonregular"):
                select("child",(LOCAL_EMPTY_PACKET,),child,prior|child,root)

    def test_all_sixtyfour_qualifier_combinations_with_local_empty_stability(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_PRECISION as PRECISION
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX
        from recipes import LOCAL_EMPTY_STABILITY as LOCAL
        from recipes import PARQUET_PART_ADVISORY as PARQUET
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT
        from recipes import WS_CLEAN_EOF as WS

        quals = [S3, ES, WS, PRECISION, INFLUX, LOCAL]

        def mock_record(ev, packet):
            folder = ev / QUALIFIER[packet]["raw"]
            folder.mkdir()
            (folder / "ordinary.txt").write_text("synthetic test-only raw " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            ADAPTERS[packet]["module"]: SimpleNamespace(
                run=lambda *a, p=packet: mock_record(a[3], p),
                **{fn: lambda *a, p=packet: {"fixture": p}},
            )
            for packet, fn in zip(
                quals,
                (
                    "verify_s3_advisory",
                    "verify_es_lifecycle",
                    "verify_ws_clean_eof",
                    "verify_influx_precision",
                    "verify_influx_source_native_time",
                    "verify_local_empty_stability",
                ),
                strict=True,
            )
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as location,
            patch("ci.still_bound"),
            # Synthetic evidence roots model the ordinary shared interpreter.
            patch("ci.sys.prefix", str(Path(location).resolve() / "venv")),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(location)
            for flags in product((False, True), repeat=6):
                with self.subTest(flags=flags):
                    chosen = [p for p, flag in zip(quals, flags, strict=True) if flag]
                    active = [
                        p
                        for p in ADAPTERS
                        if p in {"N-LOCAL", "AUTH", "FRONTIER", SORT, PARQUET, *chosen}
                    ]
                    standard = route(active, "standard")
                    ordinary = [p for p in standard if p not in quals]
                    d = {
                        "active_adapters": active,
                        "standard_adapters": standard,
                        "delegated_adapters": ["AUTH", "FRONTIER"],
                        "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                    }
                    self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                    if chosen:
                        self.assertEqual(
                            standard_contract(d, ordinary, pending=True)["status"],
                            "standard-core-and-bootstrap; selected qualification substeps required "
                            "(Local stability includes scoped paired timings)"
                            if LOCAL in chosen
                            else "standard-core-and-bootstrap; selected untimed qualification substeps required",
                        )
                    else:
                        self.assertEqual(
                            standard_contract(d, ordinary)["status"],
                            "bootstrap-and-standard-only; all listed dedicated jobs required",
                        )
                    ev = root / str(flags)
                    ev.mkdir()
                    (ev / "ordinary.json").write_text("frozen test-only common evidence")
                    put(
                        ev / (CORE if chosen else COMPLETE),
                        {
                            **standard_contract(d, ordinary, pending=bool(chosen)),
                            "reports": report_hashes(ev, core=bool(chosen)),
                        },
                    )
                    if INFLUX in chosen and chosen[0] != INFLUX:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            qualification_profile(INFLUX, d, root, root, root, ev)
                    for packet in quals:
                        profile = qualification_profile(packet, d, root, root, root, ev)
                        if packet not in chosen:
                            self.assertIsNone(profile)
                            continue
                        self.assertEqual(profile, ADAPTERS[packet]["extras"])
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if "pip_check" in spec:
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(packet, d, root, root, root, ev, root)
                    verify_standard_completion(d, root, root, root, ev)
                    final = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(final["active_adapters"], standard)
                    self.assertEqual(
                        final.get("execution_order"), ordinary + chosen if chosen else None
                    )
                    for packet in chosen:
                        raw = ev / QUALIFIER[packet]["raw"] / "ordinary.txt"
                        saved = raw.read_bytes()
                        raw.write_text("tampered while mock summary unchanged")
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        raw.write_bytes(saved)
                    for packet in (WS, PRECISION, INFLUX, LOCAL):
                        if packet not in chosen:
                            continue
                        check = ev / QUALIFIER[packet]["pip_check"]
                        saved = check.read_bytes()
                        check.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(ValueError, "missing qualification artifact"):
                            verify_standard_completion(d, root, root, root, ev)
                        check.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)
                        marker = ev / QUALIFIER[packet]["marker"]
                        saved = marker.read_bytes()
                        marker.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            verify_standard_completion(d, root, root, root, ev)
                        marker.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)

    def test_all_sixtyfour_including_protobuf_local_identity_qualifier_combinations(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_PRECISION as PRECISION
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX
        from recipes import PARQUET_PART_ADVISORY as PARQUET
        from recipes import PROTOBUF_LOCAL_IDENTITY as PROTOBUF
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT
        from recipes import WS_CLEAN_EOF as WS

        quals = [S3, ES, WS, PRECISION, INFLUX, PROTOBUF]

        def mock_record(ev, packet):
            folder = ev / QUALIFIER[packet]["raw"]
            folder.mkdir()
            (folder / "ordinary.txt").write_text("synthetic test-only raw " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            ADAPTERS[packet]["module"]: SimpleNamespace(
                run=lambda *a, p=packet: mock_record(a[3], p),
                **{fn: lambda *a, p=packet: {"fixture": p}},
            )
            for packet, fn in zip(
                quals,
                (
                    "verify_s3_advisory",
                    "verify_es_lifecycle",
                    "verify_ws_clean_eof",
                    "verify_influx_precision",
                    "verify_influx_source_native_time",
                    "verify_protobuf_local_identity",
                ),
                strict=True,
            )
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as location,
            patch("ci.still_bound"),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(location)
            for flags in product((False, True), repeat=6):
                with self.subTest(flags=flags):
                    chosen = [p for p, flag in zip(quals, flags, strict=True) if flag]
                    active = [
                        p
                        for p in ADAPTERS
                        if p in {"N-LOCAL", "AUTH", "FRONTIER", SORT, PARQUET, *chosen}
                    ]
                    standard = route(active, "standard")
                    ordinary = [p for p in standard if p not in quals]
                    d = {
                        "active_adapters": active,
                        "standard_adapters": standard,
                        "delegated_adapters": ["AUTH", "FRONTIER"],
                        "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                    }
                    self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                    ev = root / str(flags)
                    ev.mkdir()
                    (ev / "ordinary.json").write_text("frozen test-only common evidence")
                    put(
                        ev / (CORE if chosen else COMPLETE),
                        {
                            **standard_contract(d, ordinary, pending=bool(chosen)),
                            "reports": report_hashes(ev, core=bool(chosen)),
                        },
                    )
                    if PROTOBUF in chosen and chosen[0] != PROTOBUF:
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            qualification_profile(PROTOBUF, d, root, root, root, ev)
                    for packet in quals:
                        profile = qualification_profile(packet, d, root, root, root, ev)
                        if packet not in chosen:
                            self.assertIsNone(profile)
                            continue
                        self.assertEqual(profile, ADAPTERS[packet]["extras"])
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if "pip_check" in spec:
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(packet, d, root, root, root, ev, root)
                    verify_standard_completion(d, root, root, root, ev)
                    final = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(final["active_adapters"], standard)
                    self.assertEqual(
                        final.get("execution_order"), ordinary + chosen if chosen else None
                    )
                    for packet in chosen:
                        raw = ev / QUALIFIER[packet]["raw"] / "ordinary.txt"
                        saved = raw.read_bytes()
                        raw.write_text("tampered while mock summary unchanged")
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        raw.write_bytes(saved)
                    for packet in (WS, PRECISION, INFLUX, PROTOBUF):
                        if packet not in chosen:
                            continue
                        check = ev / QUALIFIER[packet]["pip_check"]
                        saved = check.read_bytes()
                        check.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(ValueError, "missing qualification artifact"):
                            verify_standard_completion(d, root, root, root, ev)
                        check.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)
                        marker = ev / QUALIFIER[packet]["marker"]
                        saved = marker.read_bytes()
                        marker.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            verify_standard_completion(d, root, root, root, ev)
                        marker.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)

    def test_all_one_hundred_twenty_eight_qualifier_combinations_with_local_and_protobuf(self):
        from itertools import product
        from types import SimpleNamespace

        from ci import (
            COMPLETE,
            CORE,
            QUALIFIER,
            complete_qualification,
            put,
            qualification_profile,
            report_hashes,
            standard_contract,
            verify_standard_completion,
        )
        from recipes import (
            ADAPTERS,
            DEDICATED,
            extras,
            route,
        )
        from recipes import ES_LIFECYCLE as ES
        from recipes import INFLUX_PRECISION as PRECISION
        from recipes import INFLUX_SOURCE_NATIVE_TIME as INFLUX
        from recipes import LOCAL_EMPTY_STABILITY as LOCAL
        from recipes import PARQUET_PART_ADVISORY as PARQUET
        from recipes import PROTOBUF_LOCAL_IDENTITY as PROTOBUF
        from recipes import S3_ADVISORY as S3
        from recipes import SORT_POLICY as SORT
        from recipes import WS_CLEAN_EOF as WS

        quals = [S3, ES, WS, PRECISION, INFLUX, LOCAL, PROTOBUF]

        def mock_record(ev, packet):
            folder = ev / QUALIFIER[packet]["raw"]
            folder.mkdir()
            (folder / "ordinary.txt").write_text("synthetic test-only raw " + packet)
            (ev / ADAPTERS[packet]["receipt"]).write_text("test-only receipt " + packet)

        modules = {
            ADAPTERS[packet]["module"]: SimpleNamespace(
                run=lambda *a, p=packet: mock_record(a[3], p),
                **{fn: lambda *a, p=packet: {"fixture": p}},
            )
            for packet, fn in zip(
                quals,
                (
                    "verify_s3_advisory",
                    "verify_es_lifecycle",
                    "verify_ws_clean_eof",
                    "verify_influx_precision",
                    "verify_influx_source_native_time",
                    "verify_local_empty_stability",
                    "verify_protobuf_local_identity",
                ),
                strict=True,
            )
        }
        with (
            tempfile.TemporaryDirectory(dir=HERE) as location,
            patch("ci.still_bound"),
            # Synthetic evidence roots model the ordinary shared interpreter.
            patch("ci.sys.prefix", str(Path(location).resolve() / "venv")),
            patch("ci.importlib.import_module", side_effect=modules.__getitem__),
        ):
            root = Path(location)
            for flags in product((False, True), repeat=7):
                with self.subTest(flags=flags):
                    chosen = [p for p, flag in zip(quals, flags, strict=True) if flag]
                    active = [
                        p
                        for p in ADAPTERS
                        if p in {"N-LOCAL", "AUTH", "FRONTIER", SORT, PARQUET, *chosen}
                    ]
                    standard = route(active, "standard")
                    ordinary = [p for p in standard if p not in quals]
                    d = {
                        "active_adapters": active,
                        "standard_adapters": standard,
                        "delegated_adapters": ["AUTH", "FRONTIER"],
                        "delegated_jobs": {lane: route(active, lane) for lane in DEDICATED},
                    }
                    self.assertEqual(extras(active), "msgpack_ser,dev,manager,parquet")
                    if chosen:
                        self.assertEqual(
                            standard_contract(d, ordinary, pending=True)["status"],
                            "standard-core-and-bootstrap; selected qualification substeps required "
                            "(Local stability includes scoped paired timings)"
                            if LOCAL in chosen
                            else "standard-core-and-bootstrap; selected untimed qualification substeps required",
                        )
                    else:
                        self.assertEqual(
                            standard_contract(d, ordinary)["status"],
                            "bootstrap-and-standard-only; all listed dedicated jobs required",
                        )
                    ev = root / str(flags)
                    ev.mkdir()
                    (ev / "ordinary.json").write_text("frozen test-only common evidence")
                    put(
                        ev / (CORE if chosen else COMPLETE),
                        {
                            **standard_contract(d, ordinary, pending=bool(chosen)),
                            "reports": report_hashes(ev, core=bool(chosen)),
                        },
                    )
                    for packet in (INFLUX, LOCAL, PROTOBUF):
                        if packet in chosen and chosen[0] != packet:
                            with self.assertRaisesRegex(
                                ValueError, "missing completed qualification marker"
                            ):
                                qualification_profile(packet, d, root, root, root, ev)
                    for packet in quals:
                        if packet == PROTOBUF and LOCAL in chosen and PROTOBUF in chosen:
                            # Prior Local receipt must be present before Protobuf can even start.
                            local_marker = ev / QUALIFIER[LOCAL]["marker"]
                            prior_local = local_marker.read_bytes()
                            local_marker.unlink()
                            with self.assertRaisesRegex(ValueError, "missing completed qualification marker"):
                                qualification_profile(PROTOBUF, d, root, root, root, ev)
                            local_marker.write_bytes(prior_local)
                        profile = qualification_profile(packet, d, root, root, root, ev)
                        if packet not in chosen:
                            self.assertIsNone(profile)
                            continue
                        self.assertEqual(profile, ADAPTERS[packet]["extras"])
                        spec = QUALIFIER[packet]
                        (ev / spec["controls"]).write_text(f"Ran {spec['count']} tests\n\nOK\n")
                        if "pip_check" in spec:
                            (ev / spec["pip"]).write_text("test-only pip report")
                            (ev / spec["pip_check"]).write_text("test-only pip check")
                        complete_qualification(packet, d, root, root, root, ev, root)
                    verify_standard_completion(d, root, root, root, ev)
                    final = json.loads((ev / COMPLETE).read_text())
                    self.assertEqual(final["active_adapters"], standard)
                    self.assertEqual(
                        final.get("execution_order"), ordinary + chosen if chosen else None
                    )
                    for packet in chosen:
                        raw = ev / QUALIFIER[packet]["raw"] / "ordinary.txt"
                        saved = raw.read_bytes()
                        raw.write_text("tampered while mock summary unchanged")
                        with self.assertRaises(ValueError):
                            verify_standard_completion(d, root, root, root, ev)
                        raw.write_bytes(saved)
                    for packet in (WS, PRECISION, INFLUX, LOCAL, PROTOBUF):
                        if packet not in chosen:
                            continue
                        check = ev / QUALIFIER[packet]["pip_check"]
                        saved = check.read_bytes()
                        check.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(ValueError, "missing qualification artifact"):
                            verify_standard_completion(d, root, root, root, ev)
                        check.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)
                        marker = ev / QUALIFIER[packet]["marker"]
                        saved = marker.read_bytes()
                        marker.unlink()
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        with self.assertRaisesRegex(
                            ValueError, "missing completed qualification marker"
                        ):
                            verify_standard_completion(d, root, root, root, ev)
                        marker.write_bytes(saved)
                        (ev / COMPLETE).write_text(
                            json.dumps({**final, "reports": report_hashes(ev, final=True)})
                        )
                        verify_standard_completion(d, root, root, root, ev)

    def test_influx_source_native_time_workflow_is_separate_and_final(self):
        import yaml

        workflow = yaml.load(
            (Path(__file__).resolve().parents[3] / ".github/workflows/perf-v143.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        self.assertEqual(set(workflow["jobs"]), {"run", "auth-postgres", "frontier-linux"})
        steps = workflow["jobs"]["run"]["steps"]
        idx = next(
            i
            for i, step in enumerate(steps)
            if "ci.py influx-source-native-time-profile" in step.get("run", "")
        )
        self.assertIn("ci.py influx-profile", steps[idx - 1]["run"])
        self.assertIn("ci.py ws-profile", steps[idx - 2]["run"])
        self.assertIn("ci.py es-profile", steps[idx - 3]["run"])
        self.assertIn("ci.py s3-profile", steps[idx - 4]["run"])
        for previous in steps[idx - 4 : idx]:
            self.assertNotIn("ci.py verify-standard", previous["run"])
        run = steps[idx]["run"]
        for token in (
            "set -euo pipefail",
            "dev,influxdb)",
            "none) ;;",
            'influx-source-native-time-venv"',
            'influx-source-native-time-pkg"',
            "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2",
            "influxdb-client==1.50.0",
            "influx-source-native-time-pip.json",
            "influx-source-native-time-pip-check.log",
            "test_influx_source_native_time_adapter.py -v",
            "ci.py influx-source-native-time-run",
        ):
            self.assertIn(token, run)
        self.assertNotIn("GITHUB_PATH", run)
        self.assertNotIn("influxdb", steps[idx - 7]["run"])
        self.assertNotIn("ci.py verify-standard", run)
        local_run = steps[idx + 1]["run"]
        for token in ("set -euo pipefail", "none) ;;", "shared-standard)",
                      "ci.py local-empty-stability-profile",
                      'venv/bin/python" -m pip check',
                      "test_local_empty_stability_adapter.py -v",
                      "ci.py local-empty-stability-run"):
            self.assertIn(token, local_run)
        self.assertNotIn("pip install", local_run)
        self.assertNotIn("python -m venv", local_run)
        self.assertNotIn("GITHUB_PATH", local_run)
        self.assertNotIn("ci.py verify-standard", local_run)
        protobuf = steps[idx + 2]["run"]
        self.assertIn("ci.py protobuf-local-identity-profile", protobuf)
        self.assertTrue(protobuf.rstrip().endswith("ci.py verify-standard"))
        self.assertEqual(steps[idx + 3]["if"], "always()")
        for lane in ("auth-postgres", "frontier-linux"):
            self.assertNotIn("influx-source-native-time", str(workflow["jobs"][lane]))
            self.assertNotIn("local-empty-stability", str(workflow["jobs"][lane]))

    def test_protobuf_local_identity_exact_recipe_and_last_workflow(self):
        import yaml
        from recipes import (
            ADAPTERS,
            H_FILES,
            LOCAL_EMPTY_HARNESS,
            LOCAL_EMPTY_PACKET,
            LOCAL_EMPTY_PRODUCT,
            PROTOBUF_LOCAL_HARNESS,
            PROTOBUF_LOCAL_PRODUCT,
            extras,
            route,
            select,
        )
        from recipes import LOCAL_EMPTY_STABILITY as LOCAL
        from recipes import PROTOBUF_LOCAL_IDENTITY as PROTOBUF
        from recipes import PROTOBUF_LOCAL_PACKET as PACKET

        branch = "perf/v1.14.3-protobuf-local-schema-identity"
        self.e["pull_request"]["head"]["ref"] = branch
        self.assertEqual(self.go()["packets"], [PACKET])
        self.assertEqual(PACKET, "CODEC-CONTRACT.protobuf-serializer")
        allfiles = PROTOBUF_LOCAL_PRODUCT | PROTOBUF_LOCAL_HARNESS
        old = list(ADAPTERS)[:-1]
        self.assertEqual(old[-1], LOCAL)
        prior = H_FILES | set().union(*(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in old))
        combined = prior | allfiles
        self.assertEqual(len(allfiles), 13)
        with tempfile.TemporaryDirectory(dir=HERE) as location:
            root = Path(location)
            for path in combined:
                f = root / path
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("test-only scope")
            self.assertEqual(select("parent", (), (), prior, root), old)
            self.assertEqual(select("child", (PACKET,), allfiles, combined, root), [PROTOBUF])
            active = select("parent", (), (), combined, root)
            self.assertEqual(active, old + [PROTOBUF])
            self.assertEqual(route(active, "standard"), route(old, "standard") + [PROTOBUF])
            self.assertEqual(extras(active), extras(old))
            self.assertEqual(route(active, "auth-postgres"), route(old, "auth-postgres"))
            self.assertEqual(route(active, "frontier-linux"), route(old, "frontier-linux"))
            for path in allfiles:
                with self.assertRaises(ValueError):
                    select("child", (PACKET,), allfiles - {path}, combined, root)
            with self.assertRaises(ValueError):
                select("child", (PACKET,), allfiles | {"unowned.py"}, combined, root)
            # Inverse admission: each lane must reject even a legitimate other lane's product path.
            for wrong in LOCAL_EMPTY_PRODUCT:
                with self.assertRaises(ValueError):
                    select("child", (PACKET,), allfiles | {wrong}, combined, root)
            for wrong in PROTOBUF_LOCAL_PRODUCT:
                with self.assertRaises(ValueError):
                    select("child", (LOCAL_EMPTY_PACKET,), LOCAL_EMPTY_PRODUCT | LOCAL_EMPTY_HARNESS | {wrong}, combined, root)
            # The same parent cannot accept an incomplete scoped qualifier or omit its unique activation.
            for omitted in (PROTOBUF_LOCAL_PRODUCT | LOCAL_EMPTY_PRODUCT):
                with self.assertRaises(ValueError):
                    select("parent", (), (), combined - {omitted}, root)
        self.assertEqual(extras([PROTOBUF]), "msgpack_ser")
        self.assertEqual(ADAPTERS[PROTOBUF]["extras"], "dev,protobuf_ser")
        workflow = yaml.load(
            (Path(__file__).resolve().parents[3] / ".github/workflows/perf-v143.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        steps = workflow["jobs"]["run"]["steps"]
        idx = next(
            i
            for i, step in enumerate(steps)
            if "ci.py protobuf-local-identity-profile" in step.get("run", "")
        )
        run = steps[idx]["run"]
        self.assertIn("ci.py local-empty-stability-profile", steps[idx - 1]["run"])
        self.assertIn("ci.py influx-source-native-time-profile", steps[idx - 2]["run"])
        self.assertNotIn("python -m venv", steps[idx - 1]["run"])
        self.assertNotIn("pip install", steps[idx - 1]["run"])
        self.assertNotIn("verify-standard", steps[idx - 1]["run"])
        for token in (
            "dev,protobuf_ser)",
            "protobuf==6.33.6",
            "grpcio-tools==1.81.2",
            "grpcio==1.86.1",
            "orjson==3.13.0",
            "PyYAML==6.0.5",
            "protobuf-local-identity-pip.json",
            "protobuf-local-identity-pip-check.log",
            "protobuf-local-identity-venv",
            "test_protobuf_local_identity_adapter.py -v",
            "ci.py protobuf-local-identity-run",
        ):
            self.assertIn(token, run)
        self.assertNotIn("GITHUB_PATH", run)
        self.assertTrue(run.rstrip().endswith("ci.py verify-standard"))
        self.assertEqual(steps[idx + 1]["if"], "always()")
        for lane in ("auth-postgres", "frontier-linux"):
            self.assertNotIn("protobuf-local-identity", str(workflow["jobs"][lane]))


    def test_protobuf_keeps_frozen_local_cumulative_correction_and_mocked_scope(self):
        """Data-only selector: no reviewed unrelated fixture bytes are read."""
        from guard import LOCAL_PROVENANCE_CORRECTION_FILES as correction_paths
        from guard import LOCAL_PROVENANCE_CORRECTION_KIND as correction_kind
        from guard import (
            MOCKED_FIXTURE,
            MOCKED_MAINTENANCE_WORK,
            digest,
        )
        from recipes import (
            ADAPTERS,
            DRAWER_FIXTURE,
            H_FILES,
            MOCKED_MAINTENANCE_FILES,
            PROTOBUF_LOCAL_HARNESS,
            PROTOBUF_LOCAL_PRODUCT,
            QUALIFICATIONS,
            extras,
            route,
            select,
        )
        from recipes import LOCAL_PROVENANCE_CUMULATIVE_ADAPTERS as correction_census
        from recipes import PROTOBUF_LOCAL_IDENTITY as PROTOBUF
        from recipes import PROTOBUF_LOCAL_PACKET as PACKET

        self.assertEqual(len(correction_census), 14)
        self.assertNotIn(PROTOBUF, correction_census)
        self.assertEqual(list(ADAPTERS), list(correction_census) + [PROTOBUF])
        common = set(H_FILES) | {DRAWER_FIXTURE} | set(MOCKED_MAINTENANCE_FILES) | set(correction_paths)
        cumulative = common | set().union(
            *(ADAPTERS[p]["required"] | ADAPTERS[p]["files"] for p in correction_census)
        )
        child = PROTOBUF_LOCAL_PRODUCT | PROTOBUF_LOCAL_HARNESS
        future = cumulative | child
        # Deliberately synthetic marker bytes, and a data-only hash expectation.
        # The real maintenance fixture is not opened, copied, changed or executed.
        synthetic = b"synthetic data-only route marker\n"
        with (
            tempfile.TemporaryDirectory(dir=HERE) as tmp,
            patch("recipes.MOCKED_FIXTURE_NEW_SHA", digest(synthetic)),
        ):
            root = Path(tmp)
            for path in future:
                f = root / path
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(synthetic if path == MOCKED_FIXTURE else b"synthetic metadata-only\n")
            self.assertEqual(select(correction_kind, (), correction_paths, cumulative, root),
                             list(correction_census))
            self.assertEqual(select("parent", (), (), cumulative, root), list(correction_census))
            self.assertEqual(select("parent", (), (), future, root), list(correction_census) + [PROTOBUF])
            self.assertEqual(select("child", (PACKET,), child, future, root), [PROTOBUF])
            self.assertEqual(select("child", MOCKED_MAINTENANCE_WORK, MOCKED_MAINTENANCE_FILES, future, root), [])
            with self.assertRaisesRegex(ValueError, "cumulative census"):
                select(correction_kind, (), correction_paths, future, root)
            with self.assertRaisesRegex(ValueError, "mixed"):
                select(correction_kind, (PACKET,), correction_paths, future, root)
            with self.assertRaisesRegex(ValueError, "diff must be exact"):
                select("child", MOCKED_MAINTENANCE_WORK, MOCKED_MAINTENANCE_FILES | child, future, root)
            with self.assertRaisesRegex(ValueError, "diff must be exact"):
                select(correction_kind, (), correction_paths | PROTOBUF_LOCAL_PRODUCT, future, root)
            active = select("parent", (), (), future, root)
            self.assertEqual(extras(active), extras(list(correction_census)))
            self.assertEqual(route(active, "auth-postgres"), ["AUTH"])
            self.assertEqual(route(active, "frontier-linux"), ["FRONTIER"])
            self.assertEqual([p for p in route(active, "standard") if p in QUALIFICATIONS],
                             ["S3-ADVISORY", "LIFE-SRC.elasticsearch-source", "WS-CLEAN-EOF",
                              "INFLUX-PRECISION", "INFLUX-SOURCE-NATIVE-TIME",
                              "LOCAL-EMPTY-STABILITY", PROTOBUF])


    def test_final_smoke_path_only_exact_normal_parent(self):
        """Synthetic Git objects and event metadata, never execute a workflow."""
        from copy import deepcopy

        from guard import LOCAL_PROVENANCE_CORRECTION_KIND, digest
        from recipes import FINAL_SMOKE_PATH, H_FILES, select

        path = FINAL_SMOKE_PATH
        self.assertNotIn(path, H_FILES)
        old_bytes = b"synthetic old workflow metadata\n"
        new_bytes = b"synthetic new workflow metadata\n"
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            root = Path(tmp)
            git(root, "init", "--quiet")

            def obj(args, data):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args],
                    input=data,
                    env={
                        **os.environ,
                        "GIT_AUTHOR_NAME": "Synthetic",
                        "GIT_COMMITTER_NAME": "Synthetic",
                        "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                        "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
                    },
                ).decode().strip()

            def tree(data, mode="100644"):
                blob = obj(["hash-object", "-w", "--stdin"], data)
                inner = obj(["mktree"], f"{mode} blob {blob}\tram-kind-smoke.yml\n".encode())
                middle = obj(["mktree"], f"040000 tree {inner}\tworkflows\n".encode())
                return obj(["mktree"], f"040000 tree {middle}\t.github\n".encode()), blob

            def commit(tree_oid, *parents):
                args = ["commit-tree", tree_oid]
                for parent in parents:
                    args.extend(["-p", parent])
                return obj(args, b"Synthetic data-only context\n")

            old_tree, old_blob = tree(old_bytes)
            new_tree, new_blob = tree(new_bytes)
            bad_tree, _ = tree(new_bytes + b"altered")
            executable, _ = tree(new_bytes, "100755")
            link, _ = tree(b"inert-local-reference", "120000")
            release = commit(old_tree)
            base = commit(old_tree, release)

            def context(base_sha=base, head_tree=new_tree, merged_tree=new_tree):
                head = commit(head_tree, base_sha)
                merge = commit(merged_tree, base_sha, head)
                git(root, "checkout", "--quiet", "--detach", merge)
                event = {
                    "action": "synchronize",
                    "number": 161,
                    "pull_request": {
                        "base": {"repo": {"full_name": R}, "ref": "main", "sha": base_sha},
                        "head": {"repo": {"full_name": R}, "ref": PARENT, "sha": head},
                    },
                }
                env = {"event": "pull_request", "repo": R, "ref": "refs/pull/161/merge", "sha": merge}
                record = checkout(root, classify(event, env), merge, release)
                return event, env, record

            paths = {path}
            with (
                patch("recipes.PIN", release),
                patch("recipes.FINAL_SMOKE_OLD_BLOB", old_blob),
                patch("recipes.FINAL_SMOKE_NEW_BLOB", new_blob),
                patch("recipes.FINAL_SMOKE_NEW_SHA", digest(new_bytes)),
            ):
                actual = context()
                event, env, record = actual
                self.assertEqual(select("parent", (), (), (), root), [])
                self.assertNotIn("reviewed_final_smoke", record)
                self.assertEqual(select("parent", (), paths, paths, root, event_context=actual), [])
                self.assertEqual(
                    record["reviewed_final_smoke"],
                    {
                        "path": path,
                        "entries": {
                            role: {"commit": rev, "mode": "100644", "blob": blob}
                            for role, rev, blob in (
                                ("release", release, old_blob),
                                ("base", base, old_blob),
                                ("head", record["head"], new_blob),
                                ("merge", record["merge"], new_blob),
                            )
                        },
                        "working_sha256": digest(new_bytes),
                    },
                )

                for kind, packets, changed, cumulative in (
                    ("parent", (), paths, set()),
                    ("parent", (), set(), paths),
                    ("parent", ("H",), paths, paths),
                    ("child", ("H",), paths, paths),
                    (LOCAL_PROVENANCE_CORRECTION_KIND, (), set(), paths),
                    (LOCAL_PROVENANCE_CORRECTION_KIND, (), paths, paths),
                ):
                    with self.subTest(kind=kind, packets=packets, changed=changed):
                        with self.assertRaisesRegex(ValueError, "final smoke"):
                            select(kind, packets, changed, cumulative, root, event_context=actual)
                with self.assertRaisesRegex(ValueError, "final smoke"):
                    select("parent", (), paths, paths, root)
                extra = paths | {".github/workflows/unreviewed.yml"}
                with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                    select("parent", (), extra, extra, root, event_context=actual)

                wrong_pr, wrong_env, wrong_record = deepcopy(actual)
                wrong_pr["number"], wrong_env["ref"] = 160, "refs/pull/160/merge"
                with self.assertRaisesRegex(ValueError, "normal parent context"):
                    select("parent", (), paths, paths, root,
                           event_context=(wrong_pr, wrong_env, wrong_record))
                for part, key, value in (
                    ("base", "ref", PARENT),
                    ("head", "ref", "perf/v1.14.3-harness"),
                    ("head", "repo", {"full_name": "other/trishul-ram"}),
                ):
                    changed_event, changed_env, changed_record = deepcopy(actual)
                    changed_event["pull_request"][part][key] = value
                    with self.subTest(part=part, key=key), self.assertRaises(ValueError):
                        select("parent", (), paths, paths, root,
                               event_context=(changed_event, changed_env, changed_record))
                with self.assertRaisesRegex(ValueError, "normal parent context"):
                    select("parent", (), paths, paths, root,
                           event_context=(event, env, dict(record, event_mode=LOCAL_PROVENANCE_CORRECTION_KIND)))

                for bad_base, bad_head, bad_merge, role in (
                    (commit(bad_tree, release), new_tree, new_tree, "base"),
                    (commit(executable, release), new_tree, new_tree, "base"),
                    (base, bad_tree, new_tree, "head"),
                    (base, executable, new_tree, "head"),
                    (base, link, new_tree, "head"),
                    (base, new_tree, bad_tree, "merge"),
                    (base, new_tree, executable, "merge"),
                    (base, new_tree, link, "merge"),
                ):
                    with self.subTest(role=role, head=bad_head, merge=bad_merge):
                        with self.assertRaisesRegex(ValueError, f"{role} blob or mode"):
                            select("parent", (), paths, paths, root,
                                   event_context=context(bad_base, bad_head, bad_merge))

                actual = context()
                with patch("recipes.FINAL_SMOKE_OLD_BLOB", new_blob):
                    with self.assertRaisesRegex(ValueError, "release blob or mode"):
                        select("parent", (), paths, paths, root, event_context=actual)
                working = root / path
                working.write_bytes(new_bytes + b"dirty")
                with self.assertRaisesRegex(ValueError, "working file"):
                    select("parent", (), paths, paths, root, event_context=actual)
                working.unlink()
                working.symlink_to("inert-local-reference")
                with self.assertRaisesRegex(ValueError, "working file"):
                    select("parent", (), paths, paths, root, event_context=actual)


    def test_local_readback_in_exact_later_protobuf_environment(self):
        """Actual minimal Python venvs, exact routing/receipt code, inert raw stand-in."""
        import ast
        import hashlib
        import textwrap
        import venv

        from guard import PIN
        from recipes import (
            ADAPTERS,
            LOCAL_EMPTY_STABILITY,
            extras,
            route,
        )

        reviewed = Path(__file__).resolve().parent
        local_ast = ast.parse((reviewed / "local_empty_stability_gate.py").read_bytes())
        local_defs = {n.name: n for n in local_ast.body if isinstance(n, ast.FunctionDef)}
        # Reuse the unmodified real prefix check and real outer receipt verifier.
        # Everything after the prefix inside verify_raw is inert synthetic data;
        # no actual evidence, package installation, workload or plugin is run.
        prefix = ast.unparse(ast.Module(body=local_defs["shared_environment"].body[1:3], type_ignores=[]))
        self.assertIn("Local proof not in shared ordinary venv", prefix)
        outer = ast.unparse(local_defs["verify_local_empty_stability"])
        with tempfile.TemporaryDirectory(dir=HERE) as directory:
            temp = Path(directory).resolve()
            runner = temp / "runner"
            tmp = runner / "perf-v143"
            ev = tmp / "evidence"
            raw = ev / "local-empty-stability"
            root = temp / "candidate"
            here = root / "scripts" / "perf" / "v143"
            for path in (raw, here, tmp / "baseline", tmp / "anchor"):
                path.mkdir(parents=True)
            shared = tmp / "venv"
            optional = tmp / "protobuf-local-identity-venv"
            for folder in (shared, optional):
                venv.EnvBuilder(with_pip=False, symlinks=True).create(folder)
            shared_python = shared / "bin" / "python"
            optional_python = optional / "bin" / "python"

            inert_module = (
                "import hashlib, json, sys\nfrom pathlib import Path\n"
                "RECEIPT = 'local-empty-stability-complete.json'\n"
                "LOCAL_EMPTY_SCOPE = 'synthetic-routing-only'\n"
                "def need(value, message):\n"
                "    if not value: raise ValueError(message)\n"
                "def read(path): return Path(path).read_bytes()\n"
                "def load(path): return json.loads(read(path))\n"
                "def digest(data): return hashlib.sha256(data).hexdigest()\n"
                "def verify_raw(ev, d, baseline, candidate, anchor):\n"
                + textwrap.indent(prefix, "    ") + "\n"
                "    return {'timing': {'gates': {'synthetic': True}}, 'cli_rows': 1,\n"
                "            'raw_sha256': digest(read(ev/'local-empty-stability'/'inert.json'))}\n"
                + outer + "\n"
            )
            (here / "local_empty_stability_gate.py").write_text(inert_module)
            (here / "case_local_empty_stability.py").write_text(
                "from local_empty_stability_gate import verify_local_empty_stability\n"
            )
            fixture = raw / "inert.json"
            original = b'{"synthetic":true}\n'
            fixture.write_bytes(original)
            receipt = ev / "local-empty-stability-complete.json"
            expected_raw = {"timing": {"gates": {"synthetic": True}}, "cli_rows": 1,
                            "raw_sha256": hashlib.sha256(original).hexdigest()}
            receipt.write_text(json.dumps(expected_raw))
            (ev / "local-empty-stability-controls.log").write_text("Ran 19 tests\nOK\n")
            (ev / "local-empty-stability-shared-provenance.json").write_text("{}\n")
            (ev / "local-empty-stability-pip-check.log").write_text("inert metadata only\n")

            active = list(ADAPTERS)
            standard = route(active, "standard")
            d = {
                "mode": "parent", "pr": 161, "registered_work": [], "baseline": PIN,
                "active_adapters": active, "standard_adapters": standard,
                "dependency_extras": extras(active),
                "standard_local_empty_stability_extras": "shared-standard",
                "standard_protobuf_local_identity_extras": "dev,protobuf_ser",
            }
            d_file = temp / "driver-context.json"
            prepared = ev / "context.json"
            for path in (d_file, prepared):
                path.write_text(json.dumps(d))

            # Only these exact generic definitions are compiled in the minimal
            # Python subprocess; no ci.py entrypoint or unrelated gate imports.
            driver = temp / "driver.py"
            driver.write_text(textwrap.dedent("""
                import ast, importlib, json, os, subprocess, sys
                from pathlib import Path
                reviewed = Path(os.environ["TEST_REVIEWED_HARNESS"])
                root = Path(os.environ["GITHUB_WORKSPACE"])
                tmp = Path(os.environ["TEST_BOUND_RUNNER"]) / "perf-v143"
                ev = tmp / "evidence"
                here = root / "scripts" / "perf" / "v143"
                sys.path[:0] = [str(here), str(reviewed)]
                import guard, recipes
                d = json.loads(Path(os.environ["TEST_CONTEXT"]).read_text())
                ns = {**vars(guard), **vars(recipes), "HERE": here,
                      "importlib": importlib, "sys": sys, "os": os,
                      "subprocess": subprocess, "json": json, "Path": Path}
                module = ast.parse((reviewed / "ci.py").read_bytes())
                functions = {"lane_scope", "qualifiers", "qualification_controls_ok",
                             "local_qualification_gate", "qualification_gate",
                             "qualification_artifacts", "qualification_record",
                             "completed_qualification"}
                nodes = [n for n in module.body
                         if (isinstance(n, ast.FunctionDef) and n.name in functions)
                         or (isinstance(n, ast.Assign) and any(
                               isinstance(t, ast.Name) and t.id == "QUALIFIER" for t in n.targets))]
                exec(compile(ast.Module(body=nodes, type_ignores=[]), str(reviewed / "ci.py"), "exec"), ns)
                action = os.environ["TEST_ACTION"]
                args = (recipes.LOCAL_EMPTY_STABILITY, d, tmp / "baseline", root, tmp / "anchor", ev)
                if action == "scope":
                    result = ns["lane_scope"](d, "standard")
                elif action == "old-direct":
                    from local_empty_stability_gate import verify_local_empty_stability
                    result = verify_local_empty_stability(ev, d, tmp/"baseline", root, tmp/"anchor")
                else:
                    result = ns[action](*args)
                print(json.dumps(result, sort_keys=True, allow_nan=False))
            """))
            env = {
                **os.environ, "GITHUB_WORKSPACE": str(root), "RUNNER_TEMP": str(runner),
                "TEST_REVIEWED_HARNESS": str(reviewed), "TEST_CONTEXT": str(d_file),
                "TEST_BOUND_RUNNER": str(runner),
            }

            def run(python, action, command="protobuf-local-identity-run", overrides=None):
                return subprocess.run(
                    [str(python), "-I", "-B", str(driver), command],
                    env={**env, "TEST_ACTION": action, **(overrides or {})},
                    text=True, capture_output=True, timeout=30,
                )

            def success(python, action):
                result = run(python, action)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            def reject(python, action, reason, **kwargs):
                result = run(python, action, **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)

            (ev / "job-scope.json").write_text(json.dumps(success(shared_python, "scope")))
            direct = success(shared_python, "qualification_record")
            self.assertEqual(direct["gate"], success(shared_python, "old-direct"))
            marker = ev / "standard-local-empty-stability-qualification.json"
            marker.write_text(json.dumps(direct))
            reject(optional_python, "old-direct", "Local proof not in shared ordinary venv")
            self.assertEqual(direct, success(optional_python, "completed_qualification"))
            self.assertEqual(direct, success(shared_python, "completed_qualification"))
            reject(sys.executable, "completed_qualification", "exact later Protobuf interpreter")
            reject(optional_python, "completed_qualification", "exact later Protobuf interpreter",
                   command="verify-standard")
            reject(optional_python, "completed_qualification", "runner/source paths",
                   overrides={"RUNNER_TEMP": str(temp / "wrong")})

            for wrong in (dict(d, pr=162), dict(d, mode="child"), dict(d, event_mode="cumulative-correction"),
                          dict(d, standard_adapters=[LOCAL_EMPTY_STABILITY])):
                d_file.write_text(json.dumps(wrong))
                reject(optional_python, "completed_qualification", "selected cumulative later Protobuf context")
            d_file.write_text(json.dumps(d))
            prepared.write_text("{}")
            reject(optional_python, "completed_qualification", "prepared runner context drift")
            prepared.write_text(json.dumps(d))

            saved = shared_python.with_name("python.saved")
            shared_python.rename(saved)
            try:
                reject(optional_python, "completed_qualification", "missing bound shared Local verification interpreter")
            finally:
                saved.rename(shared_python)
            receipt.write_text("{}")
            reject(optional_python, "completed_qualification", "receipt disagrees with independent raw gate")
            receipt.write_text(json.dumps(expected_raw))
            fixture.write_bytes(original + b"changed")
            reject(optional_python, "completed_qualification", "receipt disagrees with independent raw gate")
            fixture.write_bytes(original)
            marker.write_text("{}")
            reject(optional_python, "completed_qualification", "missing or stale actual Local")
            marker.write_text(json.dumps(direct))
            self.assertEqual(direct, success(optional_python, "completed_qualification"))


    def test_final_candidate_version_exact_normal_parent_metadata_group(self):
        """Actual reviewed metadata bytes in synthetic Git objects, no product execution."""
        from copy import deepcopy

        from guard import LOCAL_PROVENANCE_CORRECTION_KIND, digest
        from recipes import (
            FINAL_SMOKE_NEW_BLOB,
            FINAL_SMOKE_OLD_BLOB,
            FINAL_SMOKE_PATH,
            FINAL_VERSION_FILES,
            H_FILES,
            revalidate_parent_selection,
            select,
        )

        source = Path(__file__).resolve().parents[3]
        paths = set(FINAL_VERSION_FILES) | {FINAL_SMOKE_PATH}
        self.assertEqual(len(FINAL_VERSION_FILES), 9)
        self.assertFalse(paths & H_FILES)
        with tempfile.TemporaryDirectory(dir=HERE) as loc:
            root = Path(loc)
            git(root, "init", "--quiet")

            def obj(args, data):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], input=data,
                    env={**os.environ, "GIT_AUTHOR_NAME": "Synthetic",
                         "GIT_COMMITTER_NAME": "Synthetic",
                         "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                         "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"},
                ).decode().strip()

            old, new = {}, {}
            for path in paths:
                old_data = subprocess.check_output(["git", "-C", str(source), "show", PIN+":"+path])
                new_data = (source / path).read_bytes()
                old[path] = ("100644", obj(["hash-object", "-w", "--stdin"], old_data))
                new[path] = ("100644", obj(["hash-object", "-w", "--stdin"], new_data))
                if path == FINAL_SMOKE_PATH:
                    self.assertEqual(old[path][1], FINAL_SMOKE_OLD_BLOB)
                    self.assertEqual(new[path][1], FINAL_SMOKE_NEW_BLOB)
                else:
                    self.assertEqual((old[path][1], new[path][1], digest(new_data)), FINAL_VERSION_FILES[path])

            def tree(entries):
                git(root, "read-tree", "--empty")
                for path, (mode, blob) in sorted(entries.items()):
                    git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
                return git(root, "write-tree")

            def commit(tree_oid, *parents):
                args = ["commit-tree", tree_oid]
                for parent in parents:
                    args.extend(["-p", parent])
                return obj(args, b"Synthetic metadata only" + bytes([10]))

            old_tree, new_tree = tree(old), tree(new)
            release = commit(old_tree)
            base = commit(old_tree, release)

            def context(base_sha=base, head_tree=new_tree, merge_tree=new_tree):
                head = commit(head_tree, base_sha)
                merge = commit(merge_tree, base_sha, head)
                git(root, "checkout", "--quiet", "--force", "--detach", merge)
                event = {"action": "synchronize", "number": 161, "pull_request": {
                    "base": {"repo": {"full_name": R}, "ref": "main", "sha": base_sha},
                    "head": {"repo": {"full_name": R}, "ref": PARENT, "sha": head},
                }}
                env = {"event": "pull_request", "repo": R, "ref": "refs/pull/161/merge", "sha": merge}
                return event, env, checkout(root, classify(event, env), merge, release)

            with patch("recipes.PIN", release):
                actual = context()
                self.assertEqual(select("parent", (), paths, paths, root, event_context=actual), [])
                receipt = actual[2]["reviewed_final_version"]
                self.assertEqual((receipt["candidate"], receipt["benchmark_baseline"]), ("1.14.3", "1.14.2"))
                self.assertEqual(set(receipt["files"]), set(FINAL_VERSION_FILES))
                for path, (old_blob, new_blob, expected_sha) in FINAL_VERSION_FILES.items():
                    self.assertEqual(receipt["files"][path], {
                        "entries": {role: {"commit": rev, "mode": "100644", "blob": blob}
                                    for role, rev, blob in (
                                        ("release", release, old_blob), ("base", base, old_blob),
                                        ("head", actual[2]["head"], new_blob),
                                        ("merge", actual[2]["merge"], new_blob),
                                    )},
                        "working_sha256": expected_sha,
                    })
                # Use a real annotated tag object in this disposable synthetic
                # Git fixture; actual checkout/pin/classify/select all run.
                payload = (
                    f"object {release}\ntype commit\ntag v1.14.2\n"
                    "tagger Synthetic <synthetic@example.invalid> 1700000000 +0000\n\n"
                    "Synthetic metadata-only tag\n"
                ).encode()
                synthetic_tag = obj(["mktag"], payload)
                git(root, "update-ref", "refs/tags/v1.14.2", synthetic_tag)
                prepared = {
                    **deepcopy(actual[2]), "pr": 161, "run": "synthetic-readback", "attempt": "1",
                    "workflow": ".github/workflows/perf-v143.yml", "registered_work": [],
                    "release_pin": release, "release_tree": old_tree, "active_adapters": [],
                    "changed_paths": git(root, "diff", "--name-only", "--no-renames", base,
                                         actual[2]["merge"]).splitlines(),
                }
                with tempfile.TemporaryDirectory(dir=HERE) as event_dir:
                    event_path = Path(event_dir) / "event.json"
                    event_path.write_text(json.dumps(actual[0]))
                    actual_env = {
                        **os.environ, "GITHUB_WORKSPACE": str(root),
                        "GITHUB_EVENT_PATH": str(event_path), "GITHUB_EVENT_NAME": "pull_request",
                        "GITHUB_REPOSITORY": R, "GITHUB_REF": "refs/pull/161/merge",
                        "GITHUB_SHA": actual[2]["merge"], "GITHUB_RUN_ID": "synthetic-readback",
                        "GITHUB_RUN_ATTEMPT": "1",
                    }
                    with (
                        patch("guard.PIN", release), patch("guard.TREE", old_tree),
                        patch("guard.TAGOBJ", synthetic_tag), patch("recipes.TREE", old_tree),
                        patch.dict(os.environ, actual_env, clear=True),
                    ):
                        saved = deepcopy(prepared)
                        self.assertEqual(revalidate_parent_selection(root, prepared), [])
                        self.assertEqual(prepared, saved, "readback must not alter prepared evidence")
                        for key, value, reason in (
                            ("pr", 162, "event/run/role drift"),
                            ("run", "wrong", "event/run/role drift"),
                            ("attempt", "2", "event/run/role drift"),
                            ("event_mode", LOCAL_PROVENANCE_CORRECTION_KIND, "event/run/role drift"),
                            ("base", "0" * 40, "source refs/tree drift"),
                            ("head", "0" * 40, "source refs/tree drift"),
                            ("candidate_tree", "0" * 40, "source refs/tree drift"),
                            ("changed_paths", [], "path census drift"),
                            ("active_adapters", ["N-LOCAL"], "adapter census drift"),
                        ):
                            with self.subTest(key=key), self.assertRaisesRegex(ValueError, reason):
                                revalidate_parent_selection(root, dict(prepared, **{key: value}))
                        for key in ("reviewed_final_smoke", "reviewed_final_version"):
                            for tampered in (None, {}):
                                broken = deepcopy(prepared)
                                if tampered is None:
                                    broken.pop(key)
                                else:
                                    broken[key] = tampered
                                with self.subTest(key=key, tampered=tampered), self.assertRaisesRegex(ValueError, "receipt drift"):
                                    revalidate_parent_selection(root, broken)
                        broken = deepcopy(prepared)
                        broken["reviewed_final_version"]["files"]["pyproject.toml"]["working_sha256"] = "0" * 64
                        with self.assertRaisesRegex(ValueError, "receipt drift"):
                            revalidate_parent_selection(root, broken)
                        missing_env = {k: v for k, v in actual_env.items() if k != "GITHUB_EVENT_PATH"}
                        with patch.dict(os.environ, missing_env, clear=True), self.assertRaisesRegex(ValueError, "missing actual final parent"):
                            revalidate_parent_selection(root, prepared)
                        with patch.dict(os.environ, {"GITHUB_WORKSPACE": event_dir}), self.assertRaisesRegex(ValueError, "clean actual workspace"):
                            revalidate_parent_selection(root, prepared)
                        event_path.write_text(json.dumps(dict(actual[0], number=160)))
                        with patch.dict(os.environ, {"GITHUB_REF": "refs/pull/160/merge"}), self.assertRaisesRegex(ValueError, "event/run/role drift"):
                            revalidate_parent_selection(root, prepared)
                        event_path.write_text(json.dumps(actual[0]))
                        self.assertEqual(revalidate_parent_selection(root, prepared), [])
                for p in paths:
                    with self.subTest(missing=p), self.assertRaisesRegex(ValueError, "exact normal-parent metadata"):
                        select("parent", (), paths-{p}, paths-{p}, root, event_context=actual)
                for kind in ("child", LOCAL_PROVENANCE_CORRECTION_KIND):
                    with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "exact normal-parent metadata"):
                        select(kind, (), paths, paths, root, event_context=actual)
                with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                    select("parent", (), {FINAL_SMOKE_PATH}, paths, root, event_context=actual)
                extra = paths | {".github/workflows/arbitrary.yml"}
                with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                    select("parent", (), extra, extra, root, event_context=actual)
                path = "pyproject.toml"
                wrong_base_tree = tree(dict(old, **{path: new[path]}))
                wrong_head_tree = tree(dict(new, **{path: old[path]}))
                wrong_mode_tree = tree(dict(new, **{path: ("100755", new[path][1])}))
                for b, h, m, role in (
                    (commit(wrong_base_tree, release), new_tree, new_tree, "base"),
                    (base, wrong_head_tree, new_tree, "head"),
                    (base, new_tree, wrong_head_tree, "merge"),
                    (base, new_tree, wrong_mode_tree, "merge"),
                ):
                    with self.subTest(role=role), self.assertRaisesRegex(ValueError, f"candidate version {role} blob or mode"):
                        select("parent", (), paths, paths, root, event_context=context(b, h, m))
                actual = context()
                working = root / path
                working.write_bytes(working.read_bytes() + bytes([10]))
                with self.assertRaisesRegex(ValueError, "candidate version working file"):
                    select("parent", (), paths, paths, root, event_context=actual)
                # Historical cumulative correction is still the original
                # contextless parent comparison when no final paths differ.
                context(base, old_tree, old_tree)
                with patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(revalidate_parent_selection(root, {
                        "mode": "parent", "event_mode": LOCAL_PROVENANCE_CORRECTION_KIND,
                        "active_adapters": [],
                    }), [])
                    with self.assertRaisesRegex(ValueError, "unexpected final receipt"):
                        revalidate_parent_selection(root, {"reviewed_final_smoke": {}})

    def test_candidate_deployed_version_routes_are_exact(self):
        """Static version contract only; never import or run deployed fixtures."""
        import ast

        import yaml

        root = Path(__file__).resolve().parents[3]
        workflow = yaml.load((root / ".github/workflows/ram-kind-smoke.yml").read_text(), Loader=yaml.BaseLoader)
        job = workflow["jobs"]["kind-smoke"]
        self.assertEqual(job["env"]["CANDIDATE_PR"], "${{ github.event.pull_request.number }}")
        self.assertIn("github.event.pull_request.number == 146", job["if"])
        self.assertIn("github.event.pull_request.number == 161", job["if"])
        binding = next(s["run"] for s in job["steps"] if s.get("name") == "Verify exact candidate, runner, and tooling scope")
        case_lines = (
            'case "$CANDIDATE_PR" in',
            '  146) candidate_version=1.14.2 ;;',
            '  161) candidate_version=1.14.3 ;;',
            '  *) echo "Unregistered candidate PR"; exit 1 ;;',
            'esac',
        )
        self.assertIn(chr(10).join(case_lines), binding)
        self.assertIn(r'grep -Fx "version = \"$candidate_version\"" pyproject.toml', binding)
        gate = next(s["run"] for s in job["steps"] if s.get("name") == "Full gate, build local candidate and deploy only into own kind")
        self.assertIn('chart="$RUNNER_TEMP/trishul-ram-$CANDIDATE_VERSION.tgz"', gate)
        self.assertIn('version = {"146": "1.14.2", "161": "1.14.3"}[os.environ["CANDIDATE_PR"]]', gate)
        self.assertIn('assert os.environ["CANDIDATE_VERSION"] == version', gate)
        self.assertIn('("trishul-ram", version, version)', gate)
        self.assertIn('trishul-ram{role}:{version}', gate)
        self.assertIn("scripts/release-gate.sh --deploy-kind", gate)
        self.assertIn("^passed: 11 +failed: 0$", gate)
        self.assertNotIn("release-gate.sh --ci", gate)
        pipeline = (root / "tests/browser/deployed-kind-pipelines.py").read_text()
        node = next(n for n in ast.parse(pipeline).body if isinstance(n, ast.FunctionDef) and n.name == "expected_version")
        ns = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<version-only>", "exec"), ns)
        expected = ns["expected_version"]
        self.assertEqual(expected({}), "1.14.2")
        for pr, version in (("146", "1.14.2"), ("161", "1.14.3")):
            context = {"CANDIDATE_PR": pr, "CANDIDATE_VERSION": version,
                       "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": R,
                       "GITHUB_REF": f"refs/pull/{pr}/merge"}
            self.assertEqual(expected(context), version)
            for key, value in (
                ("CANDIDATE_PR", "162"), ("CANDIDATE_VERSION", "1.14.9"),
                ("CANDIDATE_VERSION", "1.14.2" if pr == "161" else "1.14.3"),
                ("GITHUB_EVENT_NAME", "push"), ("GITHUB_REPOSITORY", "other/trishul-ram"),
                ("GITHUB_REF", "refs/heads/main"),
            ):
                with self.subTest(pr=pr, key=key, value=value), self.assertRaisesRegex(ValueError, "candidate PR/version context"):
                    expected(dict(context, **{key: value}))
        with self.assertRaisesRegex(ValueError, "candidate PR/version context"):
            expected({"CANDIDATE_VERSION": "1.14.3"})
        with self.assertRaisesRegex(ValueError, "candidate PR/version context"):
            expected({"CANDIDATE_PR": "161"})
        self.assertIn('api.get("meta").raise_for_status().json()["version"] == version', pipeline)
        self.assertIn('evidence = {"version": version,', pipeline)


    def test_final_counter_timing_fixture_exact_normal_parent_readback(self):
        """Synthetic Git metadata for one ordinary test fixture, no timed workload."""
        from copy import deepcopy

        from guard import LOCAL_PROVENANCE_CORRECTION_KIND, digest
        from recipes import (
            FINAL_COUNTER_TEST_NEW_BLOB,
            FINAL_COUNTER_TEST_NEW_SHA,
            FINAL_COUNTER_TEST_OLD_BLOB,
            FINAL_COUNTER_TEST_PATH,
            FINAL_SMOKE_PATH,
            FINAL_VERSION_FILES,
            H_FILES,
            revalidate_parent_selection,
            select,
        )

        source = Path(__file__).resolve().parents[3]
        fixture = FINAL_COUNTER_TEST_PATH
        paths = {fixture, FINAL_SMOKE_PATH}
        self.assertNotIn(fixture, H_FILES)
        self.assertNotIn(fixture, FINAL_VERSION_FILES)
        with tempfile.TemporaryDirectory(dir=HERE) as loc:
            root = Path(loc)
            git(root, "init", "--quiet")

            def obj(args, data):
                return subprocess.check_output(
                    ["git", "-C", str(root), *args], input=data,
                    env={**os.environ, "GIT_AUTHOR_NAME": "Synthetic",
                         "GIT_COMMITTER_NAME": "Synthetic",
                         "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
                         "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"},
                ).decode().strip()

            old, new = {}, {}
            for path in paths:
                a = subprocess.check_output(["git", "-C", str(source), "show", PIN + ":" + path])
                b = (source / path).read_bytes()
                old[path] = ("100644", obj(["hash-object", "-w", "--stdin"], a))
                new[path] = ("100644", obj(["hash-object", "-w", "--stdin"], b))
                if path == fixture:
                    self.assertEqual(
                        (old[path][1], new[path][1], digest(b)),
                        (FINAL_COUNTER_TEST_OLD_BLOB, FINAL_COUNTER_TEST_NEW_BLOB, FINAL_COUNTER_TEST_NEW_SHA),
                    )

            def tree(entries):
                git(root, "read-tree", "--empty")
                for path, (mode, blob) in sorted(entries.items()):
                    git(root, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
                return git(root, "write-tree")

            def commit(tree_oid, *parents):
                args = ["commit-tree", tree_oid]
                for parent in parents:
                    args.extend(["-p", parent])
                return obj(args, b"Synthetic fixture metadata" + bytes([10]))

            old_tree, new_tree = tree(old), tree(new)
            smoke_only = tree(dict(new, **{fixture: old[fixture]}))
            release = commit(old_tree)
            base = commit(old_tree, release)
            payload = chr(10).join((
                f"object {release}", "type commit", "tag v1.14.2",
                "tagger Synthetic <synthetic@example.invalid> 1700000000 +0000",
                "", "Synthetic fixture-only tag", "",
            )).encode()
            tag = obj(["mktag"], payload)
            git(root, "update-ref", "refs/tags/v1.14.2", tag)

            def context(base_sha=base, head_tree=new_tree, merge_tree=new_tree):
                head = commit(head_tree, base_sha)
                merge = commit(merge_tree, base_sha, head)
                git(root, "checkout", "--quiet", "--force", "--detach", merge)
                event = {"action": "synchronize", "number": 161, "pull_request": {
                    "base": {"repo": {"full_name": R}, "ref": "main", "sha": base_sha},
                    "head": {"repo": {"full_name": R}, "ref": PARENT, "sha": head},
                }}
                env = {"event": "pull_request", "repo": R, "ref": "refs/pull/161/merge", "sha": merge}
                return event, env, checkout(root, classify(event, env), merge, release)

            with (
                patch("recipes.PIN", release), patch("recipes.TREE", old_tree),
                patch("guard.PIN", release), patch("guard.TREE", old_tree), patch("guard.TAGOBJ", tag),
                tempfile.TemporaryDirectory(dir=HERE) as event_dir,
            ):
                event_path = Path(event_dir) / "event.json"

                def prepared_context(actual, changed):
                    self.assertEqual(select("parent", (), changed, changed, root, event_context=actual), [])
                    event_path.write_text(json.dumps(actual[0]))
                    prepared = {
                        **deepcopy(actual[2]), "pr": 161, "run": "synthetic-counter", "attempt": "1",
                        "workflow": ".github/workflows/perf-v143.yml", "registered_work": [],
                        "release_pin": release, "release_tree": old_tree, "active_adapters": [],
                        "changed_paths": git(root, "diff", "--name-only", "--no-renames", base,
                                             actual[2]["merge"]).splitlines(),
                    }
                    env = {
                        **os.environ, "GITHUB_WORKSPACE": str(root), "GITHUB_EVENT_PATH": str(event_path),
                        "GITHUB_EVENT_NAME": "pull_request", "GITHUB_REPOSITORY": R,
                        "GITHUB_REF": "refs/pull/161/merge", "GITHUB_SHA": actual[2]["merge"],
                        "GITHUB_RUN_ID": "synthetic-counter", "GITHUB_RUN_ATTEMPT": "1",
                    }
                    return prepared, env

                actual = context()
                prepared, env = prepared_context(actual, paths)
                receipt = prepared["reviewed_final_counter_test"]
                self.assertEqual(receipt, {
                    "path": fixture, "working_sha256": FINAL_COUNTER_TEST_NEW_SHA,
                    "entries": {role: {"commit": rev, "mode": "100644", "blob": blob}
                                for role, rev, blob in (
                                    ("release", release, FINAL_COUNTER_TEST_OLD_BLOB),
                                    ("base", base, FINAL_COUNTER_TEST_OLD_BLOB),
                                    ("head", actual[2]["head"], FINAL_COUNTER_TEST_NEW_BLOB),
                                    ("merge", actual[2]["merge"], FINAL_COUNTER_TEST_NEW_BLOB),
                                )},
                })
                with patch.dict(os.environ, env, clear=True):
                    saved = deepcopy(prepared)
                    self.assertEqual(revalidate_parent_selection(root, prepared), [])
                    self.assertEqual(saved, prepared)
                    for wrong in (None, {}, dict(receipt, working_sha256="0" * 64)):
                        broken = deepcopy(prepared)
                        if wrong is None:
                            broken.pop("reviewed_final_counter_test")
                        else:
                            broken["reviewed_final_counter_test"] = wrong
                        with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "receipt drift: reviewed_final_counter_test"):
                            revalidate_parent_selection(root, broken)
                for kind, changed, cumulative in (
                    ("parent", {fixture}, {fixture}),
                    ("parent", {FINAL_SMOKE_PATH}, paths),
                    ("parent", paths, {FINAL_SMOKE_PATH}),
                    ("child", paths, paths),
                    (LOCAL_PROVENANCE_CORRECTION_KIND, paths, paths),
                ):
                    with self.subTest(kind=kind, changed=changed), self.assertRaisesRegex(ValueError, "counter timing test requires exact"):
                        select(kind, (), changed, cumulative, root, event_context=actual)
                extra = paths | {"tests/unit/arbitrary_fixture.py"}
                with self.assertRaisesRegex(ValueError, "explicit reviewed recipes"):
                    select("parent", (), extra, extra, root, event_context=actual)
                wrong_base = tree(dict(old, **{fixture: new[fixture]}))
                wrong_head = tree(dict(new, **{fixture: old[fixture]}))
                wrong_mode = tree(dict(new, **{fixture: ("100755", new[fixture][1])}))
                for b, h, m, role in (
                    (commit(wrong_base, release), new_tree, new_tree, "base"),
                    (base, wrong_head, new_tree, "head"),
                    (base, new_tree, wrong_head, "merge"),
                    (base, new_tree, wrong_mode, "merge"),
                ):
                    with self.subTest(role=role), self.assertRaisesRegex(ValueError, f"counter timing test {role} blob or mode"):
                        select("parent", (), paths, paths, root, event_context=context(b, h, m))
                actual = context()
                file = root / fixture
                file.write_bytes(file.read_bytes() + bytes([10]))
                with self.assertRaisesRegex(ValueError, "counter timing test working file"):
                    select("parent", (), paths, paths, root, event_context=actual)
                # The original final-smoke-only branch is unchanged if the
                # approved test fixture has not changed.
                actual = context(base, smoke_only, smoke_only)
                prepared, env = prepared_context(actual, {FINAL_SMOKE_PATH})
                self.assertNotIn("reviewed_final_counter_test", prepared)
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(revalidate_parent_selection(root, prepared), [])
                    with self.assertRaisesRegex(ValueError, "receipt drift: reviewed_final_counter_test"):
                        revalidate_parent_selection(root, dict(prepared, reviewed_final_counter_test=receipt))
                # Legacy no-final/no-receipt readback still needs no event.
                context(base, old_tree, old_tree)
                with patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(revalidate_parent_selection(root, {"active_adapters": []}), [])
                    with self.assertRaisesRegex(ValueError, "unexpected final receipt"):
                        revalidate_parent_selection(root, {"reviewed_final_counter_test": receipt})


if __name__ == "__main__":
    unittest.main(verbosity=2)
