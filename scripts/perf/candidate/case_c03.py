"""Exercise a writer failure while the coordinator and cooperative reader are idle.

The source's timed escape exists only to bound a broken baseline run. Its expiry
is an oracle failure, not a measured claim about production timeout/throughput.
The sink is the ordinary local sink, fault-injected on the second logical file.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

WITNESS = {
    "cause": "missing cooperative stop after writer failure",
    "watchdog": True,
    "stop_calls": 0,
}
CASES = [
    {
        "id": "c03-writer-abort",
        "profiles": ["blocked", "ordinary", "large"],
        "expected_baseline_failure": {
            "blocked": {
                "source_shas": [
                    "d245811f754d62e2b69b4bd6698c09e2c7ebe1ce",
                    "e00f7dc27a931f4d1e9394be6dac98b74677378c",
                ],
                "failure_witness": WITNESS,
            }
        },
    }
]


def _config(workdir, name):
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.models.pipeline import PipelineConfig

    return PipelineConfig(
        name=name,
        pipelined_io=True,
        on_error="abort",
        source={"type": "local", "path": str(workdir / "in"), "skip_processed": False},
        serializer_in={"type": "ndjson"},
        serializer_out={"type": "ndjson"},
        transforms=[{"type": "rename", "fields": {"seq": "id"}}],
        sinks=[
            {
                "type": "local",
                "path": str(workdir / "out"),
                "filename_template": "{source_stem}.ndjson",
            }
        ],
    )


def _read_output(workdir):
    return {p.name: p.read_bytes() for p in sorted((workdir / "out").glob("*.ndjson"))}


def _blocked_writer(workdir, *, stop_raises=False):
    from tram.interfaces.base_source import BaseSource
    from tram.pipeline import pipelined_io
    from tram.pipeline.executor import PipelineExecutor

    source_waiting = threading.Event()
    coordinator_waiting = threading.Event()
    failure_ready = threading.Event()
    release = threading.Event()
    watchdog = threading.Event()
    finalized, acked, stops = [], [], []
    name = "c03-cooperative"
    cfg = _config(workdir, name)

    class Source(BaseSource):
        def read(self):
            for seq in (0, 1):
                filename = f"part{seq}.ndjson"
                yield (
                    json.dumps({"seq": seq}).encode(),
                    {
                        "source_filename": filename,
                        "source_path": str(workdir / "in" / filename),
                    },
                )
            source_waiting.set()
            if not failure_ready.wait(10):
                raise RuntimeError("test did not reach sink failure boundary")
            if not release.wait(1.0):
                watchdog.set()

        def stop(self):
            stops.append(True)
            release.set()
            if stop_raises:
                raise RuntimeError("secondary stop error")

        def finalize(self, meta, *, success):
            finalized.append([meta["source_filename"], success])

        def ack(self, meta, disposition):
            acked.append([meta["source_filename"], str(disposition)])

    class ObservedQueue(queue.Queue):
        def get(self, block=True, timeout=None):
            # Real FIFO/locking semantics. Once two items have been consumed,
            # no third item can arrive until the source is stopped or times out.
            if block and getattr(self, "reads", 0) == 2:
                coordinator_waiting.set()
            result = super().get(block, timeout)
            self.reads = getattr(self, "reads", 0) + 1
            return result

    queues = iter((ObservedQueue, queue.Queue))
    queue_module = SimpleNamespace(
        Queue=lambda **kw: next(queues)(**kw),
        Full=queue.Full,
        Empty=queue.Empty,
    )
    executor = PipelineExecutor()
    sinks = executor._build_sinks(cfg)
    sink = sinks[0][0]
    real_write = sink.write

    def write(data, meta):
        if meta["source_filename"] == "part1.ndjson":
            if not source_waiting.wait(10) or not coordinator_waiting.wait(10):
                failure_ready.set()
                raise RuntimeError("test did not reach both idle boundaries")
            failure_ready.set()
            raise RuntimeError("c03 planned writer failure")
        return real_write(data, meta)

    with (
        patch.object(pipelined_io, "_queue", queue_module),
        patch.object(executor, "_build_source", return_value=Source({})),
        patch.object(executor, "_build_sinks", return_value=sinks),
        patch.object(sink, "write", side_effect=write),
    ):
        start = time.perf_counter()
        result = executor.batch_run(cfg)
        elapsed = time.perf_counter() - start

    output = _read_output(workdir)
    obs = {
        "status": result.status.value,
        "original_sink_error": "c03 planned writer failure" in str(result.error),
        "in": result.records_in,
        "out": result.records_out,
        "skipped": result.records_skipped,
        "watchdog": watchdog.is_set(),
        "stop_calls": len(stops),
        "finalized": finalized,
        "acked": acked,
        "helpers_alive": [t.name for t in threading.enumerate() if t.name.endswith("-" + name)],
        "output": {k: v.decode() for k, v in output.items()},
    }
    expected = {
        "status": "failed",
        "original_sink_error": True,
        "in": 2,
        "out": 1,
        "skipped": 0,
        "watchdog": False,
        "stop_calls": 1,
        "helpers_alive": [],
        "finalized": [["part0.ndjson", True]],
        "acked": [["part0.ndjson", "delivered"]],
        "output": {"part0.ndjson": '{"id":0}\n'},
    }
    mismatches = sorted(k for k in expected if expected[k] != obs[k])
    witness = None
    if mismatches:
        if mismatches == ["stop_calls", "watchdog"] and obs["watchdog"] and not stops:
            witness = WITNESS
        else:
            witness = {"mismatched_fields": mismatches}
    return dict(
        elapsed_seconds=elapsed, oracle_ok=not mismatches, observables=obs, failure_witness=witness
    )


def run(case, profile, seed, workdir):
    from tram.pipeline.executor import PipelineExecutor

    (workdir / "in").mkdir()
    if profile == "blocked":
        return _blocked_writer(workdir)

    n = 3 if profile == "ordinary" else 48
    rows = 8 if profile == "ordinary" else 128
    expected = {}
    for seq in range(n):
        name = f"chunk-{seq:04d}.ndjson"
        ids = range(seed + seq * rows, seed + (seq + 1) * rows)
        (workdir / "in" / name).write_bytes(b"".join(b'{"seq":%d}\n' % i for i in ids))
        expected[name] = b"".join(b'{"id":%d}\n' % i for i in ids)
    cfg = _config(workdir, "c03-control")
    started = time.perf_counter()
    result = PipelineExecutor().batch_run(cfg)
    elapsed = time.perf_counter() - started
    outputs = _read_output(workdir)
    obs = dict(
        status=result.status.value,
        records_in=result.records_in,
        records_out=result.records_out,
        skipped=result.records_skipped,
        errors=result.errors,
        error=result.error,
        disposition=result.disposition,
        output_hashes={k: hashlib.sha256(v).hexdigest() for k, v in outputs.items()},
        helpers_alive=[t.name for t in threading.enumerate() if t.name.endswith("-c03-control")],
    )
    ok = (
        outputs == expected
        and result.status.value == "success"
        and result.records_in == result.records_out == n * rows
        and result.records_skipped == 0
        and not result.errors
        and not result.error
        and not obs["helpers_alive"]
        and result.disposition == {"local": {"delivered": n * rows}}
    )
    return dict(
        elapsed_seconds=elapsed,
        oracle_ok=ok,
        observables=obs,
        failure_witness=None if ok else {"cause": "consumer/receipt mismatch"},
    )
