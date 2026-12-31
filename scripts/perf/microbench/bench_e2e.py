"""End-to-end 50k-record pipeline benchmark for version-over-version tracking.

Runs the canonical TRAM E2E templates (``fsweep_json``, ``t1_project_filter``,
``t3_deduplicate``, ``t5_chain``, ``t4_counter_delta_window``,
``s2_local_local_csv``) in-process via ``PipelineExecutor().batch_run()`` on a
deterministic seeded CDR corpus (default 50,000 records, 1 warmup + median of 3
timed reps).

Outputs:
    scripts/perf/microbench/results/e2e_50k.json
    (and optionally --out-dir <path>/e2e_50k.json for versioned snapshots)
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import platform
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(HERE.parent / "candidate"))

import corpus  # noqa: E402
from case_bootstrap import canonical, check_output  # noqa: E402

import tram.connectors  # noqa: E402,F401
import tram.serializers  # noqa: E402,F401
import tram.transforms  # noqa: E402,F401
from tram.models.pipeline import PipelineConfig  # noqa: E402
from tram.pipeline.executor import PipelineExecutor  # noqa: E402

RESULTS_DIR = HERE / "results"


def _build_pipelines(n: int, seed: int) -> list[dict]:
    """Return canonical E2E pipeline definitions matching the v1.8.3/v1.9.0 A/B suite."""
    flat_records = corpus.make_records(n, seed=seed)
    dedup_records = corpus.make_dedup(n, seed=seed)
    counter_records = corpus.make_counter(n, seed=seed)

    json_payload = json.dumps(flat_records, separators=(",", ":")).encode("utf-8")
    dedup_payload = json.dumps(dedup_records, separators=(",", ":")).encode("utf-8")
    counter_payload = json.dumps(counter_records, separators=(",", ":")).encode("utf-8")

    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=list(flat_records[0].keys()))
    writer.writeheader()
    writer.writerows(flat_records)
    csv_payload = csv_buf.getvalue().encode("utf-8")

    return [
        {
            "name": "fsweep_json",
            "payload": json_payload,
            "filename": "input.json",
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [],
        },
        {
            "name": "t1_project_filter",
            "payload": json_payload,
            "filename": "input.json",
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [
                {"type": "filter", "condition": "duration_s > 720"},
                {
                    "type": "project",
                    "fields": {
                        "id": "record_id",
                        "msisdn": "msisdn",
                        "event": "event_type",
                        "charge": "charge_amount",
                        "cell": "cell_id",
                        "rat": "rat",
                    },
                },
            ],
        },
        {
            "name": "t3_deduplicate",
            "payload": dedup_payload,
            "filename": "input.json",
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [
                {"type": "deduplicate", "fields": ["record_id"], "keep": "first"},
            ],
        },
        {
            "name": "t5_chain",
            "payload": json_payload,
            "filename": "input.json",
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [
                {
                    "type": "rename",
                    "fields": {"msisdn": "subscriber_id", "charge_amount": "amount"},
                },
                {"type": "cast", "fields": {"amount": "float", "cell_id": "int"}},
                {
                    "type": "add_field",
                    "fields": {"total_bytes": "bytes_up + bytes_down", "tag": "'perf-t5'"},
                },
                {"type": "filter", "condition": "duration_s >= 0"},
                {
                    "type": "project",
                    "fields": {
                        "id": "record_id",
                        "subscriber_id": "subscriber_id",
                        "total_bytes": "total_bytes",
                        "amount": "amount",
                        "tag": "tag",
                    },
                },
            ],
        },
        {
            "name": "t4_counter_delta_window",
            "payload": counter_payload,
            "filename": "input.json",
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [
                {
                    "type": "counter_delta",
                    "fields": ["if_in_octets", "if_out_octets"],
                    "key_fields": ["cell_id"],
                    "timestamp_field": "_polled_at",
                },
                {
                    "type": "window_aggregate",
                    "timestamp_field": "_polled_at",
                    "group_by": [],
                    "window_seconds": 3600,
                    "operations": {
                        "in_sum": "sum:if_in_octets_delta",
                        "out_sum": "sum:if_out_octets_delta",
                        "samples": "count:cell_id",
                    },
                },
            ],
        },
        {
            "name": "s2_local_local_csv",
            "payload": csv_payload,
            "filename": "input.csv",
            "serializer_in": {"type": "csv"},
            "serializer_out": {"type": "csv"},
            "transforms": [],
        },
    ]


def _counter_reference(rows: list[dict]) -> list[dict]:
    """Independent fixed-fixture reference: monotone counters, UTC, 60s lateness."""
    prev = {}
    windows = {}
    latest = 0
    for row in rows:
        epoch = int(datetime.fromisoformat(row["_polled_at"]).timestamp())
        latest = max(latest, epoch)
        start = epoch // 3600 * 3600
        sums = windows.setdefault(start, [None, None, 0])
        now = (row["if_in_octets"], row["if_out_octets"])
        old = prev.get(row["cell_id"])
        if old is not None:
            for i in range(2):
                sums[i] = (sums[i] or 0.0) + (now[i] - old[i])
        prev[row["cell_id"]] = now
        sums[2] += 1

    def stamp(epoch: int) -> str:
        return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    return [
        {
            "window_start": stamp(k),
            "window_end": stamp(k + 3600),
            "in_sum": v[0],
            "out_sum": v[1],
            "samples": v[2],
            "sample_count": v[2],
            "window_complete": True,
        }
        for k, v in sorted(windows.items())
        if k + 3600 <= latest - 60
    ]


def _reference(case: dict) -> tuple[bytes, int, int, bool]:
    """Build expected data from the fixture inputs, without invoking TRAM transforms."""
    name = case["name"]
    if name == "s2_local_local_csv":
        rows = list(csv.reader(io.StringIO(case["payload"].decode(), newline="")))
        return case["payload"], len(rows) - 1, len(rows) - 1, True
    rows = json.loads(case["payload"])
    if name == "fsweep_json":
        expected = rows
    elif name == "t1_project_filter":
        expected = [
            {
                "id": r["record_id"],
                "msisdn": r["msisdn"],
                "event": r["event_type"],
                "charge": r["charge_amount"],
                "cell": r["cell_id"],
                "rat": r["rat"],
            }
            for r in rows
            if r["duration_s"] > 720
        ]
    elif name == "t3_deduplicate":
        unique = {}
        for r in rows:
            unique.setdefault(r["record_id"], r)
        expected = list(unique.values())
    elif name == "t5_chain":
        expected = [
            {
                "id": r["record_id"],
                "subscriber_id": r["msisdn"],
                "total_bytes": r["bytes_up"] + r["bytes_down"],
                "amount": float(r["charge_amount"]),
                "tag": "perf-t5",
            }
            for r in rows
            if r["duration_s"] >= 0
        ]
    elif name == "t4_counter_delta_window":
        expected = _counter_reference(rows)
    else:
        raise ValueError(f"No independent consumer oracle for {name}")
    return canonical(expected), len(rows), len(expected), False


def _run_one(case: dict, n: int, reps: int) -> dict:
    if n < 1 or reps < 1:
        raise ValueError("records and timed repetitions must be positive")
    expected, n_in, n_out, raw = _reference(case)
    rep_seconds = []
    with tempfile.TemporaryDirectory(prefix=f"tram_e2e_{case['name']}_") as tmpdir:
        in_dir = Path(tmpdir) / "in"
        in_dir.mkdir()
        filename = f"out_{case['filename']}"
        (in_dir / case["filename"]).write_bytes(case["payload"])
        for attempt in range(reps + 1):
            # Fresh local sink prevents a no-op/failed repetition inheriting old success.
            out_dir = Path(tmpdir) / f"out-{attempt}"
            out_dir.mkdir()
            cfg = PipelineConfig(
                name=f"bench-{case['name']}",
                source={
                    "type": "local",
                    "path": str(in_dir),
                    "file_pattern": case["filename"],
                    "skip_processed": False,
                },
                serializer_in=case["serializer_in"],
                transforms=case["transforms"],
                serializer_out=case["serializer_out"],
                sinks=[
                    {
                        "type": "local",
                        "path": str(out_dir),
                        "filename_template": filename,
                        "overwrite": True,
                    }
                ],
            )
            t0 = time.perf_counter()
            result = PipelineExecutor().batch_run(cfg)
            elapsed = time.perf_counter() - t0
            obs, witness = check_output(
                out_dir,
                filename,
                expected,
                raw=raw,
                inputs=n_in,
                outputs=n_out,
                result=result.to_dict(),
            )
            if witness is not None:
                raise ValueError(
                    f"{case['name']} trial {attempt} oracle rejected: {witness}: {obs}"
                )
            if attempt:
                rep_seconds.append(elapsed)
            # Validation and removing this trial's only known output are not timed.
            (out_dir / filename).unlink(missing_ok=True)
        median_s = sorted(rep_seconds)[len(rep_seconds) // 2]
        return {
            "name": case["name"],
            "records_in": n_in,
            "records_out": n_out,
            "median_s": round(median_s, 4),
            "records_s": round(n_in / median_s),
            "reps_s": [round(x, 4) for x in rep_seconds],
            "verified_trials": reps + 1,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run canonical TRAM E2E pipeline benchmarks.")
    parser.add_argument(
        "--n", type=int, default=50_000, help="Records per pipeline (default: 50000)"
    )
    parser.add_argument("--reps", type=int, default=3, help="Timed repetitions (default: 3)")
    parser.add_argument(
        "--seed", type=int, default=42, help="Deterministic corpus seed (default: 42)"
    )
    parser.add_argument(
        "--out-dir", type=Path, default=RESULTS_DIR, help="Directory to write e2e_50k.json"
    )
    args = parser.parse_args()

    cases = _build_pipelines(args.n, args.seed)
    results = [_run_one(case, args.n, args.reps) for case in cases]

    output = {
        "meta": {
            "phase": "e2e-pipelines",
            "repo_version": corpus.repo_version(),
            "records": args.n,
            "warmup_reps": 1,
            "reps": args.reps,
            "statistic": "median",
            "cpu": corpus.cpu_model(),
            "python": platform.python_version(),
            "generated": datetime.now(tz=UTC).isoformat(),
        },
        "results": results,
    }

    args.out_dir.mkdir(parents=True, exist_ok=True)
    out_path = args.out_dir / "e2e_50k.json"
    out_path.write_text(json.dumps(output, indent=2))

    print(
        f"=== E2E PIPELINES ({output['meta']['repo_version']}, {args.n:,} records, 1 warmup + {args.reps} reps) ==="
    )
    print(f"{'pipeline':<28} {'in':>7} {'out':>7} {'median_s':>9} {'rec/s':>10}  reps_s")
    print("-" * 82)
    for r in results:
        print(
            f"{r['name']:<28} {r['records_in']:>7} {r['records_out']:>7} "
            f"{r['median_s']:>9.4f} {r['records_s']:>10,}  {r['reps_s']}"
        )
    print(f"\nresults -> {out_path}")


if __name__ == "__main__":
    main()
