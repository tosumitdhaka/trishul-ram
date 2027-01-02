"""Read-only-to-GitHub harness bootstrap. Never run this as pull_request_target."""

import importlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from auth_gate import verify_auth
from compare import compare
from frontier_gate import verify_frontier
from guard import (
    LOCAL_PROVENANCE_CORRECTION_KIND,
    PIN,
    TREE,
    checkout,
    classify,
    digest,
    git,
    need,
    pin,
    plan_contract,
)
from recipes import (
    ADAPTERS,
    DEDICATED,
    ES_LIFECYCLE,
    INFLUX_PRECISION,
    INFLUX_SOURCE_NATIVE_TIME,
    LOCAL_EMPTY_STABILITY,
    PROTOBUF_LOCAL_IDENTITY,
    QUALIFICATIONS,
    S3_ADVISORY,
    WS_CLEAN_EOF,
    es_lifecycle_extras,
    extras,
    influx_precision_extras,
    influx_source_native_time_extras,
    local_empty_stability_extras,
    protobuf_local_identity_extras,
    qualification_extras,
    route,
    s3_advisory_extras,
    select,
    ws_clean_eof_extras,
)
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
    if cl[0] in {"child", LOCAL_PROVENANCE_CORRECTION_KIND}:
        need(plan_contract(root, d["base"]) == approved, "parent plan/map drift")
    active = select(cl[0], cl[1], diff, changed, root, event_context=(event, env, d))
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
    if es_profile := es_lifecycle_extras(active):
        d["standard_es_lifecycle_extras"] = es_profile
    if ws_profile := ws_clean_eof_extras(active):
        d["standard_ws_clean_eof_extras"] = ws_profile
    if influx_profile := influx_precision_extras(active):
        d["standard_influx_precision_extras"] = influx_profile
    if profile := influx_source_native_time_extras(active):
        d["standard_influx_source_native_time_extras"] = profile
    if profile := local_empty_stability_extras(active):
        d["standard_local_empty_stability_extras"] = profile
    if profile := protobuf_local_identity_extras(active):
        d["standard_protobuf_local_identity_extras"] = profile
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
    if lane == "standard" and (profile := es_lifecycle_extras(d["active_adapters"])):
        result["es_lifecycle_extras"] = profile
    if lane == "standard" and (profile := ws_clean_eof_extras(d["active_adapters"])):
        result["ws_clean_eof_extras"] = profile
    if lane == "standard" and (profile := influx_precision_extras(d["active_adapters"])):
        result["influx_precision_extras"] = profile
    if lane == "standard" and (profile := influx_source_native_time_extras(d["active_adapters"])):
        result["influx_source_native_time_extras"] = profile
    if lane == "standard" and (profile := local_empty_stability_extras(d["active_adapters"])):
        result["local_empty_stability_extras"] = profile
    if lane == "standard" and (profile := protobuf_local_identity_extras(d["active_adapters"])):
        result["protobuf_local_identity_extras"] = profile
    return result


