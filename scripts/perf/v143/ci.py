"""Read-only-to-GitHub harness bootstrap. Never run this as pull_request_target."""

import json
import os
import platform
import sys
from pathlib import Path

from compare import compare

from guard import PIN, TREE, checkout, classify, digest, git, need, pin, plan_contract

HERE = Path(__file__).resolve().parent


def put(path, obj):
    with path.open("x") as f:
        json.dump(obj, f, indent=2, sort_keys=True)


def source(path):
    top = Path(git(path, "rev-parse", "--show-toplevel")).resolve()
    need(
        top == path.resolve() and not git(path, "status", "--porcelain", "--untracked-files=all"),
        "wrong or dirty checkout",
    )
    return (git(path, "rev-parse", "HEAD"), git(path, "rev-parse", "HEAD^{tree}"))


def ctx(root):
    pin(root)
    env = {
        k: os.environ[v]
        for k, v in (
            ("event", "GITHUB_EVENT_NAME"),
            ("repo", "GITHUB_REPOSITORY"),
            ("ref", "GITHUB_REF"),
            ("sha", "GITHUB_SHA"),
        )
    }
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    cl = classify(event, env)
    d = checkout(root, cl, env["sha"])
    need(source(root) == (d["merge"], d["candidate_tree"]), "stale/dirty source")
    diff = git(root, "diff", "--name-only", d["base"], d["merge"]).splitlines()
    approved = plan_contract(root, d["merge"])
    if cl[0] == "child":
        need(plan_contract(root, d["base"]) == approved, "parent plan/map drift")
        need(
            cl[1] == ("H",),
            "reserved product packet lacks a reviewed case adapter; not benchmarked",
        )
        need(
            diff
            and all(
                p == ".github/workflows/perf-v143.yml" or p.startswith("scripts/perf/v143/")
                for p in diff
            ),
            "H child includes unowned paths",
        )
    else:
        # Until concrete recipes land, fail closed if integration includes unaccounted product changes.
        changed = git(root, "diff", "--name-only", PIN, d["merge"]).splitlines()

        def allowed(path):
            return path.startswith(("docs/", "scripts/perf/v143/")) or path in {
                "README.md",
                "CHANGELOG.md",
                ".github/workflows/perf-v143.yml",
            }

        need(
            all(allowed(p) for p in changed),
            "product/infrastructure changes require explicit reviewed recipes",
        )
    files = [p for p in HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    harness = {p.relative_to(HERE).as_posix(): digest(p.read_bytes()) for p in files}
    wf = ".github/workflows/perf-v143.yml"
    harness[wf] = digest((root / wf).read_bytes())
    d.update(
        workflow=wf,
        pr=event["number"],
        run=os.environ["GITHUB_RUN_ID"],
        attempt=os.environ["GITHUB_RUN_ATTEMPT"],
        approved_documents_sha256=approved,
        release_pin=PIN,
        release_tree=TREE,
        changed_paths=diff,
        harness_files_sha256=harness,
        harness_sha256=digest(json.dumps(harness, sort_keys=True).encode()),
        registered_work=list(cl[1]),
    )
    return d


def add_detached(root, folder, sha):
    git(
        root,
        "-c",
        "core.hooksPath=/dev/null",
        "worktree",
        "add",
        "--quiet",
        "--detach",
        str(folder),
        sha,
    )


def main():
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    tmp = Path(os.environ["RUNNER_TEMP"]).resolve() / "perf-v143"
    ev = tmp / "evidence"
    d = ctx(root)
    if sys.argv[1:] == ["prepare"]:
        tmp.mkdir()
        ev.mkdir()
        put(ev / "context.json", d)
        add_detached(root, tmp / "baseline", d["baseline"])
        add_detached(root, tmp / "anchor", PIN)
        if d["registered_work"] == ["H"]:
            add_detached(root, tmp / "anchor-b", PIN)
        return
    need(sys.argv[1:] == ["run"], "unknown mode")
    need(
        json.loads((ev / "context.json").read_text()) == d,
        "event/refs/recipe drift between prepare and run",
    )
    need(
        source(tmp / "baseline") == (d["baseline"], d["baseline_tree"])
        and source(tmp / "anchor") == (PIN, TREE)
        and (d["registered_work"] != ["H"] or source(tmp / "anchor-b") == (PIN, TREE)),
        "comparison inputs stale",
    )
    put(
        ev / "runner.json",
        {
            "platform": platform.platform(),
            "arch": platform.machine(),
            "python": sys.version,
            "entry": "tram run local synthetic pipeline",
            "timing": "entry elapsed and full subprocess separate; small sample p95/p99 not inferred",
            "memory": "own CLI process only; RSS high-water KiB, PSS requested at 25ms; no process-tree bound",
            "release_pin": PIN,
            "declared_profiles": ["ordinary", "adverse", "small"],
        },
    )
    if d["registered_work"] == ["H"]:
        compare(
            dict(A=tmp / "anchor", B=tmp / "anchor-b"),
            dict(A=(PIN, TREE), B=(PIN, TREE)),
            ev / "anchor-aa.json",
            tmp,
            profiles=("ordinary",),
            seeds=(42,),
        )
    compare(
        dict(A=tmp / "baseline", B=root),
        dict(A=source(tmp / "baseline"), B=source(root)),
        ev / "merged-bootstrap.json",
        tmp,
        profiles=("ordinary", "adverse", "small"),
        seeds=(42,),
    )
    # Additional independent seeds on the mixed typed/native output case; separate raw sets, never pool to hide regression.
    compare(
        dict(A=tmp / "baseline", B=root),
        dict(A=source(tmp / "baseline"), B=source(root)),
        ev / "confirmation.json",
        tmp,
        profiles=("adverse",),
        seeds=(143, 1143),
    )
    need(
        ctx(root) == d
        and source(tmp / "baseline") == (d["baseline"], d["baseline_tree"])
        and source(tmp / "anchor") == (PIN, TREE)
        and (d["registered_work"] != ["H"] or source(tmp / "anchor-b") == (PIN, TREE)),
        "end-of-run source drift",
    )
    put(
        ev / "complete.json",
        {
            "status": "H-bootstrap-only",
            "reports": {p.name: digest(p.read_bytes()) for p in ev.glob("*.json*")},
        },
    )


if __name__ == "__main__":
    main()
