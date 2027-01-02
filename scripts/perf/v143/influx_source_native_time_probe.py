"""Actual finite loopback query, real SDK/source and installed CLI entry point."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import runpy
import subprocess
import sys
import traceback
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from influx_source_native_time_gate import RUNTIME, TEST, put


def runtime_identity(src):
    from tram.cli import main as cli
    from tram.connectors import file_sink_common
    from tram.connectors.influxdb import source
    from tram.connectors.local import sink
    from tram.models import pipeline
    from tram.pipeline import executor, loader
    from tram.serializers import json_serializer

    modules = [source, cli, sink, file_sink_common, json_serializer, executor, loader, pipeline]
    result = {}
    for mod in modules:
        file = Path(mod.__file__).resolve()
        path = file.relative_to(src).as_posix()
        result[path] = hashlib.sha256(file.read_bytes()).hexdigest()
    assert set(result) == set(RUNTIME), result
    return result


def sdk_identity():
    import influxdb_client

    package = importlib.metadata.distribution("influxdb-client")
    module = Path(influxdb_client.__file__).resolve()
    return {
        "version": package.version,
        "python": platform.python_version(),
        "prefix": sys.prefix,
        "executable": sys.executable,
        "module": str(module),
        "distribution_module": str(package.locate_file("influxdb_client/__init__.py").resolve()),
        "module_sha256": hashlib.sha256(module.read_bytes()).hexdigest(),
    }


def cli_entry(src, folder):
    # Execute the actually installed 'tram' console script in a new process,
    # after proving precisely which product and SDK files it will use.
    put(folder / "cli-imports.json", {"imports": runtime_identity(src), "sdk": sdk_identity()})
    executable = Path(sys.executable).parent / "tram"
    sys.argv = [str(executable), "run", str(folder / "pipeline.yaml")]
    runpy.run_path(str(executable), run_name="__main__")


def probe(src, candidate, folder, arm):
    from influxdb_client import InfluxDBClient

    from tram.connectors.influxdb.source import InfluxDbSource

    helper = runpy.run_path(str(candidate / TEST))
    query, wire, _ = helper["flux_fixture"](arm == "timestamp")
    imports = runtime_identity(src)
    sdk = sdk_identity()
    (folder / "fixture.csv").write_bytes(wire)
    (folder / "out").mkdir()
    with helper["flux_endpoint"](wire) as (url, requests):
        port = urlsplit(url).port
        cfg = {
            "url": url,
            "org": "offline-synthetic",
            "token": "fictional-fixture",
            "query": query,
            "timeout": 4,
        }
        with InfluxDBClient(url=url, org=cfg["org"], token=cfg["token"], timeout=4000) as client:
            tables = client.query_api().query(query)
            native = [record.values for table in tables for record in table.records]
        parsed = [
            {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}
            for row in native
        ]
        types = [
            {k: type(v).__module__ + "." + type(v).__qualname__ for k, v in row.items()}
            for row in native
        ]
        items, error, events = [], None, []
        close = InfluxDBClient.close.__code__
        previous = sys.getprofile()

        def observe(frame, event, _arg):
            if frame.f_code is close and event in ("call", "return"):
                events.append(event)

        try:
            sys.setprofile(observe)
            for raw, meta in InfluxDbSource(cfg).read():
                items.append({"raw": raw.decode(), "data": json.loads(raw), "meta": meta})
        except Exception as exc:
            error = {
                "class": type(exc).__name__,
                "cause": type(exc.__cause__).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(),
            }
        finally:
            sys.setprofile(previous)
        put(
            folder / "direct.json",
            {
                "native_rows": parsed,
                "native_types": types,
                "table_lengths": [len(table.records) for table in tables],
                "source_items": items,
                "error": error,
                "normal_close_events": events,
                "imports": imports,
                "sdk": sdk,
            },
        )
        doc = {
            "version": "1",
            "pipeline": {
                "name": "influx-source-check",
                "enabled": False,
                "schedule": {"type": "manual"},
                "source": {"type": "influxdb", **cfg},
                "serializer_in": {"type": "json"},
                "serializer_out": {"type": "json"},
                "sinks": [
                    {
                        "type": "local",
                        "path": str(folder / "out"),
                        "file_mode": "single",
                        "filename_template": "checked.json",
                    }
                ],
                "on_error": "abort",
            },
        }
        put(folder / "pipeline.yaml", doc)
        cmd = [sys.executable, "-B", "-s", __file__, "cli", str(src), str(folder)]
        child = subprocess.Popen(
            cmd, cwd=Path.cwd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        try:
            stdout, stderr = child.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            child.kill()
            stdout, stderr = child.communicate()
            (folder / "cli.stdout").write_bytes(stdout)
            (folder / "cli.stderr").write_bytes(stderr)
            raise
        (folder / "cli.stdout").write_bytes(stdout)
        (folder / "cli.stderr").write_bytes(stderr)
        # Synthetic request bodies only. Do not collect authorization headers.
        put(
            folder / "requests.json",
            {
                "response_bytes": len(wire),
                "response_sha256": hashlib.sha256(wire).hexdigest(),
                "status": 200,
                "requests": requests,
            },
        )
    # Returning from the real fixture context establishes server shutdown/join.
    put(
        folder / "result.json",
        {
            "port": port,
            "listener_closed": True,
            "probe_pid": os.getpid(),
            "cli_pid": child.pid,
            "cli_rc": child.returncode,
            "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
            "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
        },
    )


if __name__ == "__main__":
    if sys.argv[1] == "cli":
        cli_entry(Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve())
    else:
        _, _, src, candidate, folder, arm = sys.argv
        probe(Path(src).resolve(), Path(candidate).resolve(), Path(folder).resolve(), arm)
