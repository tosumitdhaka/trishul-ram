"""Paired harness must reject missing/incorrect evidence, never just time success."""

import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[2] / "scripts/perf/candidate/compare.py"
spec = importlib.util.spec_from_file_location("perf_compare", MODULE)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

STUB = r"""
import argparse, json, subprocess, sys
from pathlib import Path

here = Path(__file__).parent
mode = (here / "mode").read_text()
expected = {"issue":"mismatch","actual":2}
decl = {"id":"receipt","profiles":["ordinary"],"expected_baseline_failure":False}
if mode.startswith("red"):
    ref = (here/"allowed").read_text().strip()
    decl["expected_baseline_failure"]={"ordinary":{"source_sha":ref,"failure_witness":expected}}
if "--list-cases" in sys.argv:
    print(json.dumps([decl] * (2 if mode == "duplicate-registry" else 1)))
    sys.exit(0)
p = argparse.ArgumentParser()
for k in ("source-root","workdir","output","case","profile","seed"):
    p.add_argument("--"+k, required=True)
a=p.parse_args()
src=Path(a.source_root)
out=Path(a.output)
assert not out.exists()
assert len(list(Path(a.workdir).iterdir()))==0
(Path(a.workdir)/"canary").write_text("fresh")
def git(*args):
    return subprocess.check_output(["git","-C",str(src),*args],text=True).strip()
sha,tree=git("rev-parse","HEAD"),git("rev-parse","HEAD^{tree}")
base=src.name=="base"
obs={"count":1,"hash":"fixture"}
ok=True
witness=None
if base and mode.startswith("red"):
    ok=False
    witness=expected if mode!="red-wrong-witness" else {"issue":"unrelated"}
    obs={"count":2}
if not base and mode=="different":
    obs["count"]=True  # deliberately Python-equal to int 1; JSON is not
if not base and mode=="candidate-red":
    ok=False
    witness=expected
r={"case":a.case,"profile":a.profile,"seed":int(a.seed),"elapsed_seconds":0.1,
   "oracle_ok":ok,"failure_witness":witness,"metrics":{"work":3},"observables":obs,
   "provenance":{"source_root":str(src),"source_sha":sha,"tree":tree,
                 "import_path":str(src/"tram/__init__.py")}}
if sys.platform.startswith("linux"):
    r["process_resources"]={"scope":"whole-runner-process-only", "peak_rss_kib":4096,
                             "user_cpu_seconds":0.1,"system_cpu_seconds":0.0}
if mode=="missing-resources":
    r.pop("process_resources",None)
if mode=="invalid-scope":
    r["process_resources"]["scope"]="all-processes"
if mode=="bool-rss":
    r["process_resources"]["peak_rss_kib"]=True
if mode=="negative-cpu":
    r["process_resources"]["user_cpu_seconds"]=-1
if mode=="wrong-tree":
    r["provenance"]["tree"]="0"*40
if mode=="wrong-import":
    r["provenance"]["import_path"]=str(here/"case_runner.py")
if mode=="wrong-id":
    r["case"]="other"
if mode=="undeclared-oracle-failure":
    ok=r["oracle_ok"]=False
    r["failure_witness"]={"wrong":"format"}
if mode=="skip-no-receipt":
    sys.exit(0)
if mode=="bare-nan":
    r["elapsed_seconds"]=float("nan")
data=json.dumps(r)
if mode=="duplicate-field":
    data='{"case":"bogus",'+data[1:]
out.write_text(data)
sys.exit(2 if mode=="unexpected-exit" else 0 if ok else 1)
"""


def git(*args, cwd):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        text=True,
    ).strip()


@pytest.fixture
def work(tmp_path):
    base, cand = tmp_path / "base", tmp_path / "candidate"
    base.mkdir()
    git("init", "-q", cwd=base)
    (base / "tram").mkdir()
    (base / "tram/__init__.py").write_text("", encoding="utf-8")
    git("add", ".", cwd=base)
    git("commit", "-qm", "baseline", cwd=base)
    git("clone", "-q", str(base), str(cand), cwd=tmp_path)
    h = tmp_path / "frozen" / "runner"
    h.mkdir(parents=True)
    runner = h / "case_runner.py"
    runner.write_text(textwrap.dedent(STUB), encoding="utf-8")
    return base, cand, runner


