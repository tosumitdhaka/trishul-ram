"""Third separate untimed WS qualifier. Independent verifier needs no SDK import."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from guard import need
from ws_clean_eof_gate import (
    CASES,
    RECEIPT,
    SIDES,
    checked_context,
    pip_receipt,
    put,
    read,
    verify_raw,
)
from ws_clean_eof_probe import env_for

HERE = Path(__file__).resolve().parent


def verify_ws_clean_eof(evidence, context, baseline, candidate, anchor):
    provenance = checked_context(baseline, candidate, anchor, context)
    observed = verify_raw(evidence, provenance, anchor)
    need(
        json.loads(read(evidence / RECEIPT)) == observed,
        "WS completion receipt differs from independent raw evidence",
    )
    return {
        "status": observed["status"],
        "actual_cases": observed["actual_cases"],
        "focused_count": len(observed["focused_nodes"]),
        "timing_or_speed_credit": None,
    }


def run(baseline, candidate, anchor, evidence, workroot, context):
    need(HERE == candidate.resolve() / "scripts/perf/v143", "wrong WS adapter import")
    need(
        Path(sys.executable).absolute() == workroot.resolve() / "ws-venv/bin/python",
        "wrong WS qualifier venv",
    )
    provenance = checked_context(baseline, candidate, anchor, context)
    pip_receipt(evidence, anchor)
    raw = evidence / "ws-clean-eof"
    raw.mkdir()
    work = workroot / "ws-clean-eof-work"
    work.mkdir()
    home = work / "focused"
    home.mkdir()
    probe = HERE / "ws_clean_eof_probe.py"
    prefix = [sys.executable, "-B", "-s", str(probe)]
    with (raw / "pytest.log").open("xb") as log:
        proc = subprocess.run(
            [*prefix, "focused", str(candidate), str(raw), str(home)],
            cwd=home,
            env=env_for(candidate, home),
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=120,
        )
    need(proc.returncode == 0, "WS focused tests failed; see pytest.log")
    for side, source in zip(SIDES, (baseline, candidate, anchor), strict=True):
        folder = raw / side
        folder.mkdir()
        sidework = work / side
        sidework.mkdir()
        for name in CASES[side]:
            case = folder / name
            case.mkdir()
            with (case / "probe.log").open("xb") as log:
                proc = subprocess.run(
                    [
                        *prefix,
                        "observe",
                        str(source.resolve()),
                        str(case),
                        str(sidework),
                        side,
                        name,
                    ],
                    cwd=sidework,
                    env=env_for(source.resolve(), sidework),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=45,
                )
            need(proc.returncode == 0, "WS ordinary probe did not complete: " + side + "/" + name)
    need(
        provenance == checked_context(baseline, candidate, anchor, context),
        "source drift during WS gate",
    )
    result = verify_raw(evidence, provenance, anchor)
    put(evidence / RECEIPT, result)
    verify_ws_clean_eof(evidence, context, baseline, candidate, anchor)
