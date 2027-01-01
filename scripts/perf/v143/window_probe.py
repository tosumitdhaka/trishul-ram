"""Fresh-process WINDOW probe. Only private synthetic local files and SQLite."""

import hashlib
import json
import os
import random
import resource
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

T = 1735689600
A = ("a\x1fb", "c")
B = ("a", "b\x1fc")


def need(value, detail):
    if not value:
        raise ValueError(detail)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).encode()


def events():
    def row(g, delta, val):
        return {"a": g[0], "b": g[1], "t": T + delta, "v": val}

    return [row(A, 1, 11), row(B, 1, 21), row(B, 61, 22), row(A, 61, 12)], [
        row(("tick", "advance"), 240, 100)
    ]


def pipe(folder, v2):
    opts = dict(
        type="window_aggregate",
        group_by=["a", "b"],
        timestamp_field="t",
        window_seconds=60,
        allowed_lateness_seconds=120,
        operations={
            "rows": "count:v",
            "total": "sum:v",
            "first": "first:v",
            "last": "last:v",
        },
    )
    if v2:
        opts["group_key_format"] = "structured_v2"
    return {
        "pipeline": {
            "name": "wa-witness",
            "on_error": "abort",
            "source": {
                "type": "local",
                "path": str(folder / "in"),
                "file_pattern": "events.json",
            },
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "sinks": [
                {
                    "type": "local",
                    "path": str(folder / "out"),
                    "filename_template": "{run_id}_{part}.json",
                }
            ],
            "transforms": [opts],
        }
    }


def tick(d, stage):
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.persistence.db import TramDB
    from tram.pipeline.executor import PipelineExecutor
    from tram.pipeline.loader import load_pipeline
    from tram.pipeline.state_store import DbTransformStateStore

    cfg, raw = load_pipeline(d / "pipe.yaml")
    db = TramDB(url=f"sqlite:///{d / 'state.db'}")
    result = PipelineExecutor(state_store=DbTransformStateStore(db)).batch_run(
        cfg,
        run_id=f"stage{stage}",
        config_sha256=sha(raw.encode()),
        flush=stage in (3, 4),
    )
    return dict(
        pid=os.getpid(),
        stage=stage,
        status=result.status.value,
        records_in=result.records_in,
        records_out=result.records_out,
        error=result.error,
    )


def calendar(v2):
    from tram.transforms.window_aggregate import WindowAggregateTransform as W

    picked = []
    for day, advance, start, end, hours in (
        (
            "2026-03-08T10:00:00Z",
            "2026-03-09T04:00:01Z",
            "2026-03-08T00:00:00-05:00",
            "2026-03-09T00:00:00-04:00",
            23,
        ),
        (
            "2026-11-01T10:00:00Z",
            "2026-11-02T05:00:01Z",
            "2026-11-01T00:00:00-04:00",
            "2026-11-02T00:00:00-05:00",
            25,
        ),
    ):
        opts = dict(
            window_seconds=86400,
            allowed_lateness_seconds=0,
            align_timezone="America/New_York",
            group_by=["key"],
            operations={"sum": "sum:v"},
        )
        if v2:
            opts["group_key_format"] = "structured_v2"
        a = W(opts)
        need(
            not a.apply([{"timestamp": day, "v": 7}, {"timestamp": day, "key": None, "v": 5}]),
            "unexpected early emission",
        )
        b = W(opts)
        b.set_state(json.loads(json.dumps(a.get_state(), allow_nan=False)))
        out = b.apply([{"timestamp": advance, "key": "clock", "v": 1}])
        need(len(out) == 1, "missing and null must share this group")
        x = out[0]
        need(
            (
                x["key"],
                x["sample_count"],
                x["sum"],
                x["window_start"],
                x["window_end"],
                x["window_complete"],
            )
            == (None, 2, 12, start, end, True),
            "calendar group mismatch",
        )
        need(
            (datetime.fromisoformat(end).timestamp() - datetime.fromisoformat(start).timestamp())
            == 3600 * hours,
            "DST duration",
        )
        picked.append(x)
    return picked


