"""Synthetic Local workloads: pinned clock / run ID and actual product entry.

The caller supplies only an isolated exact checkout, a temporary work directory,
and a fixture server bound to loopback. Observers delegate to the real sink and
receipt methods. No product changes; no external data or targets.
"""

import datetime as dt
import importlib.metadata as md
import json
import resource
import sys
import time
from pathlib import Path

from guard import digest, need

CLOCK = dt.datetime(2031, 2, 3, 4, 5, 6, tzinfo=dt.UTC)
RUN_ID = "12345678-1234-4123-8123-123456789abc"
SAFE = "{pipeline}_{run_id}_{part}.bin"
LEGACY = "{pipeline}_{timestamp}.bin"
REQUIRED_RECEIPT = {"tier": "fsynced_local", "confirmed": True, "notes": ""}


def check_imports(root):
    paths = {}
    for name, m in list(sys.modules.items()):
        if (name == "tram" or name.startswith("tram.")) and getattr(m, "__file__", None):
            paths[name] = Path(m.__file__).resolve().relative_to(root).as_posix()
    need(
        paths.get("tram") == "tram/__init__.py" and len(paths) > 1,
        "wrong or missing imported source",
    )
    return paths


def cli(root, w):
    import tram.connectors.file_sink_common as common
    from tram.cli.main import app
    from tram.connectors.local.sink import LocalSink
    from tram.pipeline.executor import PipelineExecutor

    common.utc_now = lambda: CLOCK
    events = {"writes": [], "receipts": []}
    original = common.LocalRollingBackend.write_bytes

    def write(self, handle, path, data):
        start = time.perf_counter_ns()
        result = original(self, handle, path, data)
        events["writes"].append(
            {
                "name": Path(path).name,
                "bytes": len(data),
                "sha256": digest(data),
                "ns": time.perf_counter_ns() - start,
            }
        )
        return result

    common.LocalRollingBackend.write_bytes = write
    commit = LocalSink.commit

    def observe_commit(self, *args, **kwargs):
        obj = commit(self, *args, **kwargs)
        events["receipts"].append(
            {"tier": obj.tier.value, "confirmed": obj.confirmed, "notes": obj.notes}
        )
        return obj

    LocalSink.commit = observe_commit
    batch = PipelineExecutor.batch_run

    def record_batch(self, cfg, *args, **kwargs):
        need(not args and "run_id" not in kwargs, "unexpected CLI run invocation")
        # One fixed, valid per-attempt run ID controls only generated names.
        obj = batch(self, cfg, run_id=RUN_ID, **kwargs)
        events["batch"] = {
            "status": obj.status.value,
            "in": obj.records_in,
            "out": obj.records_out,
            "skipped": obj.records_skipped,
            "failed": obj.records_failed,
            "error": obj.error,
            "errors": obj.errors,
        }
        events["effective_template"] = cfg.sinks[0].filename_template
        return obj

    PipelineExecutor.batch_run = record_batch
    start = time.perf_counter_ns()
    code = app(prog_name="tram", args=["run", str(w / "pipeline.yml")], standalone_mode=False)
    elapsed = time.perf_counter_ns() - start
    if code is not None:
        need(type(code) is int, "unexpected CLI result")
        if code:
            raise SystemExit(code)
    events.update(
        entry_ns=elapsed,
        entry="tram run",
        fixed_clock=CLOCK.isoformat(),
        run_id=RUN_ID,
        imports=check_imports(root),
        versions={n: md.version(n) for n in ("typer", "pydantic", "orjson", "pyyaml", "httpx")},
        self_rss_highwater_KiB=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    )
    with (w / "worker.json").open("x") as f:
        json.dump(events, f, sort_keys=True)


def focused(root, w):
    import pytest

    import tram

    need(Path(tram.__file__).resolve() == root / "tram/__init__.py", "pytest resolved wrong source")
    # Use exact checked-out test module with no implicit collection skipping.
    code = pytest.main(
        [
            str(root / "tests/unit/test_rest_local_part_identity.py"),
            "-q",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            "--junitxml=" + str(w / "tests.xml"),
        ]
    )
    raise SystemExit(code)


def main():
    mode, src, folder = sys.argv[1:]
    root = Path(src).resolve()
    w = Path(folder).resolve()
    sys.path.insert(0, str(root))
    if mode == "cli":
        cli(root, w)
    elif mode == "tests":
        focused(root, w)
    elif mode == "manager":
        # Imported lazily so ordinary trials need no live manager process.
        from case_nlocal import manager_witness

        manager_witness(root, w)
    else:
        raise ValueError("unknown fixture mode")


if __name__ == "__main__":
    main()
