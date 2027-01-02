"""Actual source-bound producer entry point; ordinary successful local recorder."""

from __future__ import annotations

import importlib
import inspect
import sys
from importlib.metadata import distribution, version
from pathlib import Path

from guard import digest, need
from influx_precision_gate import FOCUSED, RUNTIME, SDK_ID, SDK_SOURCE, UNIT, put, read


def identity(source):
    actual = {}
    for f in RUNTIME:
        module = importlib.import_module(f.removesuffix(".py").replace("/", "."))
        p = Path(module.__file__).resolve()
        need(p == source / f, "wrong loaded TRAM source: " + f)
        actual[f] = digest(read(p))
    from influxdb_client import Point, WritePrecision
    from influxdb_client.client.write_api import WriteApi

    dist = distribution("influxdb-client")
    files = (WritePrecision, Point, WriteApi)
    root = Path(dist.locate_file("")).resolve()
    need(root.is_relative_to(Path(sys.prefix).resolve()), "SDK not in isolated venv")
    hashes = {}
    for obj in files:
        p = Path(inspect.getsourcefile(obj)).resolve()
        rel = p.relative_to(root).as_posix()
        need(
            rel in SDK_SOURCE and p == Path(dist.locate_file(rel)).resolve(),
            "wrong installed SDK source",
        )
        hashes[rel] = digest(read(p))
    sdk = {
        "version": version("influxdb-client"),
        "source_sha256": hashes,
        "precision": {n: getattr(WritePrecision, n) for n in ("NS", "US", "MS", "S")},
        "write_precision_keyword": "write_precision"
        in inspect.signature(WriteApi.write).parameters,
    }
    need(sdk == SDK_ID, "wrong exact supported SDK implementation")
    return {"runtime_sha256": actual, "sdk": sdk}


def invoke(mode, source, output, arg):
    record = identity(source)
    put(output, record)
    if mode == "cli":
        from tram.cli.main import app

        sys.argv = ["tram", "run", arg]
        app()
    elif mode == "pytest":
        import pytest

        code = pytest.main(
            [
                "-q",
                "-p",
                "no:cacheprovider",
                "-o",
                "addopts=",
                "-o",
                "log_cli=false",
                "-o",
                "junit_family=xunit2",
                "-o",
                "junit_logging=no",
                "--rootdir",
                str(source),
                "--junitxml",
                arg,
                "--basetemp",
                str(Path.cwd() / "pytest"),
                str(source / UNIT),
                str(source / FOCUSED),
            ]
        )
        need(
            int(code) == 0 and identity(source) == record, "focused tests or source identity failed"
        )
    else:
        raise ValueError("unknown ordinary producer")


if __name__ == "__main__":
    invoke(sys.argv[1], Path(sys.argv[2]).resolve(), Path(sys.argv[3]), sys.argv[4])
