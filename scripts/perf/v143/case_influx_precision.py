"""Separate untimed pinned-source SDK qualification; no live database."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from guard import need
from influx_precision_gate import (
    CASES,
    CHECK,
    PIP,
    RAW,
    RECEIPT,
    case_inputs,
    collect_report,
    encode,
    put,
    read,
    validate_pip,
    verify_influx_precision,
)

HERE = Path(__file__).resolve().parent


def write(path, data):
    with path.open("xb") as f:
        f.write(data)


def env(src, home):
    # Only synthetic loopback configuration via explicit recorded pipeline.
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONPATH": str(src),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "NO_PROXY": "127.0.0.1",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "COLUMNS": "220",
    }


def run(baseline, root, anchor, evidence, workroot, context):
    from influx_precision_gate import provenance

    root = root.resolve()
    need(HERE == root / "scripts/perf/v143", "wrong actual adapter import")
    before = provenance(baseline, root, anchor, context)
    validate_pip(read(evidence / PIP), read(evidence / CHECK))
    raw = evidence / RAW
    raw.mkdir()
    work = workroot / "influx-precision-work"
    work.mkdir()
    home = work / "home"
    home.mkdir()

    def invoke(mode, cwd, out, arg):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-s",
                str(HERE / "influx_precision_probe.py"),
                mode,
                str(root),
                str(out),
                str(arg),
            ],
            cwd=cwd,
            env=env(root, home),
            capture_output=True,
            timeout=120,
        )

    test = invoke("pytest", work, raw / "pytest-imports.json", raw / "junit.xml")
    write(raw / "pytest.log", test.stdout + test.stderr)
    need(test.returncode == 0, "actual focused 18-test qualification failed")
    for name in CASES:
        case = work / name
        (case / "input").mkdir(parents=True)
        requests = []

        class Recorder(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, body))
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Recorder) as server:
            port = server.server_port
            rows, config = case_inputs(name, port)
            payload = encode(rows)
            cfg = encode(config)
            write(case / "input/records.json", payload)
            write(case / "pipeline.yaml", cfg)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                cli = invoke("cli", case, raw / f"{name}.imports.json", "pipeline.yaml")
            finally:
                server.shutdown()
                worker.join()
        need(
            read(case / "input/records.json") == payload and read(case / "pipeline.yaml") == cfg,
            "actual input/config changed",
        )
        for suffix, data in (
            ("input.json", payload),
            ("config.json", cfg),
            ("stdout.log", cli.stdout),
            ("stderr.log", cli.stderr),
        ):
            write(raw / f"{name}.{suffix}", data)
        put(
            raw / f"{name}.process.json",
            {"exit": cli.returncode, "requests": len(requests), "response": 204},
        )
        need(cli.returncode == 0 and len(requests) == 1, "ordinary CLI/HTTP receipt failed")
        request, body = requests[0]
        write(raw / f"{name}.request.bin", body)
        put(
            raw / f"{name}.request.json",
            {"method": "POST", "target": request, "port": port, "response": 204},
        )
    need(
        before == provenance(baseline, root, anchor, context), "source changed during qualification"
    )
    result = collect_report(evidence, context, baseline, root, anchor)
    put(evidence / RECEIPT, result)
    need(
        verify_influx_precision(evidence, context, baseline, root, anchor) == result,
        "Precision independent readback drift",
    )
