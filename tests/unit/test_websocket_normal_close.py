"""A0441: normal finite WebSocket input must complete without discarding rows."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml


def _records(count: int) -> list[dict]:
    return [{"id": i, "reading": 18 + i + int(i >= 2), "sensor": "sample"} for i in range(count)]


def _pipeline(root: Path, source: dict, template: str) -> Path:
    path = root / "pipeline.yaml"
    path.write_text(
        yaml.safe_dump({
            "version": "1",
            "pipeline": {
                "name": "finite-rows",
                "enabled": False,
                "schedule": {"type": "manual"},
                "source": source,
                "serializer_in": {"type": "json"},
                "serializer_out": {"type": "json"},
                "thread_workers": 1,
                "rate_limit_rps": 5,
                "sinks": [{
                    "type": "local",
                    "path": str(root / "out"),
                    "file_mode": "single",
                    "filename_template": template,
                }],
                "on_error": "abort",
            },
        }),
        encoding="utf-8",
    )
    return path


async def _start_cli(root: Path, yaml_path: Path, console):
    # Use the installed tram console script, with the source under test on
    # PYTHONPATH. Avoid inheriting unrelated service configuration or proxies.
    launcher = Path(sys.executable).parent / ("tram.exe" if os.name == "nt" else "tram")
    assert launcher.is_file(), "tram console entry point must be installed"
    checkout = Path(__file__).resolve().parents[2]
    tmp = root / "tmp"
    tmp.mkdir()
    env = {
        key: os.environ[key]
        for key in ("PATH", "SystemRoot", "SYSTEMROOT", "WINDIR")
        if key in os.environ
    }
    env.update({
        "HOME": str(root),
        "USERPROFILE": str(root),
        "TMPDIR": str(tmp),
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "PYTHONPATH": str(checkout),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "TRAM_STATE_DIR": str(root / "state"),
        "TRAM_SOURCE_BRIDGE_MAX_COUNT": "2",
        "NO_PROXY": "127.0.0.1,localhost",
        "NO_COLOR": "1",
        "OTEL_SDK_DISABLED": "true",
        "TZ": "UTC",
    })
    return await asyncio.create_subprocess_exec(
        str(launcher), "run", str(yaml_path), cwd=root, env=env,
        stdout=console, stderr=console,
    )


async def _reap(proc) -> None:
    if proc is None or proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=2)
    except TimeoutError:
        proc.kill()
        await proc.wait()


def _physical_files(root: Path) -> list[dict]:
    result = []
    for path in sorted((root / "out").glob("*.json")):
        raw = path.read_bytes()
        result.append({
            "filename": path.name,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "records": json.loads(raw),
        })
    return result


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _assert_success(root: Path, count: int, proc_result: dict, files: list[dict]):
    log = (root / "console.txt").read_text(encoding="utf-8")
    assert proc_result["natural_exit"] == 0, (proc_result, log, files)
    assert f"Completed: {count} records in, {count} out, 0 skipped" in log
    assert len(files) == count
    assert [file["records"] for file in files] == [[row] for row in _records(count)]


async def _websocket_case(root: Path, count: int, serve):
    records = _records(count)
    _write_json(root / "input.json", records)
    events = []
    started = time.monotonic()
    finished = asyncio.Event()
    connections = 0

    def event(kind: str, **fields) -> None:
        events.append({"s": time.monotonic() - started, "kind": kind, **fields})

    async def handler(ws):
        nonlocal connections
        connections += 1
        assert ws.remote_address[0] == "127.0.0.1"
        event("connected")
        for row in records:
            raw = json.dumps(row, separators=(",", ":")).encode("utf-8")
            await ws.send(raw.decode("utf-8"))
            event("sent", id=row["id"], bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
            # Ordinary paced sender + the documented pipeline rate limit.
            # The finite 8-message arm exceeds the bridge's count budget but
            # never asserts actual saturation or depends on timing a race.
            await asyncio.sleep(0.10)
        await ws.close(code=1000, reason="fixture complete")
        await ws.wait_closed()
        event("closed", code=ws.close_code,
              sent=ws.protocol.close_sent.code if ws.protocol.close_sent else None,
              received=ws.protocol.close_rcvd.code if ws.protocol.close_rcvd else None)
        finished.set()

    proc = None
    result = {"natural_exit": None, "post_close_timeout": False}
    files = []
    async with serve(handler, "127.0.0.1", 0, close_timeout=2) as server:
        host, port = server.sockets[0].getsockname()[:2]
        assert host == "127.0.0.1"
        config = _pipeline(
            root, {"type": "websocket", "url": f"ws://{host}:{port}/samples", "reconnect": False},
            "item.{part}.json",
        )
        try:
            with (root / "console.txt").open("wb") as console:
                proc = await _start_cli(root, config, console)
                await asyncio.wait_for(finished.wait(), timeout=15)
                try:
                    result["natural_exit"] = await asyncio.wait_for(proc.wait(), timeout=5)
                except TimeoutError:
                    result["post_close_timeout"] = True
                event("observation_ended", natural_exit=result["natural_exit"])
                files = _physical_files(root)
        finally:
            await _reap(proc)
            result["reaped_exit"] = proc.returncode if proc else None
    result["listener_closed"] = not server.is_serving()
    _write_json(root / "receipt.json", {
        **result, "events": events, "connections": connections, "physical_files": files,
    })
    assert result["listener_closed"]
    assert connections == 1
    closed = [row for row in events if row["kind"] == "closed"]
    assert len(closed) == 1
    assert closed[0]["code"] == closed[0]["sent"] == closed[0]["received"] == 1000
    _assert_success(root, count, result, files)
    assert [file["filename"] for file in files] == [
        f"item.{i:05d}.json" for i in range(1, count + 1)
    ]


@pytest.mark.parametrize("count", [0, 3, 8], ids=["empty", "three", "finite-paced"])
def test_non_reconnecting_normal_close_completes(tmp_path, count):
    # The optional installed [websocket] SDK is required for this test. The
    # release qualifier must install the supported real client (not a mock).
    server = pytest.importorskip("websockets.asyncio.server")
    asyncio.run(_websocket_case(tmp_path, count, server.serve))


def test_finite_local_pipeline_control(tmp_path):
    async def run():
        source = tmp_path / "in"
        source.mkdir()
        for row in _records(3):
            (source / f"{row['id']}.json").write_text(json.dumps(row), encoding="utf-8")
        config = _pipeline(
            tmp_path, {"type": "local", "path": str(source), "file_pattern": "*.json"},
            "item.{source_stem}.{part}.json",
        )
        proc = None
        result = {"natural_exit": None}
        try:
            with (tmp_path / "console.txt").open("wb") as console:
                proc = await _start_cli(tmp_path, config, console)
                result["natural_exit"] = await asyncio.wait_for(proc.wait(), timeout=15)
        finally:
            await _reap(proc)
            result["reaped_exit"] = proc.returncode if proc else None
        files = _physical_files(tmp_path)
        _write_json(tmp_path / "receipt.json", {**result, "physical_files": files})
        _assert_success(tmp_path, 3, result, files)

    asyncio.run(run())
