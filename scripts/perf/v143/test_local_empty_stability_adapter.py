"""Independent data-only adverse controls for exact A0290 qualification."""

import copy
import subprocess
import tomllib
import unittest
from pathlib import Path

from guard import PIN, TREE, digest
from local_empty_guide import INSERT, INSERT_OFFSET, project_local_guide
from local_empty_stability_gate import (
    PINNED_PYPROJECT_SHA,
    PROFILES,
    SEEDS,
    enc,
    validate_shared_install,
    verify_timings,
    verify_trace,
)
from recipes import LOCAL_EMPTY_PACKET, LOCAL_EMPTY_SCOPE, LOCAL_EMPTY_STABILITY

ROOT = Path(__file__).resolve().parents[3]
GUIDE = (ROOT / "docs/connectors.md").read_bytes()
# The actual ordinary environment is installed from the pinned v1.14.2 tag,
# not the candidate pyproject (which can carry the next release version).
PINNED_PROJECT_BYTES = subprocess.check_output(
    ["git", "-C", str(ROOT), "show", PIN + ":pyproject.toml"]
)
if digest(PINNED_PROJECT_BYTES) != PINNED_PYPROJECT_SHA:
    raise ValueError("unexpected pinned pyproject fixture bytes")


def context():
    return {
        "mode": "parent",
        "registered_work": [],
        "active_adapters": ["S3-ADVISORY", "PARQUET-PART-ADVISORY", LOCAL_EMPTY_STABILITY],
        "packet_scopes": {
            "S3-ADVISORY": {
                "packet": "N-CLOUD.s3-sink",
                "scope": "partial A0617 L017 advisory lint/docs only; not runtime naming or provider delivery",
            },
            "PARQUET-PART-ADVISORY": {
                "packet": "CODEC-CONTRACT.parquet-serializer",
                "scope": "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change",
            },
            LOCAL_EMPTY_STABILITY: {"packet": LOCAL_EMPTY_PACKET, "scope": LOCAL_EMPTY_SCOPE},
        },
    }


def synthetic_timing():
    # Deliberately data-only gate fixtures, never actual qualification receipts.
    expected = {(seed, p): [] for seed in SEEDS for p in PROFILES}
    pairs = []
    arms = []
    for seed in SEEDS:
        for p in PROFILES:
            for rep in range(7):
                for mode in ("ab", "aa") if (seed + rep) % 2 else ("aa", "ab"):
                    order = "AB" if (rep + seed + (mode == "aa")) % 2 else "BA"
                    pair = {"seed": seed, "profile": p, "rep": rep, "mode": mode, "order": order}
                    for pos, label in enumerate(order):
                        base = (
                            1001000000
                            if p in ("empty", "all-young", "positive", "mixed")
                            else 1000000
                        )
                        w = (
                            1000000
                            if mode == "ab" and label == "B" and p in ("empty", "all-young")
                            else base
                        )
                        x = {
                            "seed": seed,
                            "profile": p,
                            "rep": rep,
                            "mode": mode,
                            "arm": label,
                            "position": pos,
                            "wall_ns": w,
                            "cpu_ns": 1000000,
                            "files": 0,
                            "result_sha256": digest(enc([])),
                        }
                        pair[label] = x
                        arms.append(x)
                    pairs.append(pair)
    return expected, pairs, arms


def timing_change(pairs, predicate, fn):
    # Shared fixture dictionaries permit controlled consistent pair+arm mutation.
    for p in pairs:
        if predicate(p):
            fn(p["B"])


SHARED_PKG = Path("/isolated/perf-v143/pkg")
SHARED_PROFILES = (
    ([LOCAL_EMPTY_STABILITY], "msgpack_ser", ["msgpack-ser"]),
    (["N-LOCAL", LOCAL_EMPTY_STABILITY], "msgpack_ser,dev,manager",
     ["dev", "manager", "metrics", "msgpack-ser", "snmp"]),
    (["SHARD-ACK", LOCAL_EMPTY_STABILITY], "msgpack_ser,dev,manager,parquet",
     ["dev", "manager", "metrics", "msgpack-ser", "parquet", "snmp"]),
)


