"""Untimed ordinary A0267 native-timestamp source qualification."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from guard import need
from influx_source_native_time_gate import (
    ARMS,
    LABEL,
    RECEIPT,
    SIDES,
    TEST,
    provenance,
    put,
    verify_influx_source_native_time,
    verify_raw,
)

HERE = Path(__file__).resolve().parent


def env(src, work):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "PYTHONPATH": str(src),
        "HOME": str(work),
        "TMPDIR": str(work),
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


def checked(cmd, src, work, log, timeout):
    with log.open("x") as out:
        cp = subprocess.run(
            cmd, cwd=work, env=env(src, work), stdout=out, stderr=subprocess.STDOUT, timeout=timeout
        )
    need(cp.returncode == 0, "Influx source required actual command failed: " + str(log))


def run(baseline, candidate, anchor, ev, tmp, d):
    baseline, candidate, anchor = (p.resolve() for p in (baseline, candidate, anchor))
    ev, tmp = ev.resolve(), tmp.resolve()
    need(HERE == candidate / "scripts/perf/v143", "Influx source qualifier import root mismatch")
    provenance(d, baseline, candidate, anchor)
    raw = ev / LABEL
    raw.mkdir()
    work = tmp / (LABEL + "-work")
    work.mkdir()
    need(
        Path(sys.prefix).resolve() == tmp / (LABEL + "-venv"),
        "wrong Influx source qualification venv",
    )
    focused = (
        "import pathlib,sys,pytest;"
        "from influx_source_native_time_probe import runtime_identity,sdk_identity;"
        "from influx_source_native_time_gate import put;"
        "put(pathlib.Path(sys.argv[2]), {'imports':runtime_identity(pathlib.Path(sys.argv[1])),"
        "'sdk':sdk_identity()});sys.exit(pytest.main(sys.argv[3:]))"
    )
    cmd = [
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
    ]
    checked(cmd, candidate, work, raw / "pytest.log", 300)
    for side in SIDES:
        src = baseline if side == "baseline" else candidate
        (raw / side).mkdir()
        for arm in ARMS:
            case = raw / side / arm
            case.mkdir()
            home = work / (side + "-" + arm)
            home.mkdir()
            cmd = [
                sys.executable,
                "-B",
                "-s",
                str(HERE / "influx_source_native_time_probe.py"),
                "probe",
                str(src),
                str(candidate),
                str(case),
                arm,
            ]
            checked(cmd, src, home, case / "probe.log", 120)
    put(ev / RECEIPT, verify_raw(ev, d, baseline, candidate, anchor))
    verify_influx_source_native_time(ev, d, baseline, candidate, anchor)