def run_adapters(d, lane, baseline, root, anchor, ev, tmp, *, advisory=False, qualification=None):
    selected = lane_scope(d, lane)["adapters"]
    if advisory:
        need(qualification is None, "ambiguous qualification")
        qualification = S3_ADVISORY
    if qualification is not None:
        need(
            lane == "standard" and qualification in QUALIFICATIONS and qualification in selected,
            "ordinary qualification substep not selected",
        )
        selected = [qualification]
    elif lane == "standard":
        selected = [p for p in selected if p not in QUALIFICATIONS]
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
        elif packet == ES_LIFECYCLE:
            gates["es_lifecycle_receipt_gate"] = module.verify_es_lifecycle(ev, d, root)
        elif packet == WS_CLEAN_EOF:
            gates["ws_clean_eof_receipt_gate"] = module.verify_ws_clean_eof(
                ev, d, baseline, root, anchor
            )
        elif packet == INFLUX_PRECISION:
            gates["influx_precision_receipt_gate"] = module.verify_influx_precision(
                ev, d, baseline, root, anchor
            )
        elif packet == INFLUX_SOURCE_NATIVE_TIME:
            gates["influx_source_native_time_receipt_gate"] = (
                module.verify_influx_source_native_time(ev, d, baseline, root, anchor)
            )
        elif packet == LOCAL_EMPTY_STABILITY:
            gates["local_empty_stability_receipt_gate"] = module.verify_local_empty_stability(
                ev, d, baseline, root, anchor
            )
        elif packet == PROTOBUF_LOCAL_IDENTITY:
            gates["protobuf_local_identity_receipt_gate"] = module.verify_protobuf_local_identity(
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
QUALIFIER = {
    S3_ADVISORY: {
        "raw": "s3-advisory",
        "controls": "s3-controls.log",
        "count": 5,
        "pip": "s3-pip.json",
        "gate": "s3_advisory_receipt_gate",
        "marker": "standard-s3-qualification.json",
    },
    ES_LIFECYCLE: {
        "raw": "es-lifecycle",
        "controls": "es-controls.log",
        "count": 10,
        "pip": "es-pip.json",
        "gate": "es_lifecycle_receipt_gate",
        "marker": "standard-es-qualification.json",
    },
    WS_CLEAN_EOF: {
        "raw": "ws-clean-eof",
        "controls": "ws-controls.log",
        "count": 10,
        "pip": "ws-pip.json",
        "pip_check": "ws-pip-check.log",
        "gate": "ws_clean_eof_receipt_gate",
        "marker": "standard-ws-qualification.json",
    },
    INFLUX_PRECISION: {
        "raw": "influx-precision",
        "controls": "influx-controls.log",
        "count": 9,
        "pip": "influx-pip.json",
        "pip_check": "influx-pip-check.log",
        "gate": "influx_precision_receipt_gate",
        "marker": "standard-influx-qualification.json",
    },
    INFLUX_SOURCE_NATIVE_TIME: {
        "raw": "influx-source-native-time",
        "controls": "influx-source-native-time-controls.log",
        "count": 10,
        "pip": "influx-source-native-time-pip.json",
        "pip_check": "influx-source-native-time-pip-check.log",
        "gate": "influx_source_native_time_receipt_gate",
        "marker": "standard-influx-source-native-time-qualification.json",
    },
    LOCAL_EMPTY_STABILITY: {
        "raw": "local-empty-stability",
        "controls": "local-empty-stability-controls.log",
        "count": 19,
        # Unique provenance receipt referencing the original core pip.json;
        # this is not a new package installation report.
        "pip": "local-empty-stability-shared-provenance.json",
        "pip_check": "local-empty-stability-pip-check.log",
        "gate": "local_empty_stability_receipt_gate",
        "marker": "standard-local-empty-stability-qualification.json",
    },
    PROTOBUF_LOCAL_IDENTITY: {
        "raw": "protobuf-local-identity",
        "controls": "protobuf-local-identity-controls.log",
        "count": 10,
        "pip": "protobuf-local-identity-pip.json",
        "pip_check": "protobuf-local-identity-pip-check.log",
        "gate": "protobuf_local_identity_receipt_gate",
        "marker": "standard-protobuf-local-identity-qualification.json",
    },
}


def qualifiers(d):
    return [p for p in d["standard_adapters"] if p in QUALIFICATIONS]


def followup_file(name):
    if name in {CORE, COMPLETE}:
        return True
    return any(
        name
        in {
            spec["controls"],
            spec["pip"],
            spec.get("pip_check"),
            spec["marker"],
            ADAPTERS[packet]["receipt"],
        }
        or name.startswith(spec["raw"] + "/")
        for packet, spec in QUALIFIER.items()
    )


def report_hashes(ev, *, core=False, final=False):
    files = sorted(ev.rglob("*") if core else ev.iterdir())
    if core:
        need(not any(p.is_symlink() for p in files), "symlink in core evidence")
    result = {}
    for p in files:
        name = p.relative_to(ev).as_posix()
        if core and followup_file(name):
            continue
        if final and name == COMPLETE:
            continue
        if p.is_file():
            result[name] = digest(p.read_bytes())
    return result


def standard_contract(d, executed, *, pending=False):
    delegated = d["delegated_adapters"]
    status = (
        (
            "standard-core-and-bootstrap; selected qualification substeps required "
            "(Local stability includes scoped paired timings)"
            if LOCAL_EMPTY_STABILITY in qualifiers(d)
            else "standard-core-and-bootstrap; selected untimed qualification substeps required"
        )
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
        result["pending_adapters"] = qualifiers(d)
    return result


def qualified_scope(d):
    # Preserve canonical registration inventory, independent of runner phases.
    active = d["active_adapters"]
    standard = d["standard_adapters"]
    need(standard == route(active, "standard"), "standard registered inventory drift")
    need(
        d["delegated_adapters"] == [p for p in active if p not in standard]
        and d["delegated_jobs"]
        == {lane: route(active, lane) for lane in DEDICATED if route(active, lane)},
        "delegated adapter inventory drift",
    )
    ordinary = [p for p in standard if p not in QUALIFICATIONS]
    selected = qualifiers(d)
    # The workflow performs the selected ordinary qualifications in its fixed
    # S3→ES→WS→Precision→Influx-source→Local-empty→Protobuf after all registered ordinary adapters.
    need(
        selected and selected == [p for p in QUALIFIER if p in standard],
        "qualification substep order drift",
    )
    return ordinary, selected


def qualified_execution_order(d, core, records):
    ordinary, selected = qualified_scope(d)
    actual_ordinary = core["active_adapters"]
    actual_qualifiers = [record["packet"] for record in records]
    need(actual_ordinary == ordinary, "standard ordinary execution order drift")
    need(actual_qualifiers == selected, "standard qualification execution order drift")
    # Both projections are exact, ordered, and uniquely partition the validated
    # standard inventory. A set comparison could hide execution-order errors.
    return [*actual_ordinary, *actual_qualifiers]


def standard_core(d, ev):
    need(qualifiers(d), "unselected ordinary qualification")
    ordinary, _ = qualified_scope(d)
    path = ev / CORE
    need(path.is_file() and not path.is_symlink(), "missing core evidence before qualification")
    core = json.loads(path.read_text())
    expected = standard_contract(d, ordinary, pending=True)
    need(all(core.get(k) == v for k, v in expected.items()), "wrong standard core scope")
    need(core.get("reports") == report_hashes(ev, core=True), "standard core evidence drift")
    return core


def qualification_controls_ok(packet, ev):
    spec = QUALIFIER[packet]
    controls = ev / spec["controls"]
    label = {
        S3_ADVISORY: "S3 advisory",
        ES_LIFECYCLE: "ES lifecycle",
        WS_CLEAN_EOF: "WS clean EOF",
        INFLUX_PRECISION: "Influx precision",
        INFLUX_SOURCE_NATIVE_TIME: "Influx source native time",
        LOCAL_EMPTY_STABILITY: "Local empty stability",
        PROTOBUF_LOCAL_IDENTITY: "Protobuf local identity",
    }[packet]
    need(controls.is_file() and not controls.is_symlink(), "missing " + label + " controls")
    log = controls.read_text()
    need(
        f"Ran {spec['count']} tests" in log and log.rstrip().endswith("OK"),
        label + " controls did not pass",
    )



def local_qualification_gate(d, baseline, root, anchor, ev):
    tmp = ev.parent
    shared = tmp / "venv"
    if Path(sys.prefix).resolve() == shared:
        module = importlib.import_module(ADAPTERS[LOCAL_EMPTY_STABILITY]["module"])
        return module.verify_local_empty_stability(ev, d, baseline, root, anchor)

    # Later Protobuf runs inside its own isolated dependencies. Re-read Local
    # raw evidence in the original shared environment, never under that later
    # interpreter and never by trusting the earlier completion marker.
    optional = tmp / "protobuf-local-identity-venv"
    need(
        Path(sys.prefix).resolve() == optional
        and Path(sys.executable) == optional / "bin" / "python"
        and sys.argv[1:] == ["protobuf-local-identity-run"],
        "Local revalidation requires shared or exact later Protobuf interpreter",
    )
    selected = qualifiers(d)
    need(
        d["mode"] == "parent"
        and d["pr"] == 161
        and "event_mode" not in d
        and d["registered_work"] == []
        and d["baseline"] == PIN
        and len(selected) == len(set(selected))
        and selected[-2:] == [LOCAL_EMPTY_STABILITY, PROTOBUF_LOCAL_IDENTITY]
        and d["standard_local_empty_stability_extras"] == "shared-standard"
        and d["standard_protobuf_local_identity_extras"] == "dev,protobuf_ser",
        "Local revalidation requires the selected cumulative later Protobuf context",
    )
    need(
        os.environ.get("RUNNER_TEMP")
        and os.environ.get("GITHUB_WORKSPACE")
        and tmp == Path(os.environ["RUNNER_TEMP"]).resolve() / "perf-v143"
        and root == Path(os.environ["GITHUB_WORKSPACE"]).resolve()
        and HERE == root / "scripts" / "perf" / "v143"
        and ev == tmp / "evidence"
        and baseline == tmp / "baseline"
        and anchor == tmp / "anchor"
        and all(p.is_dir() and not p.is_symlink() and p.resolve() == p
                for p in (tmp, ev, baseline, anchor, root, HERE, shared, optional, shared / "bin")),
        "Local revalidation runner/source paths differ from the bound context",
    )
    for name, expected in (("context.json", d), ("job-scope.json", lane_scope(d, "standard"))):
        path = ev / name
        need(
            path.is_file() and not path.is_symlink() and json.loads(path.read_text()) == expected,
            "Local revalidation prepared runner context drift",
        )
    interpreter = shared / "bin" / "python"
    config = shared / "pyvenv.cfg"
    need(
        interpreter.is_file() and os.access(interpreter, os.X_OK)
        and config.is_file() and not config.is_symlink(),
        "missing bound shared Local verification interpreter",
    )
    # Only this fixed raw verifier; the JSON context is data, not code or a
    # selectable command. The verifier still checks actual sys.prefix,
    # installed dependencies, provenance, all raw bytes and receipt equality.
    program = """
import json
import sys
from pathlib import Path

ev, baseline, root, anchor = map(Path, sys.argv[1:])
sys.path.insert(0, str(root / "scripts" / "perf" / "v143"))
from local_empty_stability_gate import verify_local_empty_stability

print(json.dumps(verify_local_empty_stability(ev, json.load(sys.stdin), baseline, root, anchor),
                 sort_keys=True, allow_nan=False))
"""
    completed = subprocess.run(
        [str(interpreter), "-I", "-B", "-c", program,
         str(ev), str(baseline), str(root), str(anchor)],
        input=json.dumps(d, sort_keys=True, allow_nan=False),
        text=True,
        stdout=subprocess.PIPE,
        check=True,
        timeout=180,
    )
    gate = json.loads(completed.stdout)
    need(isinstance(gate, dict), "invalid shared Local verification result")
    return gate


def qualification_gate(packet, d, baseline, root, anchor, ev):
    qualification_controls_ok(packet, ev)
    receipt = ev / ADAPTERS[packet]["receipt"]
    need(
        receipt.is_file() and not receipt.is_symlink(),
        "missing selected qualification receipt: " + packet,
    )
    if packet == LOCAL_EMPTY_STABILITY:
        return local_qualification_gate(d, baseline, root, anchor, ev)
    module = importlib.import_module(ADAPTERS[packet]["module"])
    if packet == S3_ADVISORY:
        return module.verify_s3_advisory(ev, d, baseline, root, anchor)
    if packet == WS_CLEAN_EOF:
        return module.verify_ws_clean_eof(ev, d, baseline, root, anchor)
    if packet == INFLUX_PRECISION:
        return module.verify_influx_precision(ev, d, baseline, root, anchor)
    if packet == INFLUX_SOURCE_NATIVE_TIME:
        return module.verify_influx_source_native_time(ev, d, baseline, root, anchor)
    if packet == PROTOBUF_LOCAL_IDENTITY:
        return module.verify_protobuf_local_identity(ev, d, baseline, root, anchor)
    need(packet == ES_LIFECYCLE, "unregistered ordinary qualification gate")
    return module.verify_es_lifecycle(ev, d, root)


def qualification_artifacts(packet, ev):
    spec = QUALIFIER[packet]
    raw = ev / spec["raw"]
    need(raw.is_dir() and not raw.is_symlink(), "missing qualification raw directory: " + packet)
    files = [ev / spec["controls"], ev / ADAPTERS[packet]["receipt"]]
    pip = ev / spec["pip"]
    if "pip_check" in spec:
        files.extend((pip, ev / spec["pip_check"]))
    elif pip.exists():
        files.append(pip)
    paths = sorted(raw.rglob("*"))
    need(
        all(not p.is_symlink() and (p.is_file() or p.is_dir()) for p in paths),
        "aliased or special qualification evidence",
    )
    files.extend(p for p in paths if p.is_file())
    need(all(p.is_file() and not p.is_symlink() for p in files), "missing qualification artifact")
    return {p.relative_to(ev).as_posix(): digest(p.read_bytes()) for p in files}


def qualification_record(packet, d, baseline, root, anchor, ev):
    return {
        "packet": packet,
        "context_sha256": digest(json.dumps(d, sort_keys=True).encode()),
        "gate": qualification_gate(packet, d, baseline, root, anchor, ev),
        "artifacts": qualification_artifacts(packet, ev),
    }


def completed_qualification(packet, d, baseline, root, anchor, ev):
    marker = ev / QUALIFIER[packet]["marker"]
    need(
        marker.is_file() and not marker.is_symlink(),
        "missing completed qualification marker: " + packet,
    )
    observed = qualification_record(packet, d, baseline, root, anchor, ev)
    label = {
        S3_ADVISORY: "S3",
        ES_LIFECYCLE: "ES",
        WS_CLEAN_EOF: "WS",
        INFLUX_PRECISION: "Influx precision",
        INFLUX_SOURCE_NATIVE_TIME: "Influx source native time",
        LOCAL_EMPTY_STABILITY: "Local empty stability",
        PROTOBUF_LOCAL_IDENTITY: "Protobuf local identity",
    }[packet]
    need(
        json.loads(marker.read_text()) == observed,
        "missing or stale actual " + label + " qualification gate or raw manifest",
    )
    return observed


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
    selected = qualifiers(d)
    core = None
    records = []
    if selected:
        core = standard_core(d, ev)
    else:
        need(not (ev / CORE).exists(), "unexpected ordinary qualification core receipt")
        need("execution_order" not in complete, "unexpected qualified execution order")
    for packet, spec in QUALIFIER.items():
        if packet in selected:
            record = completed_qualification(packet, d, baseline, root, anchor, ev)
            records.append(record)
            gate = record["gate"]
            label = {
                S3_ADVISORY: "S3",
                ES_LIFECYCLE: "ES",
                WS_CLEAN_EOF: "WS",
                INFLUX_PRECISION: "Influx precision",
                INFLUX_SOURCE_NATIVE_TIME: "Influx source native time",
                LOCAL_EMPTY_STABILITY: "Local empty stability",
                PROTOBUF_LOCAL_IDENTITY: "Protobuf local identity",
            }[packet]
            need(
                complete.get(spec["gate"]) == gate,
                "missing or stale actual " + label + " qualification gate",
            )
        else:
            need(
                not any(
                    (ev / p).exists()
                    for p in (
                        ADAPTERS[packet]["receipt"],
                        spec["raw"],
                        spec["controls"],
                        spec["pip"],
                        spec["marker"],
                        *([spec["pip_check"]] if "pip_check" in spec else []),
                    )
                )
                and spec["gate"] not in complete,
                "unexpected qualification completion for inactive scope: " + packet,
            )
    if selected:
        need(
            complete.get("execution_order") == qualified_execution_order(d, core, records),
            "standard final execution order drift",
        )


def qualification_profile(packet, d, baseline, root, anchor, ev):
    selected = qualifiers(d)
    if packet in selected:
        need(not (ev / COMPLETE).exists(), "premature standard completion")
        standard_core(d, ev)
        for prior in selected[: selected.index(packet)]:
            completed_qualification(prior, d, baseline, root, anchor, ev)
        need(
            not (ev / ADAPTERS[packet]["receipt"]).exists()
            and not (ev / QUALIFIER[packet]["marker"]).exists(),
            "qualification already executed",
        )
        return qualification_extras(d["active_adapters"], packet)
    if (ev / COMPLETE).exists():
        verify_standard_completion(d, baseline, root, anchor, ev)
    else:
        need(selected, "missing complete standard evidence")
        standard_core(d, ev)
        # This unselected substep cannot conclude the job; the selected one
        # still has to run and the final independent verifier must pass.
    return None


def complete_qualification(packet, d, baseline, root, anchor, ev, tmp):
    need(not (ev / COMPLETE).exists(), "premature standard completion before qualification")
    selected = qualifiers(d)
    need(packet in selected, "qualification not selected")
    core = standard_core(d, ev)
    previous = selected[: selected.index(packet)]
    prior = {p: completed_qualification(p, d, baseline, root, anchor, ev) for p in previous}
    qualification_controls_ok(packet, ev)
    need(
        not (ev / ADAPTERS[packet]["receipt"]).exists()
        and not (ev / QUALIFIER[packet]["marker"]).exists(),
        "qualification receipt already exists",
    )
    executed, gates = run_adapters(
        d, "standard", baseline, root, anchor, ev, tmp, qualification=packet
    )
    need(
        executed == [packet] and gates and QUALIFIER[packet]["gate"] in gates,
        "missing qualification readback",
    )
    still_bound(root, tmp, d)
    need(standard_core(d, ev) == core, "core evidence changed during qualification")
    # Independently re-read earlier qualifications after this one, not just
    # the prior core. No first qualifier can stand in for the other.
    need(
        all(
            completed_qualification(p, d, baseline, root, anchor, ev) == prior[p] for p in previous
        ),
        "earlier qualification evidence changed",
    )
    record = qualification_record(packet, d, baseline, root, anchor, ev)
    need(
        record["gate"] == gates[QUALIFIER[packet]["gate"]],
        "qualification independent readback drift",
    )
    put(ev / QUALIFIER[packet]["marker"], record)
    if packet != selected[-1]:
        return
    result = dict(core)
    result.pop("pending_adapters")
    last = completed_qualification(packet, d, baseline, root, anchor, ev)
    need(last == record, "latest qualification marker readback drift")
    order = qualified_execution_order(d, core, [*prior.values(), last])
    result.update(standard_contract(d, d["standard_adapters"]))
    result["execution_order"] = order
    result.update({QUALIFIER[p]["gate"]: prior[p]["gate"] for p in previous})
    result.update(gates, reports=report_hashes(ev))
    put(ev / COMPLETE, result)


def complete_s3(d, baseline, root, anchor, ev, tmp):
    complete_qualification(S3_ADVISORY, d, baseline, root, anchor, ev, tmp)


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
        "es-profile": "standard",
        "es-lifecycle": "standard",
        "ws-profile": "standard",
        "ws-clean-eof": "standard",
        "influx-profile": "standard",
        "influx-precision": "standard",
        "influx-source-native-time-profile": "standard",
        "influx-source-native-time-run": "standard",
        "local-empty-stability-profile": "standard",
        "local-empty-stability-run": "standard",
        "protobuf-local-identity-profile": "standard",
        "protobuf-local-identity-run": "standard",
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
    if command[0] in {
        "s3-profile",
        "es-profile",
        "ws-profile",
        "influx-profile",
        "influx-source-native-time-profile",
        "local-empty-stability-profile",
        "protobuf-local-identity-profile",
    }:
        packet = {
            "s3-profile": S3_ADVISORY,
            "es-profile": ES_LIFECYCLE,
            "ws-profile": WS_CLEAN_EOF,
            "influx-profile": INFLUX_PRECISION,
            "influx-source-native-time-profile": INFLUX_SOURCE_NATIVE_TIME,
            "local-empty-stability-profile": LOCAL_EMPTY_STABILITY,
            "protobuf-local-identity-profile": PROTOBUF_LOCAL_IDENTITY,
        }[command[0]]
        print(
            qualification_profile(packet, d, tmp / "baseline", root, tmp / "anchor", ev) or "none"
        )
        return
    if command[0] in {
        "s3-advisory",
        "es-lifecycle",
        "ws-clean-eof",
        "influx-precision",
        "influx-source-native-time-run",
        "local-empty-stability-run",
        "protobuf-local-identity-run",
    }:
        packet = {
            "s3-advisory": S3_ADVISORY,
            "es-lifecycle": ES_LIFECYCLE,
            "ws-clean-eof": WS_CLEAN_EOF,
            "influx-precision": INFLUX_PRECISION,
            "influx-source-native-time-run": INFLUX_SOURCE_NATIVE_TIME,
            "local-empty-stability-run": LOCAL_EMPTY_STABILITY,
            "protobuf-local-identity-run": PROTOBUF_LOCAL_IDENTITY,
        }[command[0]]
        complete_qualification(packet, d, tmp / "baseline", root, tmp / "anchor", ev, tmp)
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
    pending = bool(qualifiers(d))
    need(
        executed == [p for p in d["standard_adapters"] if p not in QUALIFICATIONS],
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