def shared_install_fixture(index=2):
    # Data-only input (not an actual pip report or product qualification).
    active, direct, resolved = SHARED_PROFILES[index]
    d = {"release_pin": PIN, "release_tree": TREE, "active_adapters": list(active),
         "dependency_extras": direct}
    # The inactive [all] declarations are part of the pinned graph too.
    project = tomllib.loads(PINNED_PROJECT_BYTES.decode())["project"]
    declarations = [
        f'{req}; extra == "{group}"'
        for group, requirements in project["optional-dependencies"].items()
        for req in requirements if req.startswith("tram[")
    ]
    assert len(declarations) == 32
    report = {"install": [{
        "metadata": {"name": "tram", "version": "1.14.2", "requires_dist": declarations},
        "requested": True, "is_direct": True, "is_yanked": False,
        "download_info": {"url": SHARED_PKG.as_uri(), "dir_info": {}},
        "requested_extras": list(resolved),
    }]}
    return d, report


def shared_receipt(d, report, *, original_report=None, original_context=None, pyproject=None):
    report_bytes = enc(report)
    context_bytes = enc(d)
    core_bytes = enc({"reports": {
        "pip.json": digest(report_bytes if original_report is None else original_report),
        "context.json": digest(context_bytes if original_context is None else original_context),
    }})
    return validate_shared_install(
        d, report_bytes, context_bytes, core_bytes, SHARED_PKG,
        PINNED_PROJECT_BYTES if pyproject is None else pyproject,
    )


