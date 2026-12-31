"""Seeded end-to-end conditional field drop; validate the committed JSON output."""

from __future__ import annotations

import json
import random
import time

CASES = [
    {
        "id": "p11-drop",
        "profiles": [
            "ordinary",
            "large",
            "early-hits",
            "nested",
            "first12",
            "random-1pct-miss",
            "sparse-missing-fields",
        ],
        "expected_baseline_failure": False,
    }
]


def run(case, profile, seed, workdir):
    from case_bootstrap import canonical, check_output

    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline.executor import PipelineExecutor

    n, size = {
        "ordinary": (16384, 2),
        "large": (32768, 1024),
        "early-hits": (16384, 256),
        "nested": (4096, 256),
        "first12": (32768, 256),
        "random-1pct-miss": (32768, 256),
        "sparse-missing-fields": (32768, 256),
    }[profile]
    rng = random.Random(seed)
    allowed = [f"drop-{i}" for i in range(size)]
    field = "meta.status" if profile == "nested" else "status"
    rows, expected = [], []
    for i in range(n):
        if profile == "first12":
            value, has_field = allowed[rng.randrange(12)], True
        elif profile == "random-1pct-miss":
            value, has_field = ("keep" if rng.random() < 0.01 else allowed[0]), True
        elif profile == "sparse-missing-fields":
            value, has_field = "keep", i % 128 == 0
        else:
            value = (
                allowed[0]
                if profile == "early-hits"
                else allowed[rng.randrange(size)]
                if i % 2
                else "keep"
            )
            has_field = i % 11 != 0
        values = {"status": value} if has_field else {}
        kept = {"status": value} if has_field and value == "keep" else {}
        if profile == "nested":
            values, kept = {"meta": values}, {"meta": kept}
        rows.append({"id": i, **values})
        expected.append({"id": i, **kept})

    inp, out = workdir / "in", workdir / "out"
    inp.mkdir()
    out.mkdir()
    (inp / "data.json").write_text(json.dumps(rows))
    cfg = PipelineConfig(
        name="bench-p11-drop",
        source={
            "type": "local",
            "path": str(inp),
            "file_pattern": "data.json",
            "skip_processed": False,
        },
        serializer_in={"type": "json"},
        serializer_out={"type": "json"},
        transforms=[{"type": "drop", "fields": {field: allowed}}],
        sinks=[
            {
                "type": "local",
                "path": str(out),
                "filename_template": "result.json",
                "overwrite": True,
            }
        ],
    )
    t0 = time.perf_counter()
    result = PipelineExecutor().batch_run(cfg)
    elapsed = time.perf_counter() - t0
    obs, witness = check_output(
        out,
        "result.json",
        canonical(expected),
        raw=False,
        inputs=n,
        outputs=n,
        result=result.to_dict(),
    )
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": witness is None,
        "observables": obs,
        "failure_witness": witness,
    }
