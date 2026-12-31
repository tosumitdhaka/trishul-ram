"""Contract tests for the hosted, read-only PR benchmark gate."""

import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from scripts.perf.candidate import ci_context as ci

ROOT = Path(__file__).resolve().parents[2]
A, B = "a" * 40, "b" * 40


def event(base, head):
    return {
        "number": 146,
        "pull_request": {
            "head": {"repo": {"full_name": ci.REPO}, "ref": head, "sha": B},
            "base": {"repo": {"full_name": ci.REPO}, "ref": base, "sha": A},
        },
    }


def test_workflow_is_limited_to_readonly_pr_linux():
    wf = yaml.load(
        (ROOT / ".github/workflows/perf-candidate.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert set(wf["on"]) == {"pull_request"}
    assert set(wf["on"]["pull_request"]["branches"]) == {"main", ci.INTEGRATION}
    assert wf["permissions"] == {"contents": "read"}
    job = wf["jobs"]["paired-linux"]
    assert job["runs-on"] == "ubuntu-24.04" and int(job["timeout-minutes"]) <= 60
    assert "head.repo.full_name == github.repository" in job["if"]
    steps = job["steps"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] == "false"
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert all("${{" not in step.get("run", "") for step in steps)
    assert set(job).isdisjoint({"environment", "permissions", "services", "container"})
    assert (
        next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@"))["if"]
        == "always()"
    )


@pytest.mark.parametrize(
    "base,head,kind",
    [
        ("main", ci.INTEGRATION, "parent"),
        (ci.INTEGRATION, "perf/next-harness", "harness"),
        (ci.INTEGRATION, "perf/next-docs-operator", "docs-operator"),
        (ci.INTEGRATION, "perf/next-docs-bench", "docs-bench"),
        (ci.INTEGRATION, "perf/next-p09-index", "p09"),
    ],
)
def test_supported_ref_scope(base, head, kind):
    assert ci.classify(event(base, head), ci.REPO, "pull_request") == (kind, A, B)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("event", "pull_request_target"),
        ("event", "push"),
        ("repository", "other/repo"),
        ("fork", "someone/fork"),
        ("base", "main"),
        ("head", "perf/next-unknown"),
        ("head", "perf/next-c01;echo-anything"),
        ("sha", "x" * 40),
        ("sha", "main"),
    ],
)
def test_rejects_wrong_event_identity_or_ref(field, bad):
    data = event(ci.INTEGRATION, "perf/next-c01")
    if field in ("base", "head"):
        data["pull_request"][field]["ref"] = bad
    if field == "fork":
        data["pull_request"]["head"]["repo"]["full_name"] = bad
    if field == "sha":
        data["pull_request"]["head"]["sha"] = bad
    with pytest.raises(ValueError):
        ci.classify(
            data,
            bad if field == "repository" else ci.REPO,
            bad if field == "event" else "pull_request",
        )


def test_case_selection_rejects_missing_duplicated_or_unregistered():
    controls = [{"id": k, "profiles": ["ordinary", "large"]} for k in ci.CONTROLS]
    extra = {"id": "c01-null", "profiles": ["ordinary", "adverse"]}
    assert set(ci.select_cases("c01", [*controls, extra], ["case_c01_null.py"])) == {
        *ci.CONTROLS,
        "c01-null",
    }
    assert set(ci.select_cases("docs-bench", [*controls, extra], [])) == {*ci.CONTROLS, "c01-null"}
    for kind, entries, paths in [
        ("p13", controls, []),
        ("parent", controls, ["case_c04.py"]),
        ("harness", controls[:1], []),
        ("harness", [*controls, controls[0]], []),
        ("parent", [*controls, {"id": "c01", "profiles": []}], []),
    ]:
        with pytest.raises(ValueError):
            ci.select_cases(kind, entries, paths)


def test_junit_requires_all_negative_controls_and_no_skips(tmp_path):
    def suite(variants, child=""):
        return (
            "<testsuite>"
            + "".join(
                f'<testcase name="test_consumer_oracle_rejects_false_success[{variant}]">{child}</testcase>'
                for variant in variants
            )
            + "</testsuite>"
        )

    path = tmp_path / "report.xml"
    path.write_text(suite(ci.NEGATIVES))
    ci.negative_evidence(path)
    for xml in (
        suite(ci.NEGATIVES - {"duplicate"}),
        suite(ci.NEGATIVES, "<skipped/>"),
        "<testsuite/>",
    ):
        path.write_text(xml)
        with pytest.raises(ValueError):
            ci.negative_evidence(path)


