"""P08: real CSV columnar input and local Parquet delivery; parse-phase peak separately."""

import hashlib
import json
import time
import tracemalloc
from unittest.mock import patch

CASES = [
    {
        "id": "p08",
        "profiles": ["ordinary", "large", "padded-header-only"],
        "expected_baseline_failure": False,
    }
]


def run(case, profile, seed, workdir):
    import pyarrow as pa
    import pyarrow.csv as pacsv
    import pyarrow.parquet as pq

    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline import columnar_lane as lane
    from tram.pipeline.executor import PipelineExecutor
    from tram.serializers.csv_serializer import CsvSerializer

    if case != "p08" or profile not in CASES[0]["profiles"]:
        raise ValueError("unknown P08 case/profile")
    empty = profile == "padded-header-only"
    n = 0 if empty else 24_576 if profile == "large" else 64
    header = b"id,value,pad\r\n"
    padding = "p" * (384 if profile == "large" else 12)
    ids = [f"{i:06}" for i in range(n)]
    values = [f"v{(i * 17 + seed) % 97:02}" for i in range(n)]
    payload = header + (
        b" \t\v\f\r\n" * 175_000
        if empty
        else "".join(f"{i},{v},{padding}\r\n" for i, v in zip(ids, values, strict=True)).encode()
    )
    src, dest = workdir / "in", workdir / "out"
    src.mkdir()
    dest.mkdir()
    (src / "input.csv").write_bytes(payload)
    config = PipelineConfig(
        name="csv-preflight",
        source={
            "type": "local",
            "path": str(src),
            "file_pattern": "*.csv",
            "skip_processed": False,
        },
        serializer_in={"type": "csv"},
        serializer_out={"type": "parquet"},
        transforms=[{"type": "project", "fields": {"identifier": "id", "value": "value"}}],
        sinks=[{"type": "local", "path": str(dest), "filename_template": "part.parquet"}],
    )
    original = lane.transform_chunk_columnar
    hits = 0

    def observed(*args, **kwargs):
        nonlocal hits
        value = original(*args, **kwargs)
        hits += int(value is not None)
        return value

    with patch.object(lane, "transform_chunk_columnar", observed):
        begin = time.perf_counter()
        ctx = PipelineExecutor().batch_run(config)
        elapsed = time.perf_counter() - begin

    # A second, untimed real CSV parse. Input bytes are allocated before tracing;
    # this is incremental Python allocation and explicitly excludes Arrow-native buffers.
    tracemalloc.start()
    try:
        table = lane._read_table(payload, CsvSerializer({}), pa, pacsv, pq)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    expected = pa.table(
        {"identifier": pa.array(ids, type=pa.string()), "value": pa.array(values, type=pa.string())}
    )
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    received = pq.read_table(dest / "part.parquet") if files == ["part.parquet"] else None
    output_ok = files == [] if empty else (received is not None and received.equals(expected))
    observed_rows = [] if received is None else received.to_pylist()
    out_bytes = sum((dest / f).stat().st_size for f in files)
    obs = {
        "status": ctx.status.value,
        "error": ctx.error,
        "errors": list(ctx.errors),
        "records_in": ctx.records_in,
        "records_out": ctx.records_out,
        "skipped": ctx.records_skipped,
        "failed": ctx.records_failed,
        "dlq": ctx.dlq_count,
        "source_bytes": ctx.bytes_in,
        "sink_bytes": ctx.bytes_out,
        "files": files,
        "disposition": ctx.disposition,
        "native_chunks": hits,
        "schema": None if received is None else [(f.name, str(f.type)) for f in received.schema],
        "rows_sha256": hashlib.sha256(
            json.dumps(observed_rows, separators=(",", ":")).encode()
        ).hexdigest(),
    }
    correct = (
        output_ok
        and hits == 1
        and ctx.status.value == "success"
        and ctx.error is None
        and not ctx.errors
        and not ctx.spool
        and ctx.records_in == ctx.records_out == n
        and ctx.bytes_in == len(payload)
        and ctx.bytes_out == out_bytes
        and ctx.records_skipped
        == ctx.records_failed
        == ctx.dlq_count
        == ctx.dlq_failed
        == ctx.dlq_succeeded
        == 0
        and ctx.disposition == ({} if empty else {"local": {"delivered": n}})
        and table.column_names == ["id", "value", "pad"]
        and all(f.type == pa.string() for f in table.schema)
        and table["id"].to_pylist() == ids
        and table["value"].to_pylist() == values
        and table["pad"].to_pylist() == [padding] * n
    )
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": correct,
        "observables": obs,
        "metrics": {"csv_read_python_peak_bytes": peak},
        "failure_witness": None if correct else {"kind": "unexpected-output-or-columnar-read"},
    }
