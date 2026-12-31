"""Hosted, synthetic performance gate: validate event, exact Git trees and receipts."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

REPO = "tosumitdhaka/trishul-ram"
INTEGRATION = "perf/next-release"
BASELINE = "d245811f754d62e2b69b4bd6698c09e2c7ebe1ce"
LANES = tuple([f"c{i:02d}" for i in range(1, 6)] + [f"p{i:02d}" for i in range(6, 14)])
CONTROLS = ("pipeline-csv", "pipeline-json")
NEGATIVES = {"corrupt", "drop", "duplicate", "stale", "failed", "skipped"}
SHA = re.compile(r"[0-9a-f]{40}")
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
HERE = Path(__file__).resolve().parent


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def classify(event: dict, repository: str, event_name: str) -> tuple[str, str, str]:
    """Keep release tags, forks, unknown lanes, and untrusted ref text out."""
    require(event_name == "pull_request" and repository == REPO, "unexpected repository/event")
    pr = event["pull_request"]
    base, head = pr["base"], pr["head"]
    require(all(x["repo"]["full_name"] == REPO for x in (base, head)), "fork rejected")
    if base["ref"] == "main" and head["ref"] == INTEGRATION:
        kind = "parent"
    else:
        require(base["ref"] == INTEGRATION, "unexpected base")
        m = re.fullmatch(r"perf/next-([a-z0-9]+(?:-[a-z0-9]+)*)", head["ref"])
        require(m is not None, "unexpected head")
        suffix = m.group(1)
        if suffix in ("harness", "docs-operator", "docs-bench"):
            kind = suffix
        else:
            kind = suffix.split("-")[0]
            require(kind in LANES, "unplanned lane")
    for obj in (base, head):
        require(
            isinstance(obj["sha"], str) and bool(SHA.fullmatch(obj["sha"])), "invalid event SHA"
        )
    return kind, base["sha"], head["sha"]


def write(path: Path, obj: object) -> None:
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def prepare(candidate: Path, tmp: Path, evidence: Path) -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    kind, base, head = classify(
        event, os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_EVENT_NAME"]
    )
    tested = os.environ["GITHUB_SHA"]
    require(
        bool(SHA.fullmatch(tested)) and git(candidate, "rev-parse", "HEAD") == tested,
        "not event merge SHA",
    )
    require(
        git(candidate, "show", "-s", "--format=%P", tested).split() == [base, head],
        "merge parents do not match event",
    )
    require(
        os.environ["GITHUB_REF"] == f"refs/pull/{event['number']}/merge",
        "not pull-request merged result",
    )
    mb = git(candidate, "merge-base", base, head)
    baseline = BASELINE if kind == "parent" else base
    if kind == "parent":
        subprocess.run(
            ["git", "-C", str(candidate), "merge-base", "--is-ancestor", baseline, base], check=True
        )
    baseline_dir = tmp / "baseline"
    git(
        candidate,
        "-c",
        "core.hooksPath=/dev/null",
        "worktree",
        "add",
        "--quiet",
        "--detach",
        str(baseline_dir),
        baseline,
    )
    if kind == "harness":
        git(
            candidate,
            "-c",
            "core.hooksPath=/dev/null",
            "worktree",
            "add",
            "--quiet",
            "--detach",
            str(tmp / "aa"),
            baseline,
        )
    write(
        evidence / "context.json",
        {
            "kind": kind,
            "pr": event["number"],
            "pr_base": base,
            "pr_head": head,
            "merge_base": mb,
            "baseline": baseline,
            "candidate": tested,
            "baseline_tree": git(baseline_dir, "rev-parse", "HEAD^{tree}"),
            "candidate_tree": git(candidate, "rev-parse", "HEAD^{tree}"),
            "run_id": os.environ["GITHUB_RUN_ID"],
            "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        },
    )


def select_cases(kind: str, entries: list, paths: list[str]) -> dict[str, list[str]]:
    require(isinstance(entries, list) and bool(entries), "missing registry")
    registry = {}
    for entry in entries:
        k, profiles = entry["id"], entry["profiles"]
        require(
            isinstance(k, str) and bool(SLUG.fullmatch(k)) and k not in registry,
            "invalid or duplicate case",
        )
        require(
            isinstance(profiles, list)
            and bool(profiles)
            and all(isinstance(s, str) and bool(SLUG.fullmatch(s)) for s in profiles)
            and len(set(profiles)) == len(profiles),
            "invalid profiles",
        )
        registry[k] = profiles
    require(all(k in registry for k in CONTROLS), "missing mandatory bootstrap control")
    for lane in LANES:
        if any(re.fullmatch(rf"case_{lane}(?:_[a-z0-9_]+)?\.py", p) for p in paths):
            require(
                any(k == lane or k.startswith(lane + "-") for k in registry),
                f"missing registered adapter: {lane}",
            )
    if kind in ("parent", "docs-operator", "docs-bench"):
        return registry
    selected = dict((k, registry[k]) for k in CONTROLS)
    if kind != "harness":
        subset = {k: v for k, v in registry.items() if k == kind or k.startswith(kind + "-")}
        require(kind in LANES and bool(subset), f"missing mandatory case for {kind}")
        selected.update(subset)
    return selected


def negative_evidence(path: Path) -> None:
    # This is generated locally by pytest, not read from the event payload.
    cases = ET.parse(path).getroot().findall(".//testcase")
    require(
        bool(cases)
        and not any(t.find(s) is not None for t in cases for s in ("error", "failure", "skipped")),
        "mandatory tests missing, skipped or failed",
    )
    names = {t.get("name") for t in cases}
    require(
        all(f"test_consumer_oracle_rejects_false_success[{n}]" in names for n in NEGATIVES),
        "mandatory negative oracles did not run",
    )


def run_tests(candidate: Path, evidence: Path) -> None:
    kind = json.loads((evidence / "context.json").read_text())["kind"]
    required = [
        candidate / "tests/unit" / ("test_perf_candidate_" + part + ".py")
        for part in ("oracle", "compare", "ci")
    ]
    if kind in LANES:
        extra = [
            p
            for d in ["unit", "integration"]
            for p in (candidate / "tests" / d).glob(f"test_perf_{kind}*.py")
            if re.fullmatch(rf"test_perf_{kind}(?:_[a-z0-9_]+)?\.py", p.name)
        ]
        require(bool(extra), f"missing focused test module for {kind}")
        required += sorted(extra)
    receipt = evidence / "mandatory-tests.xml"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *map(str, required),
            "-q",
            "-p",
            "no:cacheprovider",
            "--junitxml",
            str(receipt),
        ],
        cwd=candidate,
        check=True,
    )
    negative_evidence(receipt)


def verify_result(data: dict, selected: dict, base: str, cand: str, *, aa: bool) -> None:
    require(
        data.get("schema_version") == 1
        and data.get("status") == "passed"
        and data.get("errors") == [],
        "benchmark did not provide a clean receipt",
    )
    provenance, config = data["provenance"], data["config"]
    require(
        provenance["baseline"]["sha"] == base and provenance["candidate"]["sha"] == cand,
        "stale result SHA",
    )
    require(
        all(SHA.fullmatch(provenance[k]["tree"]) for k in ("baseline", "candidate")),
        "invalid result tree",
    )
    if aa:
        require(
            base == cand and provenance["baseline"]["tree"] == provenance["candidate"]["tree"],
            "A/A tree mismatch",
        )
    require(
        config["warmups"] == 1 and config["reps"] == 7 and config["seed"] == 42,
        "unexpected trial config",
    )
    expected = {(k, p) for k, profiles in selected.items() for p in profiles}
    rows = data["results"]
    require(
        len(rows) == len(expected) and {(r["case"], r["profile"]) for r in rows} == expected,
        "missing profiles",
    )
    require(all(len(r["trials"]) == 16 for r in rows), "missing warmup/timed observations")


def run_bench(candidate: Path, tmp: Path, evidence: Path) -> None:
    ctx = json.loads((evidence / "context.json").read_text())
    entries = json.loads(
        subprocess.check_output(
            [sys.executable, str(HERE / "case_runner.py"), "--list-cases"], text=True
        )
    )
    selected = select_cases(ctx["kind"], entries, [p.name for p in HERE.glob("case_*.py")])
    write(evidence / "selected-cases.json", selected)
    baseline = tmp / "baseline"

    def paired(label, target, target_sha, aa):
        output = evidence / f"{label}.json"
        require(not output.exists(), "stale report before run")
        cmd = [
            sys.executable,
            str(HERE / "compare.py"),
            "--baseline",
            str(baseline),
            "--candidate",
            str(target),
            "--out",
            str(output),
            "--seed",
            "42",
            "--warmups",
            "1",
            "--reps",
            "7",
            "--expected-base",
            ctx["baseline"],
            "--expected-head",
            target_sha,
        ]
        if not aa:
            cmd += [
                "--pr-base",
                ctx["pr_base"],
                "--pr-head",
                ctx["pr_head"],
                "--expected-merge-base",
                ctx["merge_base"],
            ]
        for case in selected:
            cmd += ["--case", case]
        subprocess.run(cmd, check=True)
        data = json.loads(output.read_text())
        verify_result(data, selected, ctx["baseline"], target_sha, aa=aa)
        prov = data["provenance"]
        require(prov["baseline"]["tree"] == ctx["baseline_tree"], "stale base tree")
        require(
            prov["candidate"]["tree"] == (ctx["baseline_tree"] if aa else ctx["candidate_tree"]),
            "stale candidate tree",
        )

    if ctx["kind"] == "harness":
        paired("bootstrap-aa", tmp / "aa", ctx["baseline"], True)
    paired("comparison", candidate, ctx["candidate"], False)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", choices=("prepare", "tests", "bench", "dependencies"))
    args = ap.parse_args()
    candidate = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    tmp = Path(os.environ["RUNNER_TEMP"]).resolve() / "tram-perf"
    evidence = tmp / "evidence"
    evidence.mkdir(exist_ok=True, parents=True)
    if args.action == "prepare":
        prepare(candidate, tmp, evidence)
    elif args.action == "tests":
        run_tests(candidate, evidence)
    elif args.action == "bench":
        run_bench(candidate, tmp, evidence)
    else:
        from importlib import import_module

        for module in [
            "pyarrow",
            "google.protobuf",
            "grpc_tools",
            "sqlalchemy",
            "pytest",
            "orjson",
        ]:
            import_module(module)
        report = json.loads((tmp / "pip-report.json").read_text())
        write(
            evidence / "dependencies.json",
            {
                "python": sys.version,
                "installed": sorted(
                    (d.metadata["Name"], d.version) for d in importlib.metadata.distributions()
                ),
                "resolved": [
                    {
                        "name": i["metadata"]["name"],
                        "version": i["metadata"]["version"],
                        "hashes": i.get("download_info", {})
                        .get("archive_info", {})
                        .get("hashes", {}),
                    }
                    for i in report["install"]
                ],
            },
        )


if __name__ == "__main__":
    main()