def result_fixture(tmp_path):
    selected = {"case-one": ["ordinary"]}
    entries = [{"id": "case-one", "profiles": ["ordinary"], "expected_baseline_failure": False}]
    sources = {
        side: {"sha": A, "tree": B, "path": str(tmp_path / side)}
        for side in ("baseline", "candidate")
    }
    trials = []
    for phase, count in (("warmup", 1), ("timed", 7)):
        for pair in range(count):
            for side in ("baseline", "candidate") if pair % 2 == 0 else ("candidate", "baseline"):
                src = sources[side]
                trials.append(
                    {
                        "side": side,
                        "phase": phase,
                        "pair": pair,
                        "elapsed_seconds": 1.0 if side == "baseline" else 0.5,
                        "wall_seconds": 2.0,
                        "oracle_ok": True,
                        "return_code": 0,
                        "failure_witness": None,
                        "observables": {"outputs": [1, 2]},
                        "metrics": {"rows": 2},
                        "provenance": {
                            "source_root": src["path"],
                            "source_sha": src["sha"],
                            "tree": src["tree"],
                            "import_path": str(Path(src["path"]) / "tram/__init__.py"),
                        },
                        "process_resources": {
                            "scope": "whole-runner-process-only",
                            "peak_rss_kib": 4096,
                            "user_cpu_seconds": 0.2,
                            "system_cpu_seconds": 0.0,
                        },
                    }
                )
    receipt = {
        "schema_version": 1,
        "status": "passed",
        "errors": [],
        "config": {"warmups": 1, "reps": 7, "seed": 42},
        "environment": {"sys_platform": "linux"},
        "provenance": {**deepcopy(sources), "harness_sha256": "d" * 64},
        "results": [
            {
                "case": "case-one",
                "profile": "ordinary",
                "trials": trials,
                "baseline_expected_failure": None,
                "summary": {
                    "baseline_seconds": {"median": 1, "mad": 0},
                    "candidate_seconds": {"median": 0.5, "mad": 0},
                    "paired_baseline_over_candidate": {"median": 2, "mad": 0},
                    "timing_policy": "advisory; inspect medians, MAD, counters, controls and receipts",
                },
            }
        ],
    }
    return receipt, selected, entries, sources


def test_receipt_rejects_incomplete_wrong_sha_or_tree(tmp_path):
    data, selected, entries, sources = result_fixture(tmp_path)
    ci.verify_result(data, selected, entries, sources, aa=True)
    for key, value in [
        ("status", "failed"),
        ("errors", ["oops"]),
        ("results", []),
        ("results", [dict(data["results"][0], trials=[])]),
        ("results", data["results"] * 2),
    ]:
        with pytest.raises(ValueError):
            ci.verify_result(dict(data, **{key: value}), selected, entries, sources, aa=True)
    data["provenance"]["candidate"]["tree"] = "c" * 40
    with pytest.raises(ValueError):
        ci.verify_result(data, selected, entries, sources, aa=True)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda row, t: row["trials"].__setitem__(1, deepcopy(row["trials"][0])),
        lambda row, t: t.update(pair=False),
        lambda row, t: t["provenance"].update(source_sha="c" * 40),
        lambda row, t: t["provenance"].update(tree="c" * 40),
        lambda row, t: t["provenance"].update(import_path="/other/tram/__init__.py"),
        lambda row, t: t.update(oracle_ok=False),
        lambda row, t: t.update(failure_witness={"kind": "unexpected"}),
        lambda row, t: t.update(return_code=False),
        lambda row, t: t.update(observables={}),
        lambda row, t: t.update(observables={"outputs": [True, 2]}),
        lambda row, t: t.update(metrics=[]),
        lambda row, t: t.update(wall_seconds=0),
        lambda row, t: t.update(elapsed_seconds=float("nan")),
        lambda row, t: t["process_resources"].update(scope="whole-host"),
        lambda row, t: t["process_resources"].update(peak_rss_kib=True),
        lambda row, t: t["process_resources"].update(user_cpu_seconds=-1),
        lambda row, t: t["process_resources"].update(system_cpu_seconds=float("inf")),
        lambda row, t: row["summary"]["baseline_seconds"].update(median=42),
        lambda row, t: row["summary"]["paired_baseline_over_candidate"].update(mad=0.1),
    ],
)
def test_trial_gate_rejects_forged_or_malformed_pairs(tmp_path, mutation):
    data, selected, entries, sources = result_fixture(tmp_path)
    row = data["results"][0]
    mutation(row, row["trials"][1])
    with pytest.raises(ValueError):
        ci.verify_result(data, selected, entries, sources, aa=True)


