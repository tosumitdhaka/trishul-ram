"""CSV shard correctness: actual two-process CLI, complete consumer rows and receipts."""

import csv
import hashlib
import io
import json
import os
import random
import re
import time
from pathlib import Path
from unittest.mock import patch

_WITNESS = {"kind": "first-nonempty-csv-shard-lost-header"}
CASES = [
    {
        "id": "c02",
        "profiles": ["header", "control"],
        "expected_baseline_failure": {
            "header": {
                "source_shas": [
                    "d245811f754d62e2b69b4bd6698c09e2c7ebe1ce",
                    "2acd485cd6b4f5b5a77db716e222bba89d3f3959",
                    "e00f7dc27a931f4d1e9394be6dac98b74677378c",
                    "c7c02368806411e12682191dad5f35f8eda91f8f",
                ],
                "failure_witness": _WITNESS,
            }
        },
    }
]


def run(case, profile, seed, workdir):
    # Target imports must happen after the frozen runner selected the source tree.
    from typer.testing import CliRunner

    import tram
    from tram.cli.main import app
    from tram.connectors.local.sink import LocalSink
    from tram.connectors.local.source import LocalSource
    from tram.pipeline import process_sharding

    if case != "c02" or profile not in {"header", "control"}:
        raise ValueError("invalid C02 case/profile")
    target = Path(tram.__file__).resolve().parents[1]
    assert Path(process_sharding.__file__).resolve().is_relative_to(target)
    src = workdir / "in"
    src.mkdir()
    dst = workdir / "out"
    output = dst / "result.csv"
    rng = random.Random(seed)
    rows = [{"i": i, "v": ("r" * 80) + f"-{rng.randrange(10**8):08}"} for i in range(120)]
    (src / "rows.ndjson").write_bytes(
        b"".join(json.dumps(row, separators=(",", ":")).encode() + b"\n" for row in rows)
    )
    start_row = 90 if profile == "header" else 0
    cfg = {
        "name": "bench-c02",
        "process_workers": 2,
        "on_error": "abort",
        "source": {
            "type": "local",
            "path": str(src),
            "file_pattern": "rows.ndjson",
            "skip_processed": False,
        },
        "serializer_in": {"type": "ndjson"},
        "serializer_out": {"type": "csv"},
        "transforms": [
            {"type": "filter", "condition": f"i >= {start_row}"},
            {"type": "project", "fields": {"id": "i", "payload": "v"}},
        ],
        "sinks": [{"type": "local", "path": str(dst), "filename_template": "result.csv"}],
    }
    config = workdir / "pipeline.yaml"
    config.write_text(json.dumps(cfg), encoding="utf-8")  # JSON is a valid YAML mapping.
    exp = io.StringIO(newline="")
    writer = csv.writer(exp)
    writer.writerow(("id", "payload"))
    writer.writerows((row["i"], row["v"]) for row in rows[start_row:])
    expected = exp.getvalue().encode()
    real_pool = process_sharding.ProcessPoolExecutor
    real_write, real_commit, real_finalize = LocalSink.write, LocalSink.commit, LocalSource.finalize
    workers, confirmed, finalized = [], [], []
    timings = {}

    def tracked_pool(*args, **kwargs):
        workers.append(kwargs["max_workers"])
        return real_pool(*args, **kwargs)

    def tracked_write(self, data, meta):
        result = real_write(self, data, meta)
        timings.setdefault("first_completed_write_seconds", time.perf_counter() - start)
        return result

    def tracked_commit(self, *args, **kwargs):
        receipt = real_commit(self, *args, **kwargs)
        confirmed.append(receipt.confirmed)
        if receipt.confirmed and output.is_file():
            timings.setdefault("first_visible_confirmed_seconds", time.perf_counter() - start)
        return receipt

    def tracked_finalize(self, meta, *, success):
        result = real_finalize(self, meta, success=success)
        finalized.append(success)
        return result

    start = time.perf_counter()
    # A fresh forkserver's preloaded workers must import this side's TRAM, not
    # an unrelated installation on PYTHONPATH.
    with (
        patch.dict(os.environ, {"PYTHONPATH": str(target)}),
        patch.object(process_sharding, "ProcessPoolExecutor", tracked_pool),
        patch.object(LocalSink, "write", tracked_write),
        patch.object(LocalSink, "commit", tracked_commit),
        patch.object(LocalSource, "finalize", tracked_finalize),
    ):
        cli = CliRunner().invoke(app, ["run", str(config)], color=False, env={"COLUMNS": "180"})
    elapsed = time.perf_counter() - start
    if cli.exception:
        raise RuntimeError("TRAM CLI failed: " + cli.output[-1000:]) from cli.exception
    counts = re.search(r"Completed: (\d+) records in, (\d+) out, (\d+) skipped", cli.output)
    counters = list(map(int, counts.groups())) if counts else None
    raw = output.read_bytes() if output.is_file() else b""
    visible = sorted(str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file())
    effects_ok = (
        cli.exit_code == 0
        and counters == [len(rows), len(rows) - start_row, 0]
        and visible == ["result.csv"]
        and workers == [2]
        and confirmed == [True, True]
        and finalized == [True]
    )
    observed = {
        "exit": cli.exit_code,
        "counts": counters,
        "visible_files": visible,
        "worker_counts": workers,
        "confirmed": confirmed,
        "source_finalized": finalized,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    ok = effects_ok and raw == expected
    lost_only_header = (
        profile == "header"
        and effects_ok
        and raw == expected.removeprefix(b"id,payload\r\n")
        and raw != expected
    )
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": ok,
        "observables": observed,
        "failure_witness": None
        if ok
        else (_WITNESS if lost_only_header else {"kind": "unexpected-csv-parity"}),
        "metrics": timings,
    }
