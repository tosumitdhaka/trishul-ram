"""Hosted, synthetic performance gate: validate event, exact Git trees and receipts."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import re
import statistics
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
    require(
        all(k in registry and {"ordinary", "large"} <= set(registry[k]) for k in CONTROLS),
        "missing mandatory bootstrap control/profile",
    )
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


def registry_entries() -> list:
    return json.loads(
        subprocess.check_output(
            [sys.executable, str(HERE / "case_runner.py"), "--list-cases"], text=True, timeout=60
        )
    )


def committed_adapters(candidate: Path) -> list[str]:
    return [
        Path(p).name
        for p in git(candidate, "ls-files", "--", "scripts/perf/candidate/case_*.py").splitlines()
    ]


def mandatory_cases(data: dict, candidate: Path, entries: list) -> dict[str, list[str]]:
    return select_cases(data["kind"], entries, committed_adapters(candidate))


def junit_cases(
    path: Path, required: list[Path] | None = None, candidate: Path | None = None
) -> list:
    # This is generated locally by pytest, not read from the event payload.
    cases = ET.parse(path).getroot().findall(".//testcase")
    require(
        bool(cases)
        and not any(t.find(s) is not None for t in cases for s in ("error", "failure", "skipped")),
        "mandatory tests missing, skipped or failed",
    )
    if required is not None:
        # xunit1 produces the source-relative file field for each collected case.
        files = {t.get("file") for t in cases}
        require(
            candidate is not None
            and all(p.relative_to(candidate).as_posix() in files for p in required),
            "at least one mandatory module collected zero tests",
        )
    return cases


def negative_evidence(
    path: Path, required: list[Path] | None = None, candidate: Path | None = None
) -> None:
    cases = junit_cases(path, required, candidate)
    names = {t.get("name") for t in cases}
    require(
        all(f"test_consumer_oracle_rejects_false_success[{n}]" in names for n in NEGATIVES),
        "mandatory negative oracles did not run",
    )


def lane_modules(candidate: Path, kind: str, selected: dict) -> dict[str, list[Path]]:
    # Only the committed merged tree can supply lane tests; untracked scratch
    # files cannot satisfy the gate. Derive required lanes from each selected
    # adapter, including all integrated lanes when reviewing parent/docs.
    required = {
        lane for lane in LANES if any(k == lane or k.startswith(lane + "-") for k in selected)
    }
    tracked = git(candidate, "ls-files", "--", "tests/unit", "tests/integration").splitlines()
    modules = {}
    for lane in LANES:
        matched = [
            candidate / p
            for p in tracked
            if re.fullmatch(rf"tests/(?:unit|integration)/test_perf_{lane}(?:_[a-z0-9_]+)?\.py", p)
        ]
        if lane in required:
            require(bool(matched), f"missing focused test module for {lane}")
            modules[lane] = sorted(matched)
        elif kind in ("parent", "docs-operator", "docs-bench"):
            require(not matched, f"tracked focused tests without registered benchmark for {lane}")
    return modules


def run_tests(candidate: Path, evidence: Path) -> None:
    ctx = json.loads((evidence / "context.json").read_text())
    selected = mandatory_cases(ctx, candidate, registry_entries())
    required = [
        candidate / "tests/unit" / ("test_perf_candidate_" + part + ".py")
        for part in ("oracle", "compare", "ci")
    ]

    def run(name, modules):
        receipt = evidence / (name + ".xml")
        require(
            not receipt.exists() and all(p.is_file() for p in modules),
            "missing tests or stale receipt",
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                *map(str, modules),
                "-q",
                "-p",
                "no:cacheprovider",
                "-o",
                "junit_family=xunit1",
                "--junitxml",
                str(receipt),
            ],
            cwd=candidate,
            check=True,
        )
        return receipt

    negative_evidence(run("mandatory-tests", required), required, candidate)
    for lane, modules in lane_modules(candidate, ctx["kind"], selected).items():
        junit_cases(run(f"mandatory-{lane}-tests", modules), modules, candidate)


def canonical(value) -> str:
    # Typed JSON equality: True must not compare equal to 1, etc.
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def numeric(x, *, positive=False) -> bool:
    return type(x) in (int, float) and math.isfinite(x) and (x > 0 if positive else x >= 0)


def baseline_witness(entry: dict, profile: str, sha: str):
    detail = (entry["expected_baseline_failure"] or {}).get(profile)
    if detail and sha in detail.get("source_shas", [detail.get("source_sha")]):
        require(
            isinstance(detail["failure_witness"], dict) and bool(detail["failure_witness"]),
            "empty baseline witness",
        )
        return detail["failure_witness"]
    return None


def verify_result(data: dict, selected: dict, entries: list, sources: dict, *, aa: bool) -> None:
    require(
        data.get("schema_version") == 1
        and data.get("status") == "passed"
        and data.get("errors") == []
        and "current_trial" not in data,
        "benchmark did not provide a clean receipt",
    )
    provenance, config = data["provenance"], data["config"]
    require(
        all(provenance[side] == sources[side] for side in ("baseline", "candidate")),
        "stale source checkout",
    )
    require(
        isinstance(provenance["harness_sha256"], str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", provenance["harness_sha256"])),
        "invalid harness fingerprint",
    )
    require(
        all(
            SHA.fullmatch(sources[k]["tree"]) and SHA.fullmatch(sources[k]["sha"])
            for k in ("baseline", "candidate")
        ),
        "invalid result tree or SHA",
    )
    require(
        sources["baseline"]["path"] != sources["candidate"]["path"], "source paths must be distinct"
    )
    if aa:
        require(
            sources["baseline"]["sha"] == sources["candidate"]["sha"]
            and sources["baseline"]["tree"] == sources["candidate"]["tree"],
            "A/A tree mismatch",
        )
    require(data["environment"]["sys_platform"].startswith("linux"), "not a Linux benchmark")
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
    declarations = {entry["id"]: entry for entry in entries}
    order = [
        (side, phase, pair)
        for phase, count in (("warmup", 1), ("timed", 7))
        for pair in range(count)
        for side in (("baseline", "candidate") if pair % 2 == 0 else ("candidate", "baseline"))
    ]

    def check_desc(desc, values):
        med = statistics.median(values)
        mad = statistics.median(abs(x - med) for x in values)
        require(
            set(desc) == {"median", "mad"}
            and all(numeric(desc[k]) for k in desc)
            and math.isclose(desc["median"], med, rel_tol=1e-12, abs_tol=0.0)
            and math.isclose(desc["mad"], mad, rel_tol=1e-12, abs_tol=0.0),
            "summary does not match raw trials",
        )

    for row in rows:
        witness = baseline_witness(
            declarations[row["case"]], row["profile"], sources["baseline"]["sha"]
        )
        require(
            canonical(row["baseline_expected_failure"]) == canonical(witness)
            and (witness is None or sources["baseline"]["tree"] != sources["candidate"]["tree"]),
            "unexpected baseline witness or A/A baseline exception",
        )
        trials = row["trials"]
        require(
            [(t["side"], t["phase"], t["pair"]) for t in trials] == order
            and all(type(t["pair"]) is int for t in trials),
            "missing, duplicate or out-of-order trial",
        )
        by_side: dict[str, list] = {"baseline": [], "candidate": []}
        stable = {}
        for trial in trials:
            side = trial["side"]
            src = sources[side]
            root = Path(src["path"])
            p = trial["provenance"]
            require(
                p["source_root"] == src["path"]
                and p["source_sha"] == src["sha"]
                and p["tree"] == src["tree"]
                and Path(p["import_path"]).is_absolute()
                and Path(p["import_path"]).resolve() == (root / "tram/__init__.py").resolve(),
                "stale trial SHA/tree/import provenance",
            )
            require(
                numeric(trial["elapsed_seconds"], positive=True)
                and numeric(trial["wall_seconds"], positive=True),
                "invalid trial duration",
            )
            expect_red = side == "baseline" and witness is not None
            require(
                trial["oracle_ok"] is (not expect_red)
                and type(trial["return_code"]) is int
                and trial["return_code"] == int(expect_red)
                and canonical(trial["failure_witness"])
                == canonical(witness if expect_red else None),
                "trial did not satisfy exact oracle/witness",
            )
            require(
                isinstance(trial["observables"], dict)
                and bool(trial["observables"])
                and isinstance(trial["metrics"], dict),
                "invalid observable or metric evidence",
            )
            canonical(trial["metrics"])
            key = canonical(trial["observables"])
            require(stable.setdefault(side, key) == key, f"{side} observable drift")
            resources = trial["process_resources"]
            require(
                isinstance(resources, dict)
                and set(resources)
                == {"scope", "peak_rss_kib", "user_cpu_seconds", "system_cpu_seconds"}
                and resources["scope"] == "whole-runner-process-only"
                and type(resources["peak_rss_kib"]) is int
                and resources["peak_rss_kib"] > 0
                and numeric(resources["user_cpu_seconds"])
                and numeric(resources["system_cpu_seconds"]),
                "invalid Linux resource measurement or units",
            )
            if trial["phase"] == "timed":
                by_side[side].append(trial["elapsed_seconds"])
        require(
            witness is not None or stable["baseline"] == stable["candidate"],
            "paired consumer output mismatch",
        )
        summary = row["summary"]
        check_desc(summary["baseline_seconds"], by_side["baseline"])
        check_desc(summary["candidate_seconds"], by_side["candidate"])
        if witness is not None:
            require(
                summary["paired_baseline_over_candidate"] is None
                and summary["timing_policy"]
                == "correctness-only: unequal useful output, no speedup claim",
                "a broken baseline is not comparable throughput",
            )
        else:
            require(
                summary["timing_policy"]
                == "advisory; inspect medians, MAD, counters, controls and receipts",
                "unexpected timing policy",
            )
            check_desc(
                summary["paired_baseline_over_candidate"],
                [a / b for a, b in zip(by_side["baseline"], by_side["candidate"], strict=True)],
            )


def run_bench(candidate: Path, tmp: Path, evidence: Path) -> None:
    ctx = json.loads((evidence / "context.json").read_text())
    entries = registry_entries()
    selected = mandatory_cases(ctx, candidate, entries)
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
        sources = {
            "baseline": {
                "path": str(baseline.resolve()),
                "sha": ctx["baseline"],
                "tree": ctx["baseline_tree"],
            },
            "candidate": {
                "path": str(target.resolve()),
                "sha": target_sha,
                "tree": ctx["baseline_tree"] if aa else ctx["candidate_tree"],
            },
        }
        verify_result(data, selected, entries, sources, aa=aa)
        prov = data["provenance"]
        require(
            prov["pr_base"] == (None if aa else ctx["pr_base"])
            and prov["pr_head"] == (None if aa else ctx["pr_head"])
            and prov["merge_base"] == (ctx["baseline"] if aa else ctx["merge_base"]),
            "stale PR ancestry",
        )
        # Recompute the frozen harness fingerprint rather than accepting a
        # syntactically valid but unrelated digest.
        paths = [
            p
            for p in HERE.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        ]
        legacy = HERE.parent / "microbench"
        paths.extend(legacy / n for n in ("bench_e2e.py", "corpus.py") if (legacy / n).is_file())
        hashes = {
            str(p.relative_to(HERE.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(paths)
        }
        require(
            prov["harness_sha256"] == hashlib.sha256(canonical(hashes).encode()).hexdigest(),
            "stale harness fingerprint",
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
