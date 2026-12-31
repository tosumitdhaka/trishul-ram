"""C01: column-to-column equality on real Parquet input/output; values and delivered rows are the oracle."""
import hashlib
import json
import random
import time
from unittest.mock import patch

# Both exact source revisions independently reproduced the same oracle witness.
_BASELINES = [
    "d245811f754d62e2b69b4bd6698c09e2c7ebe1ce",  # immutable release-audit baseline
    "2acd485cd6b4f5b5a77db716e222bba89d3f3959",  # integration base after harness
]
_WITNESS = {"kind": "both-null-equality-omission"}
CASES = [{
    "id": "c01",
    "profiles": ["nullable-small", "nullable-large", "nonnull-small", "nonnull-large"],
    "expected_baseline_failure": {
        f"nullable-{size}": {"source_shas": _BASELINES, "failure_witness": _WITNESS}
        for size in ("small", "large")
    },
}]


def run(case, profile, seed, workdir):
    import pyarrow as pa
    import pyarrow.parquet as pq

    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline import columnar_lane
    from tram.pipeline.executor import PipelineExecutor

    if case != "c01" or profile not in CASES[0]["profiles"]:
        raise ValueError(f"unrecognized C01 case/profile: {case}/{profile}")
    n = 1024 if profile.endswith("-small") else 32768
    nullable = profile.startswith("nullable-")
    rng = random.Random(seed)
    # Shuffle all patterns with fixed seed so chunk- and order-sensitive paths are covered.
    patterns = [i % 5 for i in range(n)]
    rng.shuffle(patterns)
    rows = []
    for i, p in enumerate(patterns):
        v = rng.randrange(-5000, 5000)
        a = None if nullable and p in (0, 1) else v
        b = None if nullable and p in (0, 4) else (v + 1 if p == 3 else v)
        rows.append({"id": i, "a": a, "b": b})
    table = pa.Table.from_pylist(rows)
    src, dest = workdir / "in", workdir / "out"
    src.mkdir()
    dest.mkdir()
    pq.write_table(table, src / "in.parquet", row_group_size=512)
    expected = pa.Table.from_pylist([r for r in rows if r["a"] == r["b"]], schema=table.schema)
    # Exact old wrong records, types and order, not merely a smaller count.
    old = pa.Table.from_pylist(
        [r for r in rows if r["a"] is not None and r["a"] == r["b"]], schema=table.schema
    )
    config = PipelineConfig(
        name="c01-null-equality",
        source={"type": "local", "path": str(src), "file_pattern": "*.parquet", "skip_processed": False},
        serializer_in={"type": "parquet"}, transforms=[{"type": "filter", "condition": "a == b"}],
        serializer_out={"type": "parquet"},
        sinks=[{"type": "local", "path": str(dest), "filename_template": "received.parquet"}],
    )
    native = columnar_lane.transform_chunk_columnar
    hits = 0

    def observed(*args, **kwargs):
        nonlocal hits
        result = native(*args, **kwargs)
        hits += int(result is not None)
        return result

    with patch.object(columnar_lane, "transform_chunk_columnar", observed):
        t0 = time.perf_counter()
        result = PipelineExecutor().batch_run(config)
        seconds = time.perf_counter() - t0
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    delivered = pq.read_table(dest / "received.parquet")
    disposition = result.disposition
    observables = {
        "status": result.status.value, "error": result.error, "errors": list(result.errors),
        "records_in": result.records_in, "records_out": result.records_out,
        "skipped": result.records_skipped, "failed": result.records_failed, "dlq": result.dlq_count,
        "sink_disposition": disposition, "output_files": files,
        "columns": [(f.name, str(f.type)) for f in delivered.schema],
        "row_order_sha256": hashlib.sha256(
            json.dumps(delivered.to_pylist(), separators=(",", ":"), ensure_ascii=True).encode()
        ).hexdigest(),
        "columnar_chunks": hits,
    }
    healthy = (
        result.status.value == "success" and result.error is None and not result.errors
        and result.records_in == n and result.records_out == delivered.num_rows
        and result.records_skipped == result.records_failed == result.dlq_count == 0
        and result.bytes_in == (src / "in.parquet").stat().st_size
        and result.bytes_out == (dest / "received.parquet").stat().st_size
        and hits == 1 and files == ["received.parquet"]
        and not (dest / "received.parquet").is_symlink() and not result.spool
        and result.dlq_succeeded == result.dlq_failed == 0
        and disposition == {"local": {"delivered": delivered.num_rows}}
    )
    ok = healthy and delivered.equals(expected)
    witness = None if ok else {"kind": "unexpected-c01-output-or-receipt"}
    if healthy and nullable and not ok and delivered.equals(old):
        witness = _WITNESS
    return {"elapsed_seconds": seconds, "oracle_ok": ok, "observables": observables, "failure_witness": witness}
