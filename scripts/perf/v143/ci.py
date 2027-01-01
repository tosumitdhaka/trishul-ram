"""Read-only-to-GitHub harness bootstrap. Never run this as pull_request_target."""

import importlib
import json
import os
import platform
import sys
from pathlib import Path

from auth_gate import verify_auth
from compare import compare
from frontier_gate import verify_frontier
from guard import PIN, TREE, checkout, classify, digest, git, need, pin, plan_contract
from recipes import ADAPTERS, DEDICATED, S3_ADVISORY, extras, route, s3_advisory_extras, select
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
    standard = route(active, "standard")
    delegated = {lane: route(active, lane) for lane in DEDICATED if route(active, lane)}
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
        standard_adapters=standard,
        delegated_adapters=[p for p in active if p not in standard],
        delegated_jobs=delegated,
    )
    if s3_profile := s3_advisory_extras(active):
        d["standard_s3_advisory_extras"] = s3_profile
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
    if lane in DEDICATED:
        need(
            chosen == [DEDICATED[lane]],
            DEDICATED[lane] + " dedicated job not applicable; no false green",
        )
    result = {"lane": lane, "adapters": chosen, "extras": extras(d["active_adapters"], lane)}
    if lane == "standard" and (profile := s3_advisory_extras(d["active_adapters"])):
        result["s3_advisory_extras"] = profile
    return result


def run_adapters(d, lane, baseline, root, anchor, ev, tmp, *, advisory=False):
    selected = lane_scope(d, lane)["adapters"]
    if advisory:
        need(lane == "standard" and S3_ADVISORY in selected, "S3 advisory substep not selected")
        selected = [S3_ADVISORY]
    elif lane == "standard":
        selected = [p for p in selected if p != S3_ADVISORY]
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
        elif packet == S3_ADVISORY:
            gates["s3_advisory_receipt_gate"] = module.verify_s3_advisory(
                ev, d, baseline, root, anchor
            )
    if lane == "auth-postgres":
        return selected, verify_auth(ev, d)
    if lane == "frontier-linux":
        return selected, verify_frontier(ev, d, root)
    return selected, gates or None


def still_bound(root, tmp, d):
    need(
        ctx(root) == d
        and source(tmp / "baseline") == (d["baseline"], d["baseline_tree"])
        and source(tmp / "anchor") == (PIN, TREE)
        and (d["registered_work"] != ["H"] or source(tmp / "anchor-b") == (PIN, TREE)),
        "end-of-run source drift",
    )


CORE = "standard-core-complete.json"
COMPLETE = "complete.json"
S3_FOLLOWUP = {CORE, COMPLETE, "s3-pip.json", "s3-controls.log", "s3-advisory-complete.json"}


def report_hashes(ev, *, core=False, final=False):
    files = sorted(ev.rglob("*") if core else ev.iterdir())
    if core:
        need(not any(p.is_symlink() for p in files), "symlink in core evidence")
    result = {}
    for p in files:
        name = p.relative_to(ev).as_posix()
        if core and (name in S3_FOLLOWUP or name.startswith("s3-advisory/")):
            continue
        if final and name == COMPLETE:
            continue
        if p.is_file():
            result[name] = digest(p.read_bytes())
    return result


def standard_contract(d, executed, *, pending=False):
    delegated = d["delegated_adapters"]
    status = (
        "standard-core-and-bootstrap; selected S3 advisory substep required"
        if pending
        else "bootstrap-and-standard-only; all listed dedicated jobs required"
        if delegated
        else "scoped-adapters-and-bootstrap"
        if executed
        else "H-bootstrap-only"
    )
    result = {
        "status": status,
        "active_adapters": executed,
        "selected_adapters": d["active_adapters"],
        "delegated_adapters": delegated,
        "required_delegated_jobs": d["delegated_jobs"],
    }
    if pending:
        result["pending_adapters"] = [S3_ADVISORY]
    return result


def standard_core(d, ev):
    need(S3_ADVISORY in d["standard_adapters"], "unselected S3 advisory substep")
    path = ev / CORE
    need(path.is_file() and not path.is_symlink(), "missing core evidence before S3 advisory")
    core = json.loads(path.read_text())
    ordinary = [p for p in d["standard_adapters"] if p != S3_ADVISORY]
    expected = standard_contract(d, ordinary, pending=True)
    need(all(core.get(k) == v for k, v in expected.items()), "wrong standard core scope")
    need(core.get("reports") == report_hashes(ev, core=True), "standard core evidence drift")
    return core


def s3_controls_ok(ev):
    controls = ev / "s3-controls.log"
    need(controls.is_file() and not controls.is_symlink(), "missing S3 advisory controls")
    log = controls.read_text()
    need("Ran 5 tests" in log and log.rstrip().endswith("OK"), "S3 advisory controls did not pass")


