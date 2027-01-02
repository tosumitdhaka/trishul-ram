"""Owned finite code-1000 loopback and Local controls. SDK imports only in probe subprocess."""

from __future__ import annotations

import asyncio
import importlib
import importlib.metadata as metadata
import os
import platform
import sys
import time
from pathlib import Path

import yaml
from guard import digest, need
from ws_clean_eof_gate import CASES, EXISTING, FOCUSED, RUNTIME, config, encode, put, read, rows

HERE = Path(__file__).resolve().parent


def sdk():
    import websockets

    dist = metadata.distribution("websockets")
    path = Path(websockets.__file__).resolve()
    dist_path = Path(dist.locate_file("websockets/__init__.py")).resolve()
    need(
        path == dist_path and websockets.__version__ == dist.version == "14.2",
        "wrong real installed WS SDK",
    )
    return {
        "version": dist.version,
        "python": platform.python_version(),
        "prefix": str(Path(sys.prefix).resolve()),
        "executable": str(Path(sys.executable).absolute()),
        "module": str(path),
        "distribution_module": str(dist_path),
        "module_sha256": digest(read(path)),
    }


def imports(source):
    result = {}
    for file in RUNTIME:
        module = importlib.import_module(file.removesuffix(".py").replace("/", "."))
        path = Path(module.__file__).resolve()
        need(path == source / file, "wrong real WS imported source: " + file)
        result[file] = digest(read(path))
    from tram.core.config import source_bridge_max_bytes, source_bridge_max_count

    return {
        "imports": result,
        "sdk": sdk(),
        "bridge_limits": [source_bridge_max_count(), source_bridge_max_bytes()],
    }


def env_for(source, home):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(home),
        "TMPDIR": str(home),
        "TRAM_STATE_DIR": str(home / "state"),
        "PYTHONPATH": str(source),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "TZ": "UTC",
        "LC_ALL": "C.UTF-8",
        "PYTHONHASHSEED": "0",
        "NO_COLOR": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "OTEL_SDK_DISABLED": "true",
        "TRAM_SOURCE_BRIDGE_MAX_COUNT": "2",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }


def snapshot(out):
    files = []
    for f in sorted(out.iterdir()):
        data = read(f)
        files.append({"name": f.name, "bytes": len(data), "sha256": digest(data)})
    return files


async def observe(source, case, work, side, name):
    n, transport, old = CASES[side][name]
    (case / "out").mkdir()
    home = work / name
    home.mkdir()
    put(case / "input.json", rows(n))
    started = time.monotonic_ns()
    events = []
    conn = 0
    process = None
    observed = None
    timed = False
    before = []
    cleanup_signal = None
    deadline = 4 if old else 5 if transport == "ws" else 15

    def event(kind, **values):
        events.append({"kind": kind, "ns": time.monotonic_ns() - started, **values})

    ready = asyncio.Event()

    async def handler(ws):
        nonlocal conn
        conn += 1
        event("accepted", host=ws.remote_address[0])
        for row in rows(n):
            body = encode(row)
            await ws.send(body.decode())
            event("sent", id=row["id"], bytes=len(body), sha256=digest(body))
            await asyncio.sleep(0.1)
        await ws.close(code=1000, reason="fixture complete")
        await ws.wait_closed()
        event(
            "closed",
            code=ws.close_code,
            sent=ws.protocol.close_sent.code if ws.protocol.close_sent else None,
            received=ws.protocol.close_rcvd.code if ws.protocol.close_rcvd else None,
            reason=ws.close_reason,
        )
        ready.set()

    async def run(port=None):
        nonlocal process, observed, timed, before, cleanup_signal
        (case / "pipeline.yaml").write_text(
            yaml.safe_dump(config(case, transport, port), sort_keys=False)
        )
        with (case / "console.log").open("xb") as log:
            try:
                if transport == "local":
                    event("local-start")
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-B",
                    "-s",
                    str(HERE / "ws_clean_eof_probe.py"),
                    "cli",
                    str(source),
                    str(case),
                    cwd=home,
                    env=env_for(source, home),
                    stdout=log,
                    stderr=log,
                )
                if transport == "ws":
                    await asyncio.wait_for(ready.wait(), timeout=15)
                try:
                    observed = await asyncio.wait_for(process.wait(), timeout=deadline)
                except TimeoutError:
                    timed = True
                    observed = process.returncode
                event("observation", natural_rc=observed, deadline_seconds=deadline)
                before = snapshot(case / "out")
            finally:
                if process is not None and process.returncode is None:
                    process.terminate()
                    cleanup_signal = "terminate"
                    try:
                        await asyncio.wait_for(process.wait(), timeout=2)
                    except TimeoutError:
                        process.kill()
                        cleanup_signal = "kill-after-terminate"
                        await process.wait()
        event("reaped", reaped_rc=process.returncode, cleanup_signal=cleanup_signal)

    closed = None
    if transport == "ws":
        from websockets.asyncio.server import serve

        async with serve(handler, "127.0.0.1", 0, close_timeout=2) as server:
            host, port = server.sockets[0].getsockname()[:2]
            need(host == "127.0.0.1", "unexpected listener")
            event("listener", host=host, port=port)
            await run(port)
        closed = not server.is_serving()
    else:
        inp = case / "input"
        inp.mkdir()
        for row in rows(n):
            put(inp / f"{row['id']}.json", row)
        await run()

    put(
        case / "result.json",
        {
            "sdk": sdk(),
            "events": events,
            "deadline_seconds": deadline,
            "connections": conn,
            "listener_closed": closed,
            "natural_rc": observed,
            "post_close_timeout": timed,
            "cleanup_signal": cleanup_signal,
            "reaped_rc": process.returncode,
            "before_cleanup": before,
            "after_cleanup": snapshot(case / "out"),
        },
    )


def cli(source, case):
    put(case / "cli-imports.json", imports(source))
    from tram.cli.main import app

    sys.argv = ["tram", "run", str(case / "pipeline.yaml")]
    app()


def focused(source, raw, work):
    import pytest

    put(raw / "pytest-imports.json", imports(source))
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
            str(raw / "pytest.xml"),
            "--basetemp",
            str(work / "pytest"),
            str(source / FOCUSED),
            str(source / EXISTING),
        ]
    )
    need(int(code) == 0, "focused WS actual tests failed")


if __name__ == "__main__":
    action = sys.argv[1]
    source = Path(sys.argv[2]).resolve()
    if action == "cli" and len(sys.argv) == 4:
        cli(source, Path(sys.argv[3]).resolve())
    elif action == "focused" and len(sys.argv) == 5:
        focused(source, Path(sys.argv[3]).resolve(), Path(sys.argv[4]).resolve())
    elif action == "observe" and len(sys.argv) == 7:
        asyncio.run(
            observe(
                source,
                Path(sys.argv[3]).resolve(),
                Path(sys.argv[4]).resolve(),
                sys.argv[5],
                sys.argv[6],
            )
        )
    else:
        raise ValueError("unknown WS producer mode")
