"""A0278 bounded auto-commit frontier receipt. No real broker or throughput claim."""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from frontier_gate import (
    MODULES,
    PACKET,
    PROFILES,
    TESTS,
    WITNESSES,
    context_identity,
    encode,
    expected_orders,
    hashes,
    identity,
    profile_name,
    repeat_check,
    study_summary,
    test_census,
    test_file_sha,
    validate_witness,
    verify_frontier,
)
from guard import digest, need

HERE = Path(__file__).resolve().parent


def put(path, data):
    with path.open("x", encoding="utf-8") as f:
        json.dump(data, f, sort_keys=True, indent=2, allow_nan=False)
        f.write("\n")


def env(src, work):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(work), "TMPDIR": str(work), "TZ": "UTC", "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTHONHASHSEED": "0", "PYTHONPATH": str(src),
        "NO_PROXY": "*", "no_proxy": "*", "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        # No real broker env/credentials/host-specific config is inherited.
    }


def child(src, source_id, work, raw, label, side, *args):
    cmd = [sys.executable, "-s", "-B", str(HERE / "frontier_probe.py"),
           str(src), json.dumps(source_id), str(side), *map(str, args)]
    launch_ns = time.monotonic_ns()
    p = subprocess.Popen(cmd, cwd=work, env=env(src, work), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = p.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        (raw / (label + "-failed.log")).write_bytes(out + b"\n" + err)
        raise ValueError(f"FRONTIER probe timed out {label}") from None
    return_ns = time.monotonic_ns()
    if p.returncode:
        (raw / (label + "-failed.log")).write_bytes(out + b"\n" + err)
        raise ValueError(f"FRONTIER probe failed {label}: {err[-1600:]!r}")
    try:
        ret = json.loads(out)
        need(out == encode(ret) + b"\n" and not {"producer", "stderr"} & ret.keys(),
             "noncanonical or prepopulated raw probe stdout")
        ret["stderr"] = err.decode("utf-8")
    except (ValueError, UnicodeError):
        (raw / (label + "-failed.log")).write_bytes(out + b"\n" + err)
        raise
    ret["producer"] = {
        "side": side, "pid": p.pid, "launch_ns": launch_ns, "return_ns": return_ns,
        "returncode": p.returncode, "stdout_sha256": digest(out), "stdout_bytes": len(out),
        "stderr_sha256": digest(err), "stderr_bytes": len(err),
    }
    need(ret["pid"] == p.pid and ret["probe_side"] == side, "wrong live producer PID or side")
    return ret


def focused(src, work, raw):
    tests = [str(src / "tests/unit" / (k + ".py")) for k in TESTS]
    # Bind effective source import in the same process as pytest.
    script = (
        "import inspect, pathlib, sys, pytest;"
        "from tram.connectors.kafka.source import KafkaSource;"
        "p=pathlib.Path(sys.argv[1]);"
        "assert pathlib.Path(inspect.getfile(KafkaSource)).resolve()==p;"
        "sys.exit(pytest.main(sys.argv[2:]))"
    )
    cmd = [sys.executable, "-B", "-s", "-c", script, str(src / "tram/connectors/kafka/source.py"),
           "-q", "-p", "no:cacheprovider", "-o", "addopts=", "--rootdir", str(src),
           "--basetemp", str(work / "pytest"), "--junitxml", str(raw / "tests.xml"), *tests]
    with (raw / "pytest.log").open("x", encoding="utf-8") as f:
        p = subprocess.run(cmd, cwd=work, env=env(src, work), stdout=f, stderr=subprocess.STDOUT, timeout=300)
    need(p.returncode == 0, "exact FRONTIER configured regression pytest failed")
    return test_census((raw / "tests.xml").read_bytes())


def physical(label, src, ident, work, raw):
    for workers in (1, 2):
        name = f"physical-{label}-{workers}"
        folder = work / name
        folder.mkdir()
        result = child(src, ident, work, raw, name, label, "physical", workers, folder)
        path = folder / "output.jsonl"
        need(path.is_file() and not path.is_symlink(), "no actual physical consumer file")
        shutil.copyfile(path, raw / (name + ".jsonl"))
        put(raw / (name + ".json"), result)


def witnesses(paths, sources, sdk, work, raw, pids):
    """Mandatory untimed source census, separate from timed operators."""
    summaries = {}
    for side, label in (("A", "baseline"), ("B", "candidate")):
        for profile in WITNESSES:
            name = f"transient-{side}-{profile_name(profile)}"
            rec = child(paths[label], sources[label], work, raw, name, side, "witness", *profile, 42)
            put(raw / (name + ".json"), rec)
            summaries[name] = validate_witness(rec, profile, side, sources[label], sdk, pids)
    return summaries


def study(paths, sources, sdk, profile, index, attempt, work, raw, known_pids):
    name = profile_name(profile)
    output = raw / f"{name}-{attempt}.jsonl"
    a, b = paths["baseline"], paths["candidate"]
    ident = {"A": sources["baseline"], "B": sources["candidate"]}
    path = {"A": a, "B": b}
    rows = []
    with output.open("x", encoding="utf-8") as f:
        for i, (seed, order, warmup) in enumerate(expected_orders(index)):
            arms = {}
            for side in order:
                label = f"{name}-{attempt}-{i}-{side}"
                arms[side] = child(path[side], ident[side], work, raw, label, side, "bench", *profile, seed)
            row = {"index": i, "seed": seed, "order": list(order), "warmup": warmup, "arms": arms}
            f.write(json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n")
            f.flush()
            rows.append(row)
    summary = study_summary(rows, profile, index, sources, sdk, known_pids)
    print(f"FRONTIER {name} attempt={attempt}: {summary['repeat_required']}", flush=True)
    return summary


def run(
    baseline: Path,
    candidate: Path,
    anchor: Path,
    evidence: Path,
    workroot: Path,
    context: dict,
) -> None:
    paths = {k: p.resolve() for k, p in (
        ("baseline", baseline), ("candidate", candidate), ("anchor", anchor),
    )}
    sources = {k: identity(p) for k, p in paths.items()}
    need(HERE == paths["candidate"] / "scripts/perf/v143", "adapter import root mismatch")
    context_identity(context, sources, paths["candidate"])
    raw = evidence / "frontier"
    raw.mkdir()
    work = workroot / "frontier-work"
    work.mkdir()
    sdk = importlib.metadata.version("kafka-python")  # required extra, not an optional skip
    tested = test_file_sha(paths["candidate"])
    put(raw / "provenance.json", {
        "packet": PACKET, "sources": sources, "context": context,
        "harness": {k: digest((HERE / k).read_bytes()) for k in MODULES},
        "python": sys.version, "platform": platform.platform(), "kafka_python": sdk,
        "synthetic_offline": True, "protocol_revision": 3,
    })
    with (raw / "oracle-controls.log").open("x", encoding="utf-8") as log:
        p = subprocess.run(
            [sys.executable, "-B", "-s", str(HERE / "test_frontier_adapter.py"), "-v"],
            cwd=work, env=env(paths["candidate"], work),
            stdout=log, stderr=subprocess.STDOUT, timeout=90,
        )
    need(p.returncode == 0, "FRONTIER fail-closed oracle controls failed")
    tests = focused(paths["candidate"], work, raw)
    for label, src in paths.items():
        physical(label, src, sources[label], work, raw)
        ret = child(src, sources[label], work, raw, f"controls-{label}", label, "controls")
        put(raw / f"controls-{label}.json", ret)
    studies = {}
    known_pids = set()
    transient = witnesses(paths, sources, sdk, work, raw, known_pids)
    for index, profile in enumerate(PROFILES):
        name = profile_name(profile)
        first = study(paths, sources, sdk, profile, index, 1, work, raw, known_pids)
        second = (
            study(paths, sources, sdk, profile, index, 2, work, raw, known_pids)
            if first["repeat_required"] else None
        )
        studies[name] = {"initial": first, "repeat": second, "decision": repeat_check(first, second)}
    need(
        test_file_sha(paths["candidate"]) == tested
        and {k: identity(p) for k, p in paths.items()} == sources,
        "source/test drift through run",
    )
    put(evidence / "frontier-complete.json", {
        "status": "synthetic-source-correctness-and-trials-complete-review-required",
        "sources": sources, "tests": tests, "test_file_sha256": tested,
        "kafka_python": sdk, "protocol_revision": 3, "transient": transient, "studies": studies, "raw_sha256": hashes(raw),
        "policy": "Untimed 8 old/new witness profiles (all four source modes, busy and sparse, 10k rows) record every actual poll and before/after-yield six-map key census. Timed operators do not scan transient map state. 16 timed profiles, one warmup duo then six measured pairs (two balanced pairs per seed 42/143/1143). One identical whole-profile repeat iff paired elapsed or all/steady first-yield p95 median B/A >1.05; retain original/required repeat and all adverse signals, independent review required.",
        "limits": "Actual TRAM Kafka source, SDK structs and configured physical Local outputs; synthetic transport only, no Kafka auto timer/broker/network throughput claim. Six-map reachable bytes and process RSS distinct; no manual-direct tombstone retention or A0279 lag change. No release/merge acceptance.",
    })
    verify_frontier(evidence, context, paths["candidate"])