def verify_standard_completion(d, baseline, root, anchor, ev):
    path = ev / COMPLETE
    need(path.is_file() and not path.is_symlink(), "missing complete standard evidence")
    complete = json.loads(path.read_text())
    expected = standard_contract(d, d["standard_adapters"])
    need(
        all(complete.get(k) == v for k, v in expected.items())
        and "pending_adapters" not in complete,
        "incomplete standard adapter census",
    )
    need(complete.get("reports") == report_hashes(ev, final=True), "standard final evidence drift")
    if S3_ADVISORY in d["standard_adapters"]:
        standard_core(d, ev)
        s3_controls_ok(ev)
        module = importlib.import_module(ADAPTERS[S3_ADVISORY]["module"])
        gate = module.verify_s3_advisory(ev, d, baseline, root, anchor)
        need(
            complete.get("s3_advisory_receipt_gate") == gate,
            "missing or stale actual S3 advisory gate",
        )
    else:
        need(
            not (ev / CORE).exists()
            and not (ev / ADAPTERS[S3_ADVISORY]["receipt"]).exists()
            and "s3_advisory_receipt_gate" not in complete,
            "unexpected S3 advisory completion for inactive scope",
        )


def complete_s3(d, baseline, root, anchor, ev, tmp):
    need(not (ev / COMPLETE).exists(), "premature standard completion before S3 advisory")
    core = standard_core(d, ev)
    s3_controls_ok(ev)
    selected, gates = run_adapters(d, "standard", baseline, root, anchor, ev, tmp, advisory=True)
    need(
        selected == [S3_ADVISORY] and gates and "s3_advisory_receipt_gate" in gates,
        "missing S3 advisory readback",
    )
    still_bound(root, tmp, d)
    need(standard_core(d, ev) == core, "core evidence changed during S3 advisory")
    result = dict(core)
    result.pop("pending_adapters")
    result.update(standard_contract(d, [*core["active_adapters"], *selected]))
    need(result["active_adapters"] == d["standard_adapters"], "standard adapter order drift")
    result.update(gates, reports=report_hashes(ev))
    put(ev / COMPLETE, result)


def main():
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    tmp = Path(os.environ["RUNNER_TEMP"]).resolve() / "perf-v143"
    ev = tmp / "evidence"
    d = ctx(root)
    command = sys.argv[1:]
    lanes = {
        "prepare": "standard",
        "run": "standard",
        "s3-profile": "standard",
        "s3-advisory": "standard",
        "verify-standard": "standard",
        "prepare-auth": "auth-postgres",
        "auth": "auth-postgres",
        "prepare-frontier": "frontier-linux",
        "frontier": "frontier-linux",
    }
    need(len(command) == 1 and command[0] in lanes, "unknown mode")
    lane = lanes[command[0]]
    scope = lane_scope(d, lane)
    if command[0].startswith("prepare"):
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
    if command == ["s3-profile"]:
        profile = s3_advisory_extras(d["active_adapters"])
        if profile:
            need(not (ev / COMPLETE).exists(), "premature standard completion")
            standard_core(d, ev)
        else:
            verify_standard_completion(d, tmp / "baseline", root, tmp / "anchor", ev)
        print(profile or "none")
        return
    if command == ["s3-advisory"]:
        complete_s3(d, tmp / "baseline", root, tmp / "anchor", ev, tmp)
        return
    if command == ["verify-standard"]:
        verify_standard_completion(d, tmp / "baseline", root, tmp / "anchor", ev)
        return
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
    if command == ["frontier"]:
        selected, report = run_adapters(d, lane, tmp / "baseline", root, tmp / "anchor", ev, tmp)
        still_bound(root, tmp, d)
        put(
            ev / "frontier-lane-complete.json",
            {
                "status": "dedicated-frontier-contract-and-receipts-only; independent review required",
                "active_adapters": selected,
                "gate": report,
                "reports": {
                    p.relative_to(ev).as_posix(): digest(p.read_bytes())
                    for p in ev.rglob("*")
                    if p.is_file() and not p.is_symlink()
                },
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
    executed, receipt_gates = run_adapters(d, lane, tmp / "baseline", root, tmp / "anchor", ev, tmp)
    still_bound(root, tmp, d)
    pending = S3_ADVISORY in d["standard_adapters"]
    need(
        executed == [p for p in d["standard_adapters"] if p != S3_ADVISORY],
        "incomplete ordinary standard adapter census",
    )
    put(
        ev / (CORE if pending else COMPLETE),
        {
            **standard_contract(d, executed, pending=pending),
            **(receipt_gates or {}),
            "reports": report_hashes(ev, core=pending),
        },
    )


if __name__ == "__main__":
    main()
