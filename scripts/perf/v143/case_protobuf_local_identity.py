"""Untimed ordinary Protobuf local identity qualification on its isolated SDK."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from guard import digest, need
from protobuf_local_identity_gate import (
    LABEL,
    PAIRS,
    RECEIPT,
    TEST,
    cli_specs,
    get,
    physical_files,
    provenance,
    put,
    verify_protobuf_local_identity,
    verify_raw,
)

HERE = Path(__file__).resolve().parent
PROBE = HERE / "protobuf_local_identity_probe.py"


def env(src, work):
    # Only normal local process settings. Never inherit registry config or other provider settings.
    result = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(work),
        "TMPDIR": str(work),
        "XDG_STATE_HOME": str(work / "state"),
        "TRAM_STATE_DIR": str(work / "state"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "TZ": "UTC",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "COLUMNS": "220",
        "PYTHONHASHSEED": "0",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "OTEL_SDK_DISABLED": "true",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
    }
    if src is not None:
        result["PYTHONPATH"] = str(src)
    return result


def checked(cmd, src, work, log, timeout=180):
    work.mkdir(parents=True, exist_ok=True)
    with log.open("x") as out:
        cp = subprocess.run(
            cmd, cwd=work, env=env(src, work), stdout=out, stderr=subprocess.STDOUT, timeout=timeout
        )
    need(cp.returncode == 0, "required actual Protobuf command failed: " + str(log))


def run(baseline, candidate, anchor, ev, tmp, d):
    baseline, candidate, anchor = (p.resolve() for p in (baseline, candidate, anchor))
    ev, tmp = ev.resolve(), tmp.resolve()
    need(HERE == candidate / "scripts/perf/v143", "Protobuf actual qualifier import root mismatch")
    need(Path(sys.prefix).resolve() == tmp / (LABEL + "-venv"), "wrong Protobuf qualification venv")
    provenance(d, baseline, candidate, anchor)
    roots = {"anchor": anchor, "baseline": baseline, "candidate": candidate}
    raw = ev / LABEL
    raw.mkdir()
    work = tmp / (LABEL + "-work")
    work.mkdir()
    identities = {}
    for side, src in roots.items():
        p = raw / (side + "-imports.json")
        checked(
            [sys.executable, "-B", "-s", PROBE, "identity", str(src), str(p)],
            src,
            work / ("identity-" + side),
            raw / (side + "-imports.log"),
        )
        identities[side] = get(p)
    put(raw / "identities.json", identities)
    # The actual installed interpreter must import exact candidate paths before pytest.
    focused = (
        "import pathlib,sys,pytest;"
        "from protobuf_local_identity_probe import runtime_identity;"
        "from protobuf_local_identity_gate import put;"
        "put(pathlib.Path(sys.argv[2]),runtime_identity(pathlib.Path(sys.argv[1])));"
        "sys.exit(pytest.main(sys.argv[3:]))"
    )
    checked(
        [
            sys.executable,
            "-B",
            "-s",
            "-c",
            "import sys;sys.path.insert(0," + repr(str(HERE)) + ");" + focused,
            str(candidate),
            str(raw / "focused-imports.json"),
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "--rootdir",
            str(candidate),
            "--basetemp",
            str(work / "pytest"),
            "--junitxml",
            str(raw / "focused.xml"),
            str(candidate / TEST),
        ],
        candidate,
        work / "focused",
        raw / "pytest.log",
        300,
    )
    checked(
        [sys.executable, "-B", "-s", PROBE, "fixtures", str(raw)],
        None,
        work / "fixtures",
        raw / "fixtures.log",
    )
    for side, src in roots.items():
        for a, b in PAIRS if side == "candidate" else PAIRS[:6]:
            dest = raw / "direct" / side / (a + "-to-" + b)
            dest.mkdir(parents=True)
            checked(
                [sys.executable, "-B", "-s", PROBE, "direct", str(src), str(raw), side, a, b],
                src,
                work / ("direct-" + side + "-" + a + "-" + b),
                dest / "log.txt",
            )
    dest = raw / "rich-direct"
    dest.mkdir()
    checked(
        [sys.executable, "-B", "-s", PROBE, "rich", str(candidate), str(raw)],
        candidate,
        work / "rich-direct",
        dest / "log.txt",
    )
    for key, spec in cli_specs(raw).items():
        dest = raw / "cli" / key
        dest.mkdir(parents=True)
        (dest / "output").mkdir()
        put(dest / "pipeline.json", spec["config"])
        home = work / "cli" / key
        home.mkdir(parents=True)
        src = roots[spec["side"]]
        argv = [str(Path(sys.executable).parent / "tram"), "run", str(dest / "pipeline.json")]
        cp = subprocess.run(argv, cwd=home, env=env(src, home), capture_output=True, timeout=90)
        (dest / "stdout.log").write_bytes(cp.stdout)
        (dest / "stderr.log").write_bytes(cp.stderr)
        put(
            dest / "receipt.json",
            {
                "argv": argv,
                "source": str(src),
                "exit_status": cp.returncode,
                "files": physical_files(dest),
                "input_sha256": digest(Path(spec["input"]).read_bytes()),
            },
        )
        need(cp.returncode == spec["rc"], "actual ordinary Protobuf exit differs: " + key)
    checked(
        [sys.executable, "-B", "-s", PROBE, "oracle", str(raw)],
        None,
        work / "independent-oracle",
        raw / "oracle.log",
        300,
    )
    put(ev / RECEIPT, verify_raw(ev, d, baseline, candidate, anchor))
    verify_protobuf_local_identity(ev, d, baseline, candidate, anchor)
