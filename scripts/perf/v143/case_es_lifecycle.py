"""Untimed, dedicated A0219 ordinary source qualification; synthetic offline SDK only."""
from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from es_lifecycle_gate import (
    LANES,
    MODULES,
    PACKET,
    PROFILES,
    SRC,
    TESTS,
    context_identity,
    files_sha,
    live_identity,
    test_census,
    test_file_sha,
    verify_case,
    verify_es_lifecycle,
)
from guard import digest, need

HERE = Path(__file__).resolve().parent


def put(path, val):
    with path.open("x", encoding="utf-8") as f:
        json.dump(val, f, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
        f.write("\n")


def env(src, work):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(work), "TMPDIR": str(work), "TZ": "UTC", "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "PYTHONHASHSEED": "0",
        "PYTHONPATH": str(src), "NO_COLOR": "1", "COLUMNS": "220",
        "NO_PROXY": "*", "no_proxy": "*",
        # No inherited application, service, host or credential configuration.
    }


def checked_log(cmd, src, cwd, log, timeout):
    with log.open("x", encoding="utf-8") as f:
        p = subprocess.run(cmd, env=env(src, cwd), cwd=cwd, stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    need(p.returncode == 0, "ES required test command failed: " + log.name)


def focused(src, work, raw):
    # Verify the actual imported source in the same process as pytest, not a
    # separately installed copy or a coincidentally passing stale test selection.
    entry = (
        "import inspect,pathlib,sys,pytest;"
        "from tram.connectors.elasticsearch.source import ElasticsearchSource;"
        "assert pathlib.Path(inspect.getfile(ElasticsearchSource)).resolve()==pathlib.Path(sys.argv[1]);"
        "sys.exit(pytest.main(sys.argv[2:]))"
    )
    args = [str(src / "tests/unit" / (name + ".py")) for name in TESTS]
    cmd = [sys.executable, "-s", "-B", "-c", entry, str(src / SRC), "-q", "-p", "no:cacheprovider",
           "-o", "addopts=", "--rootdir", str(src), "--basetemp", str(work / "pytest"),
           "--junitxml", str(raw / "focused.xml"), *args]
    checked_log(cmd, src, work, raw / "pytest.log", 300)
    return test_census((raw / "focused.xml").read_bytes())


def probe(src, folder, work, profile, lane):
    folder.mkdir()
    home = work / (lane + "-" + profile)
    home.mkdir()
    cmd = [sys.executable, "-B", "-s", str(HERE / "es_lifecycle_probe.py"), str(src), profile, str(folder)]
    p = subprocess.Popen(cmd, env=env(src, home), cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = p.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        (folder / "stdout.json").write_bytes(out)
        (folder / "stderr.txt").write_bytes(err)
        raise ValueError("ES ordinary fixture timed out") from None
    (folder / "stdout.json").write_bytes(out)
    (folder / "stderr.txt").write_bytes(err)
    put(folder / "producer.json", {
        "pid": p.pid, "profile": profile, "lane": lane, "returncode": p.returncode,
        "stdout_sha256": digest(out), "stderr_sha256": digest(err),
    })
    need(p.returncode == 0, f"ES ordinary probe failed: {lane}-{profile} {err[-1000:]!r}")


def run(baseline: Path, candidate: Path, anchor: Path, evidence: Path, workroot: Path, context: dict):
    paths = {k: p.resolve() for k, p in (("baseline", baseline), ("candidate", candidate), ("anchor", anchor))}
    evidence, workroot = evidence.resolve(), workroot.resolve()
    sources = {k: live_identity(p) for k, p in paths.items()}
    need(HERE == paths["candidate"] / "scripts/perf/v143", "ES adapter import root mismatch")
    context_identity(context, sources, paths["candidate"])
    raw = evidence / "es-lifecycle"
    raw.mkdir()
    work = workroot / "es-lifecycle-work"
    work.mkdir()
    sdk = importlib.metadata.version("elasticsearch")
    transport = importlib.metadata.version("elastic-transport")
    need(sdk.startswith("8.") and transport.startswith("8.") and platform.python_version().startswith("3.13."), "required ES SDK/runtime missing or unsupported")
    tested = test_file_sha(paths["candidate"])
    tests = focused(paths["candidate"], work, raw)
    checked_log([sys.executable, "-B", "-s", str(HERE / "test_es_lifecycle_adapter.py"), "-v"],
                paths["candidate"], work, raw / "oracle-controls.log", 90)
    put(raw / "provenance.json", {
        "packet": PACKET, "context": context, "sources": sources, "test_files": tested,
        "harness": {name: digest((HERE / name).read_bytes()) for name in MODULES},
        "python": platform.python_version(), "platform": platform.platform(), "sdk": sdk, "transport": transport,
        "offline": True,
    })
    pids, cases = set(), {}
    for lane in LANES:
        for profile in PROFILES:
            label = f"{lane}-{profile}"
            folder = raw / label
            probe(paths[lane], folder, work, profile, lane)
            cases[label] = verify_case(folder, profile, lane, sdk, transport, pids, sources[lane])
            print(f"ES ordinary source {label}: {cases[label]}", flush=True)
    need(
        {k: live_identity(p) for k, p in paths.items()} == sources and test_file_sha(paths["candidate"]) == tested,
        "ES source/test drift during qualification",
    )
    put(evidence / "es-lifecycle-complete.json", {
        "status": "ordinary-synthetic-source-lifecycle-correctness-review-required",
        "packet": PACKET, "sources": sources, "tests": tests, "test_files": tested,
        "sdk": sdk, "transport": transport, "cases": cases, "raw_sha256": files_sha(raw),
        "timing_policy": "untimed correctness qualification; no new speed or provider resource claim",
    })
    verify_es_lifecycle(evidence, context, paths["candidate"])
