"""Exact-byte framed Protobuf transport. No imports from TRAM before case_runner selects a tree."""

from __future__ import annotations

import hashlib
import random
import struct
import time
import tracemalloc

CASES = [{"id": "p07", "profiles": ["ordinary", "large"], "expected_baseline_failure": False}]


def run(case, profile, seed, workdir):
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline.executor import PipelineExecutor

    count = {"ordinary": 32, "large": 16384}[profile]
    rng = random.Random(seed)
    schema = workdir / "p07bench.proto"
    schema.write_text('syntax="proto3"; message BenchP07 {uint64 id=1; bytes data=2;}')
    serializer = {
        "type": "protobuf",
        "schema_file": str(schema),
        "message_class": "BenchP07",
        "framing": "length_delimited",
    }
    # Mixed zero-length/default messages, unknown fields, noncanonical inner
    # varints and arbitrary byte fields. Only the 4-byte outer length is canonical.
    frames = []
    for i in range(count):
        msg = b"" if i % 13 == 0 else b"\x08\x81\x00\x18\x07\x12\x80\x01" + rng.randbytes(128)
        frames.append(struct.pack(">I", len(msg)) + msg)
    raw = b"".join(frames)
    del frames
    digest = hashlib.sha256(raw).hexdigest()

    def setup(label):
        root = workdir / label
        inp, out, ack = (root / x for x in ("input", "output", "acked"))
        inp.mkdir(parents=True)
        (inp / "unit.pb").write_bytes(raw)
        cfg = PipelineConfig(
            name="bench-p07",
            protobuf_passthrough=True,
            on_error="abort",
            source={
                "type": "local",
                "path": str(inp),
                "file_pattern": "*.pb",
                "skip_processed": False,
                "move_after_read": str(ack),
            },
            serializer_in=serializer,
            serializer_out=serializer,
            sinks=[{"type": "local", "path": str(out), "filename_template": "out.pb"}],
        )
        executor = PipelineExecutor()
        # Validation and publication remain timed. Only one-time descriptor
        # compilation/import is warmed before starting the per-unit measurement.
        executor._build_serializer_in(cfg)._get_message_class()
        return executor, cfg, inp, out, ack

    def consume(ctx, inp, out, ack):
        result = ctx.to_dict()
        dest = out / "out.pb"
        moved = ack / "unit.pb"
        return {
            **{
                k: result[k]
                for k in (
                    "status",
                    "records_in",
                    "records_out",
                    "records_skipped",
                    "records_failed",
                    "disposition",
                    "errors",
                    "error",
                )
            },
            "files": sorted(p.name for p in out.iterdir()) if out.exists() else [],
            "output_sha256": hashlib.sha256(dest.read_bytes()).hexdigest()
            if dest.is_file()
            else None,
            "source_moved": not (inp / "unit.pb").exists()
            and moved.is_file()
            and moved.read_bytes() == raw,
        }

    executor, config, inp, out, ack = setup("timed")
    t0 = time.perf_counter()
    result = executor.batch_run(config)
    elapsed = time.perf_counter() - t0
    observed = consume(result, inp, out, ack)

    # Separate fresh real pipeline invocation: trace *Python* peak allocations
    # during batch_run only. Includes source read and local sink, excludes fixture
    # and protobuf compilation. Not process RSS or C-extension allocations.
    executor, config, inp, out, ack = setup("allocation")
    tracemalloc.start()
    try:
        measured = executor.batch_run(config)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    measured_observed = consume(measured, inp, out, ack)
    expected = {
        "status": "success",
        "records_in": count,
        "records_out": count,
        "records_skipped": 0,
        "records_failed": 0,
        "disposition": {"local": {"delivered": count}},
        "errors": [],
        "error": None,
        "files": ["out.pb"],
        "output_sha256": digest,
        "source_moved": True,
    }
    ok = observed == expected and measured_observed == expected
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": ok,
        "observables": observed,
        "failure_witness": None if ok else {"kind": "output-or-receipt-mismatch"},
        "metrics": {"separate_batch_run_traced_peak_bytes": peak, "input_bytes": len(raw)},
    }
