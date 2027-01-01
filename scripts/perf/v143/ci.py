"""Read-only-to-GitHub harness bootstrap. Never run this as pull_request_target."""

import importlib
import json
import os
import platform
import sys
from pathlib import Path

from auth_gate import verify_auth
from compare import compare
from guard import PIN, TREE, checkout, classify, digest, git, need, pin, plan_contract
from recipes import ADAPTERS, extras, route, select
from slots_gate import verify_slots
from window_gate import verify_window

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
    diff = git(root, "diff", "--name-only", "--no-renames", d["base"], d["merge"]).splitlines()
    approved = plan_contract(root, d["merge"])
    changed = git(root, "diff", "--name-only", "--no-renames", PIN, d["merge"]).splitlines()
    if cl[0] == "child":
        need(plan_contract(root, d["base"]) == approved, "parent plan/map drift")
    active = select(cl[0], cl[1], diff, changed, root)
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
        active_adapters=active,
        dependency_extras=extras(active),
        standard_adapters=route(active, "standard"),
        delegated_adapters=route(active, "auth-postgres"),
        delegated_job="auth-postgres" if route(active, "auth-postgres") else None,
    )
    partial = {
        p: {"packet": ADAPTERS[p]["packet"], "scope": ADAPTERS[p]["scope"]}
        for p in active
        if "scope" in ADAPTERS[p]
    }
    if partial:
        d["packet_scopes"] = partial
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


def lane_scope(d, lane):
    chosen = route(d["active_adapters"], lane)
    if lane == "auth-postgres":
        need(chosen == ["AUTH"], "AUTH service job not applicable; no false green")
    return {"lane": lane, "adapters": chosen, "extras": extras(d["active_adapters"], lane)}


def run_adapters(d, lane, baseline, root, anchor, ev, tmp):
    selected = lane_scope(d, lane)["adapters"]
    gates = {}
    for packet in selected:
        spec = ADAPTERS[packet]
        module = importlib.import_module(spec["module"])
        module.run(baseline, root, anchor, ev, tmp, d)
        need(
            (ev / spec["receipt"]).is_file(),
            "adapter failed to produce required completion receipt: " + packet,
        )
        if packet == "WINDOW":
            gates["window_receipt_gate"] = verify_window(ev, d, root)
        elif packet == "SLOTS-ID":
            gates["slots_id_receipt_gate"] = verify_slots(ev, d, baseline, root, anchor)
    if lane == "auth-postgres":
        return selected, verify_auth(ev, d)
    return selected, gates or None


def still_bound(root, tmp, d):
    need(
        ctx(root) == d
        and source(tmp / "baseline") == (d["baseline"], d["baseline_tree"])
        and source(tmp / "anchor") == (PIN, TREE)
        and (d["registered_work"] != ["H"] or source(tmp / "anchor-b") == (PIN, TREE)),
        "end-of-run source drift",
    )


def main():
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    tmp = Path(os.environ["RUNNER_TEMP"]).resolve() / "perf-v143"
    ev = tmp / "evidence"
    d = ctx(root)
    command = sys.argv[1:]
    need(command in (["prepare"], ["prepare-auth"], ["run"], ["auth"]), "unknown mode")
    lane = "auth-postgres" if command in (["prepare-auth"], ["auth"]) else "standard"
    scope = lane_scope(d, lane)
    if command in (["prepare"], ["prepare-auth"]):
        tmp.mkdir()
        ev.mkdir()
        put(ev / "context.json", d)
        put(ev / "job-scope.json", scope)
        (tmp / "extras.txt").write_text(scope["extras"] + "\n")
        add_detached(root, tmp / "baseline", d["baseline"])
        add_detached(root, tmp / "anchor", PIN)
        if d["registered_work"] == ["H"]:
            add_detached(root, tmp / "anchor-b", PIN)
        return
    need(
        json.loads((ev / "context.json").read_text()) == d
        and json.loads((ev / "job-scope.json").read_text()) == scope,
        "event/refs/recipe or prepared runner-lane drift",
    )
    still_bound(root, tmp, d)
    if command == ["auth"]:
        selected, report = run_adapters(d, lane, tmp / "baseline", root, tmp / "anchor", ev, tmp)
        still_bound(root, tmp, d)
        put(
            ev / "auth-complete.json",
            {
                "status": "dedicated-auth-contract-and-receipts-only",
                "active_adapters": selected,
                "gate": report,
                "reports": {p.name: digest(p.read_bytes()) for p in ev.iterdir() if p.is_file()},
            },
        )
        return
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
    executed, receipt_gates = run_adapters(
        d, lane, tmp / "baseline", root, tmp / "anchor", ev, tmp
    )
    still_bound(root, tmp, d)
    delegated = d["delegated_adapters"]
    put(
        ev / "complete.json",
        {
            "status": "bootstrap-and-standard-only; dedicated AUTH job required"
            if delegated
            else "scoped-adapters-and-bootstrap"
            if executed
            else "H-bootstrap-only",
            "active_adapters": executed,
            "selected_adapters": d["active_adapters"],
            "delegated_adapters": delegated,
            "required_delegated_job": d["delegated_job"],
            **(receipt_gates or {}),
            "reports": {p.name: digest(p.read_bytes()) for p in ev.iterdir() if p.is_file()},
        },
    )


if __name__ == "__main__":
    main()