def bench(mode, seed):
    """Time transform lifecycle only; validate logical work outside timing."""
    from tram.transforms.window_aggregate import WindowAggregateTransform as W

    rows = [
        {
            "a": f"device{i % 100:03d}",
            "b": f"port{i % 13:02d}",
            "t": T + (i % 55),
            "v": i % 17,
        }
        for i in range(10000)
    ]
    random.Random(seed).shuffle(rows)
    expected = defaultdict(list)
    for r in rows:
        expected[r["a"], r["b"]].append(r["v"])
    fixture = sha(canonical(rows))
    opts = dict(
        group_by=["a", "b"],
        operations={"total": "sum:v", "n": "count:v"},
        timestamp_field="t",
        window_seconds=60,
        allowed_lateness_seconds=120,
    )
    if mode == "v2":
        opts["group_key_format"] = "structured_v2"

    def now():
        return time.perf_counter_ns(), time.process_time_ns()

    x = W(opts)
    a = now()
    early = x.apply(rows)
    b = now()
    blob = json.dumps(
        x.get_state(), ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).encode()
    c = now()
    y = W(opts)
    y.set_state(json.loads(blob))
    d = now()
    out = y.apply([{"a": "advance", "b": "x", "t": T + 300, "v": 1}])
    e = now()
    need(not early and len(out) == len(expected) == 1300, "group/row loss")
    need(
        [(r["a"], r["b"]) for r in out] == sorted(expected),
        "wrong or duplicate typed consumer order",
    )
    for r in out:
        vals = expected[r["a"], r["b"]]
        need(
            type(r["n"]) is int
            and type(r["total"]) is float
            and type(r["sample_count"]) is int
            and r["window_complete"] is True
            and (r["n"], r["sample_count"], r["total"]) == (len(vals), len(vals), sum(vals))
            and r["window_start"] == "2025-01-01T00:00:00Z"
            and r["window_end"] == "2025-01-01T00:01:00Z",
            "typed consumer mismatch",
        )

    def delta(start, stop):
        return {"wall_ns": stop[0] - start[0], "cpu_ns": stop[1] - start[1]}

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    mem = {
        k.rstrip(":"): int(rest.split()[0])
        for line in Path("/proc/self/smaps_rollup").read_text().splitlines()
        if len(pair := line.split(":", 1)) == 2
        for k, rest in [pair]
        if k in ("Rss", "Pss")
    }
    need(rss > 0 and set(mem) == {"Pss", "Rss"}, "Linux own-process memory unavailable")
    return dict(
        seed=seed,
        mode=mode,
        rows=len(rows),
        groups=len(out),
        fixture_sha256=fixture,
        ordered_output_sha256=sha(canonical(out)),
        state_sha256=sha(blob),
        state_bytes=len(blob),
        process_peak_rss_kib=rss,
        end_rss_kib=mem["Rss"],
        end_pss_kib=mem["Pss"],
        timing=dict(
            apply=delta(a, b),
            serialize=delta(b, c),
            hydrate=delta(c, d),
            watermark=delta(d, e),
            whole=delta(a, e),
        ),
    )


def main():
    import tram

    source = Path(sys.argv[1]).resolve()
    need(
        Path(tram.__file__).resolve() == source / "tram/__init__.py",
        "probe imported different source",
    )
    action, *args = sys.argv[2:]
    if action == "tick":
        result = tick(Path(args[0]), int(args[1]))
    elif action == "cli":
        from tram.cli.main import app

        sys.argv = ["tram", *args]
        app()
        return
    elif action == "bench":
        result = bench(args[0], int(args[1]))
    elif action == "calendar":
        result = calendar(args[0] == "v2")
    else:
        raise ValueError(action)
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