def execute(work, mode, extra=()):
    base, cand, runner = work
    output = base.parent / "result.json"
    (runner.parent / "mode").write_text(mode, encoding="utf-8")
    (runner.parent / "allowed").write_text(git("rev-parse", "HEAD", cwd=base), encoding="utf-8")
    args = [
        "--baseline",
        str(base),
        "--candidate",
        str(cand),
        "--out",
        str(output),
        "--reps",
        "2",
        "--warmups",
        "1",
        *extra,
    ]
    rc = bench.main(args, runner=runner)
    return rc, json.loads(output.read_text())


def test_real_git_and_subprocess_aa(work):
    rc, doc = execute(work, "good")
    assert rc == 0 and doc["status"] == "passed" and not doc["errors"]
    (result,) = doc["results"]
    rows = result["trials"]
    assert [r["side"] for r in rows] == ["baseline", "candidate"] * 2 + ["candidate", "baseline"]
    assert [(r["phase"], r["pair"]) for r in rows] == [
        ("warmup", 0),
        ("warmup", 0),
        ("timed", 0),
        ("timed", 0),
        ("timed", 1),
        ("timed", 1),
    ]
    assert result["summary"]["paired_baseline_over_candidate"] == {"median": 1.0, "mad": 0.0}
    assert doc["provenance"]["candidate"]["tree"] == doc["provenance"]["baseline"]["tree"]
    assert all(r["return_code"] == 0 and r["oracle_ok"] for r in rows)
    assert len(doc["provenance"]["harness_sha256"]) == 64
    if sys.platform.startswith("linux"):
        assert all(
            r["process_resources"]
            == {
                "scope": "whole-runner-process-only",
                "peak_rss_kib": 4096,
                "user_cpu_seconds": 0.1,
                "system_cpu_seconds": 0.0,
            }
            for r in rows
        )
    else:
        assert all(r["process_resources"] is None for r in rows)


@pytest.mark.parametrize(
    "mode",
    [
        "duplicate-registry",
        "different",
        "candidate-red",
        "skip-no-receipt",
        "duplicate-field",
        "unexpected-exit",
        "wrong-tree",
        "wrong-import",
        "wrong-id",
        "bare-nan",
        "undeclared-oracle-failure",
        "red-wrong-witness",
    ],
)
def test_fails_closed_and_retains_evidence(work, mode):
    if mode == "red-wrong-witness":
        _, cand, _ = work
        (cand / "fixed").touch()
        git("add", "fixed", cwd=cand)
        git("commit", "-qm", "different candidate tree", cwd=cand)
    rc, doc = execute(work, mode)
    assert rc != 0 and doc["errors"] and doc["status"] == "failed"
    if mode == "red-wrong-witness":
        assert "exact failure witness" in doc["errors"][0]
        assert doc["failure_evidence"]["witness_preview"] == '{"issue":"unrelated"}'
    # An early passing trial can never turn a later bad receipt into a pass.


def test_exact_known_baseline_failure_candidate_must_be_green(work):
    base, cand, _ = work
    # Distinct tracked candidate commit; disallow an A/A red case in real use.
    (cand / "fixed").touch()
    git("add", "fixed", cwd=cand)
    git("commit", "-qm", "fix", cwd=cand)
    rc, doc = execute(
        work,
        "red-known",
        [
            "--expected-base",
            git("rev-parse", "HEAD", cwd=base),
            "--expected-head",
            git("rev-parse", "HEAD", cwd=cand),
        ],
    )
    assert rc == 0
    (result,) = doc["results"]
    assert result["baseline_expected_failure"]["issue"] == "mismatch"
    for r in result["trials"]:
        assert r["oracle_ok"] == (r["side"] == "candidate")


def test_preexisting_artifact_is_never_accepted(work):
    base, cand, runner = work
    out = base.parent / "prior.json"
    out.write_text('{"status":"passed"}')
    assert (
        bench.main(
            ["--baseline", str(base), "--candidate", str(cand), "--out", str(out)], runner=runner
        )
        != 0
    )
    assert out.read_text() == '{"status":"passed"}'


@pytest.mark.parametrize(
    "extra",
    [
        ["--expected-head", "f" * 40],
        ["--expected-merge-base", "f" * 40],
        ["--case", "missing"],
        ["--profile", "missing"],
        ["--case", "receipt", "--case", "receipt"],
        ["--pr-base", "f" * 40],
        ["--reps", "0"],
        ["--warmups", "0"],
    ],
)
def test_invalid_selection_or_identity(work, extra):
    rc, doc = execute(work, "good", extra)
    assert rc and doc["status"] == "failed"


