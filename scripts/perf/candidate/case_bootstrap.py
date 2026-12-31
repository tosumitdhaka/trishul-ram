"""Frozen synthetic bootstrap workloads and an independent local-file consumer oracle.

The module deliberately has no top-level TRAM import: case_runner chooses the
source tree *before* the workload imports the implementation under test.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import random
import time
from pathlib import Path

CASES = [
    {"id": f"pipeline-{fmt}", "profiles": ["ordinary", "large"], "expected_baseline_failure": False}
    for fmt in ("csv", "json")
]


def canonical(rows: list[dict]) -> bytes:
    # JSON distinguishes false/0, 1/1.0, null, missing, and ordered sequences.
    return json.dumps(
        rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def check_output(
    out: Path,
    filename: str,
    expected: bytes,
    *,
    raw: bool,
    inputs: int,
    outputs: int,
    result: dict,
) -> tuple[dict, dict | None]:
    """Check the actual consumer, not merely the producer counters.

    For exact-byte CSV pass raw=True; for JSON pass canonical(expected_rows).
    The canonical JSON [] corresponds to no output when a transform emits no rows.
    All callers supply a clean new output directory for this one run.
    """
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*"))
    path = out / filename
    expected_files = [filename] if outputs else []
    fields = (
        "status",
        "records_in",
        "records_out",
        "records_skipped",
        "records_failed",
        "dlq_count",
        "dlq_succeeded",
        "dlq_failed",
        "error",
        "errors",
        "disposition",
        "spool",
    )
    data = {k: result[k] for k in fields}
    obs = {**data, "files": files}
    want = dict(
        status="success",
        records_in=inputs,
        records_out=outputs,
        records_skipped=0,
        records_failed=0,
        dlq_count=0,
        dlq_succeeded=0,
        dlq_failed=0,
        error=None,
        errors=[],
        disposition={"local": {"delivered": outputs}} if outputs else {},
        spool={},
    )
    if data != want:
        return obs, {"kind": "run-result", "fields": sorted(k for k in want if data[k] != want[k])}
    if files != expected_files or (outputs and (path.is_symlink() or not path.is_file())):
        return obs, {"kind": "output-inventory"}
    if not outputs:
        return obs, None
    payload = path.read_bytes()
    if not raw:
        try:
            rows = json.loads(payload)
            if type(rows) is not list:
                return obs, {"kind": "non-array"}
            payload = canonical(rows)
        except (ValueError, TypeError, UnicodeError):
            return obs, {"kind": "invalid-json"}
    obs["digest"] = hashlib.sha256(payload).hexdigest()
    if payload != expected:
        return obs, {"kind": "output-content"}
    return obs, None


def run(case: str, profile: str, seed: int, workdir: Path) -> dict:
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline.executor import PipelineExecutor

    # Seeded, cross-platform, repeated values; CSV exercises quoted newlines/Unicode.
    n = {"ordinary": 128, "large": 2048}[profile]
    rng = random.Random(seed)
    rows = [
        {
            "id": i,
            "label": ('a,"b"\nजाँच' if i % 9 == 0 else "normal"),
            "amount": rng.randrange(1000),
        }
        for i in range(n)
    ]
    fmt = {"pipeline-csv": "csv", "pipeline-json": "json"}[case]
    filename = "records." + fmt
    if fmt == "csv":
        buf = io.StringIO(newline="")
        writer = csv.DictWriter(buf, fieldnames=["id", "label", "amount"])
        writer.writeheader()
        writer.writerows(rows)
        payload = expected = buf.getvalue().encode()
        count = n
        transforms = []
    else:
        payload = canonical(rows)
        selected = [r for r in rows if r["amount"] >= 500]
        expected = canonical(selected)
        count = len(selected)
        transforms = [{"type": "filter", "condition": "amount >= 500"}]
    inp, out = workdir / "input", workdir / "output"
    inp.mkdir()
    out.mkdir()
    (inp / filename).write_bytes(payload)
    cfg = PipelineConfig(
        name="bench-bootstrap-" + fmt,
        source={
            "type": "local",
            "path": str(inp),
            "file_pattern": filename,
            "skip_processed": False,
        },
        serializer_in={"type": fmt},
        serializer_out={"type": fmt},
        transforms=transforms,
        sinks=[
            {"type": "local", "path": str(out), "filename_template": filename, "overwrite": True}
        ],
    )
    t0 = time.perf_counter()
    result = PipelineExecutor().batch_run(cfg)
    elapsed = time.perf_counter() - t0
    obs, witness = check_output(
        out, filename, expected, raw=fmt == "csv", inputs=n, outputs=count, result=result.to_dict()
    )
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": witness is None,
        "observables": obs,
        "failure_witness": witness,
    }