def test_exact_baseline_red_witness_is_not_a_speed_ratio(tmp_path):
    data, selected, entries, sources = result_fixture(tmp_path)
    sources["candidate"]["sha"] = "c" * 40
    sources["candidate"]["tree"] = "d" * 40
    data["provenance"]["candidate"] = deepcopy(sources["candidate"])
    witness = {"kind": "missing-record"}
    entries[0]["expected_baseline_failure"] = {
        "ordinary": {"source_sha": A, "failure_witness": witness}
    }
    row = data["results"][0]
    row["baseline_expected_failure"] = witness
    row["summary"]["paired_baseline_over_candidate"] = None
    row["summary"]["timing_policy"] = "correctness-only: unequal useful output, no speedup claim"
    for t in row["trials"]:
        if t["side"] == "baseline":
            t.update(
                oracle_ok=False,
                return_code=1,
                failure_witness=witness,
                observables={"outputs": [1]},
            )
        else:
            t["provenance"].update(
                source_sha=sources["candidate"]["sha"], tree=sources["candidate"]["tree"]
            )
    ci.verify_result(data, selected, entries, sources, aa=False)
    row["summary"]["paired_baseline_over_candidate"] = {"median": 2, "mad": 0}
    with pytest.raises(ValueError):
        ci.verify_result(data, selected, entries, sources, aa=False)
    row["summary"]["paired_baseline_over_candidate"] = None
    entries[0]["expected_baseline_failure"]["ordinary"]["source_sha"] = "e" * 40
    with pytest.raises(ValueError):
        ci.verify_result(data, selected, entries, sources, aa=False)


def test_parent_and_docs_require_tracked_modules_for_every_integrated_lane(monkeypatch, tmp_path):
    tracked = "tests/unit/test_perf_c01.py\ntests/integration/test_perf_p09_index.py"
    monkeypatch.setattr(ci, "git", lambda *args: tracked)
    selected = {"c01-null": ["ordinary"], "p09": ["ordinary"]}
    for kind in ("parent", "docs-operator", "docs-bench"):
        assert ci.lane_modules(tmp_path, kind, selected) == {
            "c01": [tmp_path / "tests/unit/test_perf_c01.py"],
            "p09": [tmp_path / "tests/integration/test_perf_p09_index.py"],
        }
        with pytest.raises(ValueError, match="without registered benchmark"):
            ci.lane_modules(tmp_path, kind, {"c01-null": ["ordinary"]})
        with pytest.raises(ValueError, match="missing focused test"):
            ci.lane_modules(tmp_path, kind, dict(selected, c02=["ordinary"]))
    assert set(ci.lane_modules(tmp_path, "c01", {"c01-null": ["ordinary"]})) == {"c01"}


def test_junit_requires_collection_from_every_mandatory_module(tmp_path):
    a, b = tmp_path / "tests/unit/test_perf_c01.py", tmp_path / "tests/unit/test_perf_c01_extra.py"
    path = tmp_path / "report.xml"
    path.write_text(
        '<testsuite><testcase name="one" file="tests/unit/test_perf_c01.py"/></testsuite>'
    )
    ci.junit_cases(path, [a], tmp_path)
    with pytest.raises(ValueError, match="zero tests"):
        ci.junit_cases(path, [a, b], tmp_path)
    path.write_text(
        '<testsuite><testcase file="tests/unit/test_perf_c01.py"/><testcase file="tests/unit/test_perf_c01_extra.py"><skipped/></testcase></testsuite>'
    )
    with pytest.raises(ValueError, match="skipped"):
        ci.junit_cases(path, [a, b], tmp_path)


def test_prepare_accepts_only_actual_two_parent_merge(tmp_path, monkeypatch):
    repo = tmp_path / "repo"

    def run(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    repo.mkdir()
    run("init", "-q", "-b", "integration")
    run("config", "user.name", "Fixture")
    run("config", "user.email", "fixture@example.invalid")
    run("commit", "--allow-empty", "-qm", "initial")
    run("checkout", "-qb", "candidate")
    run("commit", "--allow-empty", "-qm", "candidate")
    head = run("rev-parse", "HEAD")
    run("checkout", "-q", "integration")
    run("commit", "--allow-empty", "-qm", "integration")
    base = run("rev-parse", "HEAD")
    run("merge", "--no-ff", "-qm", "merged result", head)
    merge = run("rev-parse", "HEAD")
    data = event(ci.INTEGRATION, "perf/next-harness")
    data["pull_request"]["head"]["sha"] = head
    data["pull_request"]["base"]["sha"] = base
    ep = tmp_path / "event.json"
    ep.write_text(json.dumps(data))
    for k, v in {
        "GITHUB_EVENT_PATH": str(ep),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REPOSITORY": ci.REPO,
        "GITHUB_SHA": merge,
        "GITHUB_REF": "refs/pull/146/merge",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(k, v)
    tmp = tmp_path / "out"
    evidence = tmp / "evidence"
    evidence.mkdir(parents=True)
    ci.prepare(repo, tmp, evidence)
    ctx = json.loads((evidence / "context.json").read_text())
    assert ctx["pr_head"] == head and ctx["candidate"] == merge and ctx["baseline"] == base
    assert ci.git(tmp / "aa", "rev-parse", "HEAD") == base
    monkeypatch.setenv("GITHUB_SHA", head)
    with pytest.raises(ValueError, match="merge SHA"):
        ci.prepare(repo, tmp, evidence)