def test_dirty_checkout_not_scored(work):
    base, _, _ = work
    (base / "tram/__init__.py").write_text("x = 1\n")
    rc, doc = execute(work, "good")
    assert rc and "not clean" in doc["errors"][0]


def test_source_snapshot_rejects_stale_standalone_pr(work):
    base, cand, _ = work
    # base advances independently; tested old head cannot masquerade as merged.
    old = git("rev-parse", "HEAD", cwd=cand)
    (cand / "sibling").touch()
    git("add", "sibling", cwd=cand)
    git("commit", "-qm", "sibling", cwd=cand)
    newbase = git("rev-parse", "HEAD", cwd=cand)
    git("checkout", "-q", "--detach", old, cwd=cand)
    rc, doc = execute(work, "good", ["--pr-head", old, "--pr-base", newbase])
    assert rc and "stale standalone" in doc["errors"][0]


def test_verified_synthetic_merge_records_both_parents_and_mergebase(work):
    base, cand, _ = work
    original = git("rev-parse", "HEAD", cwd=base)
    git("switch", "-qc", "topic", cwd=cand)
    (cand / "change").touch()
    git("add", "change", cwd=cand)
    git("commit", "-qm", "topic", cwd=cand)
    topic = git("rev-parse", "HEAD", cwd=cand)
    git("switch", "-qc", "integration", original, cwd=cand)
    (cand / "sibling").touch()
    git("add", "sibling", cwd=cand)
    git("commit", "-qm", "sibling", cwd=cand)
    parent = git("rev-parse", "HEAD", cwd=cand)
    git("merge", "-q", "--no-ff", "-m", "synthetic merge", topic, cwd=cand)
    head = git("rev-parse", "HEAD", cwd=cand)
    rc, doc = execute(
        work,
        "good",
        [
            "--expected-base",
            original,
            "--expected-head",
            head,
            "--pr-head",
            topic,
            "--pr-base",
            parent,
            "--expected-merge-base",
            original,
        ],
    )
    assert rc == 0 and doc["provenance"]["merge_base"] == original
    assert doc["provenance"]["pr_base"] == parent and doc["provenance"]["pr_head"] == topic


def test_known_red_does_not_allow_identical_trees_to_disagree(work):
    rc, result = execute(work, "red-known")
    assert rc and "identical tested trees" in result["errors"][0]


def test_exceptional_baseline_allowlist_has_no_wildcards():
    meta = {
        "id": "c01",
        "profiles": ["small"],
        "expected_baseline_failure": {
            "small": {"source_shas": ["a" * 40, "b" * 40], "failure_witness": {"count": 1}}
        },
    }
    bench.declarations([meta])
    assert bench.expected_witness(meta, "small", "a" * 40) == {"count": 1}
    assert bench.expected_witness(meta, "small", "d" * 40) is None
    meta["expected_baseline_failure"]["small"]["source_shas"].append("*")
    with pytest.raises(bench.Invalid):
        bench.declarations([meta])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process resource policy")
@pytest.mark.parametrize("mode", ["missing-resources", "invalid-scope", "bool-rss", "negative-cpu"])
def test_linux_resource_receipts_require_valid_observations(work, mode):
    rc, doc = execute(work, mode)
    assert rc and doc["status"] == "failed" and "runner" in doc["errors"][0]


def test_non_linux_reports_resource_observation_unavailable():
    assert bench.validate_resources({}, system="darwin") is None
    assert bench.validate_resources({"process_resources": None}, system="win32") is None
    with pytest.raises(bench.Invalid, match="unsupported"):
        bench.validate_resources({"process_resources": {"peak_rss_kib": 25}}, system="darwin")


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "42", None])
def test_linux_rss_is_positive_integer_kib(bad):
    resources = {
        "scope": "whole-runner-process-only",
        "peak_rss_kib": bad,
        "user_cpu_seconds": 0,
        "system_cpu_seconds": 1.25,
    }
    with pytest.raises(bench.Invalid, match="RSS"):
        bench.validate_resources({"process_resources": resources}, system="linux")


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), True, -0.1, "1", None])
def test_linux_cpu_is_finite_nonnegative_seconds(bad):
    resources = {
        "scope": "whole-runner-process-only",
        "peak_rss_kib": 100,
        "user_cpu_seconds": 0,
        "system_cpu_seconds": bad,
    }
    with pytest.raises(bench.Invalid, match="system_cpu_seconds"):
        bench.validate_resources({"process_resources": resources}, system="linux")
