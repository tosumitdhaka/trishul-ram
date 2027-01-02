"""Late shared-standard ordinary A0290 qualification; no provider or added dependencies."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from guard import need
from local_empty_stability_gate import (
    LABEL,
    PROVENANCE,
    RECEIPT,
    checked_context,
    put,
    shared_environment,
    verify_local_empty_stability,
    verify_raw,
)

HERE = Path(__file__).resolve().parent


def run(baseline, candidate, anchor, ev, tmp, d):
    baseline, candidate, anchor, ev, tmp = (
        p.resolve() for p in (baseline, candidate, anchor, ev, tmp)
    )
    need(HERE == candidate / "scripts/perf/v143", "wrong Local adapter import root")
    checked_context(d, baseline, candidate, anchor)
    put(ev / PROVENANCE, shared_environment(ev, d))
    raw = ev / LABEL
    raw.mkdir()
    work = tmp / (LABEL + "-work")
    work.mkdir()
    env = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "PYTHONPATH": str(candidate),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "HOME": str(work),
        "TMPDIR": str(work),
        "TZ": "UTC",
        "LC_ALL": "C.UTF-8",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "OTEL_SDK_DISABLED": "true",
        "PYTHONHASHSEED": "42",
    }
    logfile = raw / "probe.log"
    with logfile.open("x") as out:
        cp = subprocess.run(
            [
                sys.executable,
                "-B",
                "-s",
                str(HERE / "local_empty_stability_probe.py"),
                str(baseline),
                str(candidate),
                str(raw),
                str(work),
            ],
            cwd=work,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            timeout=1000,
        )
    need(cp.returncode == 0, "actual Local qualification probe failed")
    put(ev / RECEIPT, verify_raw(ev, d, baseline, candidate, anchor))
    verify_local_empty_stability(ev, d, baseline, candidate, anchor)