class LocalAdapterTests(unittest.TestCase):
    def test_shared_install_exact_three_direct_and_resolved_profiles(self):
        for i, (_, _, resolved) in enumerate(SHARED_PROFILES):
            with self.subTest(profile=i):
                d, report = shared_install_fixture(i)
                self.assertEqual(shared_receipt(d, report), sorted(v.replace("-", "_") for v in resolved))

    def test_shared_install_rejects_missing_duplicate_or_arbitrary_resolved_extras(self):
        for i, (_, _, resolved) in enumerate(SHARED_PROFILES):
            for replacement in (
                *[resolved[:j] + resolved[j + 1:] for j in range(len(resolved))],
                resolved + ["unrelated"], resolved + ["msgpack_ser"],
            ):
                with self.subTest(profile=i, replacement=replacement):
                    d, report = shared_install_fixture(i)
                    report["install"][0]["requested_extras"] = replacement
                    with self.assertRaisesRegex(ValueError, "resolved dependency profile drift"):
                        shared_receipt(d, report)
        for malformed in (None, "msgpack-ser", [False]):
            d, report = shared_install_fixture()
            report["install"][0]["requested_extras"] = malformed
            with self.assertRaisesRegex(ValueError, "missing shared resolved dependency extras"):
                shared_receipt(d, report)
        # When dev is absent, even the two known transitive extras are not allowed.
        d, report = shared_install_fixture(0)
        report["install"][0]["requested_extras"] += ["metrics", "snmp"]
        with self.assertRaisesRegex(ValueError, "resolved dependency profile drift"):
            shared_receipt(d, report)

    def test_shared_install_rejects_direct_profile_scope_or_order_drift(self):
        for mutate in (
            lambda d: d.update(dependency_extras="dev,msgpack_ser,manager,parquet"),
            lambda d: d.update(dependency_extras="msgpack_ser,dev,manager"),
            lambda d: d.update(dependency_extras="msgpack_ser,dev,manager,parquet,metrics"),
            lambda d: d["active_adapters"].remove(LOCAL_EMPTY_STABILITY),
            lambda d: d["active_adapters"].append(LOCAL_EMPTY_STABILITY),
        ):
            d, report = shared_install_fixture()
            mutate(d)
            with self.assertRaises(ValueError):
                shared_receipt(d, report)

    def test_shared_install_rejects_source_url_version_and_install_identity_drift(self):
        for url in (
            "https://example.invalid/pkg", "file://elsewhere/isolated/perf-v143/pkg",
            SHARED_PKG.as_uri() + "?extra=dev", SHARED_PKG.as_uri() + "#other",
            SHARED_PKG.as_uri() + "/different", SHARED_PKG.as_uri().replace("/pkg", "/../pkg"),
        ):
            d, report = shared_install_fixture()
            report["install"][0]["download_info"]["url"] = url
            with self.assertRaisesRegex(ValueError, "install/source drift"):
                shared_receipt(d, report)
        for mutate in (
            lambda x: x["metadata"].update(version="1.14.3"),
            lambda x: x.update(requested=False), lambda x: x.update(is_direct=False),
            lambda x: x.update(is_yanked=True),
            lambda x: x["download_info"].update(dir_info={"editable": True}),
        ):
            d, report = shared_install_fixture()
            mutate(report["install"][0])
            with self.assertRaisesRegex(ValueError, "install/source drift"):
                shared_receipt(d, report)

    def test_shared_install_rejects_tag_tree_package_and_dev_declaration_drift(self):
        for key in ("release_pin", "release_tree"):
            d, report = shared_install_fixture()
            d[key] = "0" * 40
            with self.assertRaisesRegex(ValueError, "tag/tree drift"):
                shared_receipt(d, report)
        d, report = shared_install_fixture()
        with self.assertRaisesRegex(ValueError, "package source drift"):
            shared_receipt(d, report, pyproject=PINNED_PROJECT_BYTES + b"\n")
        candidate_project = (ROOT / "pyproject.toml").read_bytes()
        if candidate_project != PINNED_PROJECT_BYTES:
            with self.assertRaisesRegex(ValueError, "package source drift"):
                shared_receipt(d, report, pyproject=candidate_project)
        d, report = shared_install_fixture()
        report["install"][0]["metadata"]["requires_dist"].remove('tram[snmp]; extra == "dev"')
        with self.assertRaisesRegex(ValueError, "self-extra declaration drift"):
            shared_receipt(d, report)

    def test_shared_install_rejects_unexpected_inactive_active_case_and_duplicate_self_edges(self):
        for declaration in (
            'tram[unrelated]; extra == "dev"',
            'tram[unrelated]; extra == "manager"',
            'tram[unrelated]; extra == "parquet"',
            'tram[unrelated]; extra == "all"',
            'TRAM[unrelated]; extra == "dev"',
            'TRAM[snmp]; extra == "dev"',
            'tram[metrics]; extra == "dev"',  # duplicate exact edge
            'tram[msgpack-ser]; extra == "all"',  # duplicate canonical edge
            'tram[metrics]',  # unmarked/self dependency
            'tram[metrics, snmp]; extra == "dev"',
            'tram[metrics]; extra == "DEV"',
            'tram[metrics]; extra == "dev" and python_version >= "3.0"',
        ):
            d, report = shared_install_fixture()
            report["install"][0]["metadata"]["requires_dist"].append(declaration)
            with self.subTest(declaration=declaration), self.assertRaisesRegex(ValueError, "self-extra declaration drift"):
                shared_receipt(d, report)
        d, report = shared_install_fixture()
        report["install"][0]["metadata"]["requires_dist"].remove('tram[manager]; extra == "all"')
        with self.assertRaisesRegex(ValueError, "self-extra declaration drift"):
            shared_receipt(d, report)
        # Non-self package metadata is outside this exact self-graph predicate.
        d, report = shared_install_fixture()
        report["install"][0]["metadata"]["requires_dist"].append('trishul-smi>=0.1; extra == "dev"')
        self.assertEqual(shared_receipt(d, report), ["dev", "manager", "metrics", "msgpack_ser", "parquet", "snmp"])

    def test_shared_install_rejects_changed_original_core_report_or_context(self):
        d, report = shared_install_fixture()
        for kw in ({"original_report": b"changed"}, {"original_context": b"changed"}):
            with self.assertRaisesRegex(ValueError, "original standard install/context receipt drift"):
                shared_receipt(d, report, **kw)
        rb = enc(report)
        cb = enc({**d, "dependency_extras": "changed"})
        marker = enc({"reports": {"pip.json": digest(rb), "context.json": digest(cb)}})
        with self.assertRaisesRegex(ValueError, "Local shared context drift"):
            validate_shared_install(d, rb, cb, marker, SHARED_PKG, PINNED_PROJECT_BYTES)
        # A duplicate install is never accepted even when the marker matches its bytes.
        report["install"].append(copy.deepcopy(report["install"][0]))
        with self.assertRaisesRegex(ValueError, "missing genuine shared Tram install"):
            shared_receipt(d, report)

    def test_exact_cumulative_guide(self):
        old = project_local_guide(GUIDE, context())
        self.assertEqual(old, GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :])

    def test_old_scope_passthrough_without_marker(self):
        c = context()
        c["active_adapters"].remove(LOCAL_EMPTY_STABILITY)
        c["packet_scopes"].pop(LOCAL_EMPTY_STABILITY)
        old = GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :]
        self.assertEqual(project_local_guide(old, c), old)

    def test_child_cannot_project_cumulative_guide(self):
        c = context()
        c["mode"] = "child"
        c["registered_work"] = [LOCAL_EMPTY_PACKET]
        with self.assertRaisesRegex(ValueError, "cumulative"):
            project_local_guide(GUIDE, c)

    def test_wrong_or_spoofed_scope_rejected(self):
        for mutate in (
            lambda c: c["packet_scopes"][LOCAL_EMPTY_STABILITY].update(scope="partial arbitrary"),
            lambda c: c["active_adapters"].append(LOCAL_EMPTY_STABILITY),
            lambda c: c["packet_scopes"].pop(LOCAL_EMPTY_STABILITY),
            lambda c: c["active_adapters"].remove("PARQUET-PART-ADVISORY"),
        ):
            c = context()
            mutate(c)
            with self.assertRaises(ValueError):
                project_local_guide(GUIDE, c)

    def test_guide_only_exact_full_bytes_and_one_insertion(self):
        for data in (
            GUIDE + b"x",
            GUIDE.replace(INSERT, INSERT + INSERT),
            GUIDE[:INSERT_OFFSET] + GUIDE[INSERT_OFFSET + len(INSERT) :],
            GUIDE.replace(b"Local source, an empty", b"Local source, a blank"),
        ):
            with self.assertRaises(ValueError):
                project_local_guide(data, context())

    def test_empty_trace_1_and_30_no_second_stats(self):
        for arm in ("A", "B"):
            for seconds in (1, 30):
                x = {
                    "arm": arm,
                    "profile": "empty",
                    "configured_seconds": seconds,
                    "structural_only": seconds == 30,
                    "counts": {"initial_stat": 1, "glob_calls": 1},
                    "sort_input": [0],
                    "sleep": (
                        [{"requested": seconds, "elapsed_ms": None if seconds == 30 else 1000.0}]
                        if arm == "A"
                        else []
                    ),
                    "initial_names": [[]],
                    "ordered": [],
                }
                verify_trace(x, arm, "empty", seconds, [], [])
                bad = copy.deepcopy(x)
                bad["counts"]["after_stat"] = 1
                with self.assertRaises(ValueError):
                    verify_trace(bad, arm, "empty", seconds, [], [])

    def test_positive_trace_requires_both_observations_and_real_wait(self):
        values = [{"receipt": i} for i in range(4)]
        fixture = [f"part-{i}" for i in range(4)]
        x = {
            "arm": "B",
            "profile": "positive",
            "configured_seconds": 1,
            "structural_only": False,
            "counts": {
                "initial_stat": 5,
                "glob_calls": 1,
                "glob_results": 4,
                "initial_is_file": 4,
                "before_stat": 4,
                "after_stat": 4,
            },
            "sort_input": [4],
            "sleep": [{"requested": 1, "elapsed_ms": 1000.1}],
            "initial_names": [fixture],
            "ordered": values,
        }
        verify_trace(x, "B", "positive", 1, values, fixture)
        for key, val in (
            ("sleep", []),
            ("ordered", values[:-1]),
            ("initial_names", [fixture[::-1]]),
        ):
            y = copy.deepcopy(x)
            y[key] = val
            with self.assertRaises(ValueError):
                verify_trace(y, "B", "positive", 1, values, fixture)

    def test_exact_frozen_timing_data(self):
        e, p, a = synthetic_timing()
        v = verify_timings(p, a, e)
        self.assertEqual(v["pairs"], 252)
        self.assertTrue(all(x["pass"] for x in v["gates"].values()))

    def test_missing_duplicate_or_wrong_sequence_rejected(self):
        e, p, a = synthetic_timing()
        for q, b in ((p[:-1], a), (p, a[:-1]), (p, a[:-1] + [a[0]]), (p[::-1], a)):
            with self.assertRaises(ValueError):
                verify_timings(q, b, e)

    def test_wrong_order_or_physical_digest_rejected(self):
        e, p, a = synthetic_timing()
        p[0]["order"] = "BA" if p[0]["order"] == "AB" else "AB"
        with self.assertRaises(ValueError):
            verify_timings(p, a, e)
        e, p, a = synthetic_timing()
        p[0]["A"]["result_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            verify_timings(p, a, e)

    def test_primary_timing_failure_rejected_without_reroll(self):
        e, p, a = synthetic_timing()
        timing_change(
            p,
            lambda q: q["mode"] == "ab" and q["profile"] == "empty",
            lambda b: b.update(wall_ns=900000000),
        )
        with self.assertRaisesRegex(ValueError, "timing gate failed"):
            verify_timings(p, a, e)

    def test_repeatable_control_regression_rejected(self):
        e, p, a = synthetic_timing()
        timing_change(
            p,
            lambda q: q["mode"] == "ab" and q["profile"] == "default",
            lambda b: b.update(wall_ns=3000000),
        )
        with self.assertRaisesRegex(ValueError, "timing gate failed"):
            verify_timings(p, a, e)


if __name__ == "__main__":
    unittest.main(verbosity=2)
