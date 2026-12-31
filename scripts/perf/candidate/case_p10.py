"""P10: NDJSON chunk traversal, standard object-line control and real local pipeline."""

from __future__ import annotations

import hashlib
import json
import time

CASES = [{
    "id": "p10-ndjson", "profiles": ["array", "object", "small-lines", "pipeline"],
    "expected_baseline_failure": False,
}]


def _canonical(rows):
    return json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def run(case, profile, seed, workdir):
    from tram.serializers.ndjson_serializer import NdjsonSerializer

    n = {"array": 60_000, "object": 8_192, "small-lines": 8_192, "pipeline": 2_048}[profile]
    size = 32 if profile == "array" else 64
    records = [{"id": i + seed, "data": "हिंदी" if i % 23 == 0 else "text"} for i in range(n)]
    if profile == "small-lines":
        # Adverse control: empty arrays, permissive scalars and one-object arrays.
        # These lines do not benefit from large-array drainage.
        lines = []
        for i, record in enumerate(records):
            if i % 2 == 0:
                lines.extend((b"[]", _canonical([record])))
            else:
                records[i] = {"_value": i + seed}
                lines.append(_canonical(i + seed))
        wire = b"\r\n".join(lines)
    elif profile != "object":
        # One object starts an incomplete chunk, then a single array spans many chunks.
        records[-1] = {"_value": None}
        wire = _canonical(records[0]) + b"\r\n" + _canonical([*records[1:-1], None])
    else:
        wire = b"\n".join(_canonical(r) for r in records)
    expected = _canonical(records)

    if profile == "pipeline":
        import tram.connectors  # noqa: F401
        import tram.serializers  # noqa: F401
        import tram.transforms  # noqa: F401
        from tram.models.pipeline import PipelineConfig
        from tram.pipeline.executor import PipelineExecutor

        inp, out = workdir / "in", workdir / "out"
        inp.mkdir()
        out.mkdir()
        (inp / "input.ndjson").write_bytes(wire)
        cfg = PipelineConfig(
            name="p10-ndjson", record_chunk_size=size,
            source={"type": "local", "path": str(inp), "file_pattern": "*.ndjson",
                    "skip_processed": False},
            serializer_in={"type": "ndjson"}, serializer_out={"type": "ndjson"},
            sinks=[{"type": "local", "path": str(out), "filename_template": "output.ndjson",
                    "file_mode": "append"}],
        )
        start = time.perf_counter()
        result = PipelineExecutor().batch_run(cfg).to_dict()
        elapsed = time.perf_counter() - start
        files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*"))
        path = out / "output.ndjson"
        actual = _canonical([json.loads(x) for x in path.read_bytes().splitlines()]) if path.is_file() else b""
        keys = ["status", "records_in", "records_out", "records_skipped", "records_failed",
                "errors", "dlq_count", "spool", "disposition"]
        obs = {key: result[key] for key in keys}
        obs["files"] = files
        ok = obs == dict(status="success", records_in=n, records_out=n, records_skipped=0,
                         records_failed=0, errors=[], dlq_count=0, spool={},
                         disposition={"local": {"delivered": n}}, files=["output.ndjson"])
    else:
        parser = NdjsonSerializer({})
        start = time.perf_counter()
        chunks = list(parser.parse_chunks(wire, size))
        elapsed = time.perf_counter() - start
        actual = _canonical([r for chunk in chunks for r in chunk])
        lengths = [len(c) for c in chunks]
        obs = {"chunks": len(chunks), "rows": sum(lengths), "chunk_size": size}
        ok = lengths == [min(size, n - i) for i in range(0, n, size)]
    obs["digest"] = hashlib.sha256(actual).hexdigest()
    ok = ok and actual == expected
    return {"elapsed_seconds": elapsed, "oracle_ok": ok, "observables": obs,
            "failure_witness": None if ok else {"kind": "consumer-or-contract"}}
