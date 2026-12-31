"""Contract tests for the hosted, read-only PR benchmark gate."""

import json
import subprocess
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


def test_receipt_rejects_incomplete_wrong_sha_or_tree():
    selected = {"case-one": ["ordinary"]}
    receipt = {
        "schema_version": 1,
        "status": "passed",
        "errors": [],
        "config": {"warmups": 1, "reps": 7, "seed": 42},
        "provenance": {"baseline": {"sha": A, "tree": B}, "candidate": {"sha": A, "tree": B}},
        "results": [{"case": "case-one", "profile": "ordinary", "trials": list(range(16))}],
    }
    ci.verify_result(receipt, selected, A, A, aa=True)
    for key, value in [
        ("status", "failed"),
        ("errors", ["oops"]),
        ("results", []),
        ("results", [dict(receipt["results"][0], trials=[])]),
        ("results", receipt["results"] * 2),
    ]:
        with pytest.raises(ValueError):
            ci.verify_result(dict(receipt, **{key: value}), selected, A, A, aa=True)
    receipt["provenance"]["candidate"]["tree"] = "c" * 40
    with pytest.raises(ValueError):
        ci.verify_result(receipt, selected, A, A, aa=True)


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
