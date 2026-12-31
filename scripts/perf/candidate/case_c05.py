"""Multi-file process-pool reference retention (not bounded source admission)."""

import hashlib
import json
import multiprocessing
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

CASES = [{"id": "c05", "profiles": ["ordinary", "retained"], "expected_baseline_failure": False}]


class _ParentMemoryUnavailable(RuntimeError):
    pass


def _family_memory(pool_instances):
    parent = os.getpid()
    visited = set()
    pending = [parent]
    # Explicitly include worker PIDs, since some sandboxed Linux runners
    # expose PSS but suppress /proc task's children lists.
    worker_pids = set()
    for pool in pool_instances:
        procs = getattr(pool, "_processes", None)
        if procs:
            worker_pids.update(p.pid for p in procs.copy().values() if p.pid is not None)
    pending.extend(worker_pids)
    measured_workers = 0
    family_pss = family_rss = parent_pss = parent_rss = 0
    measured = 0
    while pending:
        pid = pending.pop()
        if pid in visited:
            continue
        visited.add(pid)
        root = Path("/proc") / str(pid)
        try:
            for tid in (root / "task").iterdir():
                try:
                    pending.extend(map(int, (tid / "children").read_text().split()))
                except (OSError, ValueError):
                    pass
            fields = {}
            for line in (root / "smaps_rollup").read_text().splitlines():
                if line.startswith(("Rss:", "Pss:")):
                    k, v, _ = line.split()
                    fields[k] = int(v)
            rss, pss = fields["Rss:"], fields["Pss:"]
        except (OSError, ValueError, KeyError):
            continue
        measured += 1
        measured_workers += int(pid in worker_pids and rss > 0 and pss > 0)
        family_pss += pss
        family_rss += rss
        if pid == parent:
            parent_pss, parent_rss = pss, rss
    if not parent_pss:
        raise _ParentMemoryUnavailable("Linux parent PSS unavailable")
    return {
        "parent_pss_kib": parent_pss,
        "parent_rss_kib": parent_rss,
        "family_pss_kib": family_pss,
        "family_rss_kib": family_rss,
        "measured_processes": measured,
        "measured_workers": measured_workers,
    }


def _periodic_samples(stopped, take_sample):
    while not stopped.is_set():
        take_sample()
        stopped.wait(0.04)


def run(case, profile, seed, workdir):
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.connectors.local.sink import LocalSink
    from tram.connectors.local.source import LocalSource
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline import process_sharding as ps
    from tram.pipeline.executor import PipelineExecutor

    if case != "c05" or profile not in CASES[0]["profiles"]:
        raise ValueError("unknown C05 profile")
    count, size, delay = (4, 4096, 0) if profile == "ordinary" else (64, 1024 * 1024, 0.008)
    src, dst, moved = (workdir / name for name in ("in", "out", "moved"))
    src.mkdir()
    names, digests = [], []
    for i in range(count):
        name = f"{i:03d}.jsonl"
        data = json.dumps(
            {"id": i, "payload": (str(seed) + "r" * size)[:size]}, separators=(",", ":")
        ).encode() + b"\n"
        (src / name).write_bytes(data)
        digests.append(hashlib.sha256(data).hexdigest())
        names.append(name)
    del data

    config = PipelineConfig(
        name="c05-reference-retention",
        process_workers=2,
        on_error="abort",
        source={
            "type": "local", "path": str(src), "file_pattern": "*.jsonl",
            "move_after_read": str(moved), "skip_processed": False,
        },
        serializer_in={"type": "ndjson"}, serializer_out={"type": "ndjson"},
        transforms=[{"type": "filter", "condition": "id >= 0"}],
        sinks=[{"type": "local", "path": str(dst), "filename_template": "{source_filename}.out"}],
    )
    real_pool, real_read, real_write = ps.ProcessPoolExecutor, LocalSource.read, LocalSink.write
    real_commit, real_ack, real_finalize = LocalSink.commit, LocalSource.ack, LocalSource.finalize
    workers, reads, writes, commits, acks, finalized = [], [], [], [], [], []
    timings, samples, pool_instances = {}, [], []
    stopped = threading.Event()
    sample_errors = set()
    first_write_sample = None
    periodic_samples = 0

    def take_sample():
        try:
            observed = _family_memory(pool_instances)
        except _ParentMemoryUnavailable:
            sample_errors.add("parent-pss-unavailable")
            return None
        except Exception:
            # Only stable, allowlisted codes enter a failed receipt. Do not
            # archive raw exceptions, filesystem paths or process details.
            sample_errors.add("sampler-error")
            return None
        samples.append(observed)
        return observed

    def periodic_sample():
        nonlocal periodic_samples
        if take_sample() is not None:
            periodic_samples += 1

    def tracked_pool(*args, **kwargs):
        workers.append((kwargs["max_workers"], kwargs["mp_context"].get_start_method()))
        pool = real_pool(*args, **kwargs)
        pool_instances.append(pool)
        return pool

    def tracked_read(self):
        for raw, meta in real_read(self):
            reads.append(meta["source_filename"])
            yield raw, meta
        timings["source_scan_seconds"] = time.perf_counter() - start

    def tracked_write(self, data, meta):
        nonlocal first_write_sample
        if not writes:
            # A small workload can finish every write and close its pool in
            # less than the periodic interval. All real tasks have already
            # been submitted here; sample synchronously while both pool
            # workers still belong to this active pool on both sides.
            first_write_sample = take_sample()
        writes.append((meta["source_filename"], len(reads)))
        value = real_write(self, data, meta)
        timings.setdefault("first_staged_write_seconds", time.perf_counter() - start)
        if delay:
            time.sleep(delay)
        return value

    def tracked_commit(self, **kwargs):
        receipt = real_commit(self, **kwargs)
        commits.append(receipt.confirmed)
        if receipt.confirmed and dst.is_dir() and any(dst.glob("*.out")):
            timings.setdefault("first_confirmed_visible_seconds", time.perf_counter() - start)
        return receipt

    def tracked_ack(self, meta, disposition):
        acks.append((meta["source_filename"], str(disposition)))
        return real_ack(self, meta, disposition)

    def tracked_finalize(self, meta, *, success):
        finalized.append((meta["source_filename"], success))
        return real_finalize(self, meta, success=success)

    # Local sandbox may reject the AF_UNIX forkserver listener. This optional
    # *fixture-only* override is used only for isolated local comparisons.
    # Hosted automation leaves it unset and exercises the normal Linux mode.
    get_context = (
        lambda: multiprocessing.get_context("spawn")
    ) if os.environ.get("C05_FIXTURE_LOCAL_SPAWN") == "1" else ps._get_mp_context
    start = time.perf_counter()
    thread = threading.Thread(target=_periodic_samples, args=(stopped, periodic_sample), daemon=True)
    thread.start()
    try:
        with (
            patch.dict(os.environ, {"PYTHONPATH": str(Path(ps.__file__).resolve().parents[2])}),
            patch.object(ps, "_get_mp_context", get_context),
            patch.object(ps, "ProcessPoolExecutor", tracked_pool),
            patch.object(LocalSource, "read", tracked_read),
            patch.object(LocalSink, "write", tracked_write),
            patch.object(LocalSink, "commit", tracked_commit),
            patch.object(LocalSource, "ack", tracked_ack),
            patch.object(LocalSource, "finalize", tracked_finalize),
        ):
            result = PipelineExecutor().batch_run(config)
        elapsed = time.perf_counter() - start
    finally:
        stopped.set()
        thread.join()
    if not samples:
        sample_errors.add("no-memory-samples")
    observed_workers = max((s["measured_workers"] for s in samples), default=0)
    if observed_workers < 2:
        sample_errors.add("both-workers-not-observed")
    memory_ok = not sample_errors
    outputs = sorted(dst.glob("*.out"))
    actual = [hashlib.sha256(p.read_bytes()).hexdigest() for p in outputs]
    moved_names = sorted(p.name for p in moved.iterdir())
    semantic_ok = (
        result.status.value == "success" and not result.errors
        and result.records_in == result.records_out == count
        and result.records_skipped == result.records_failed == result.dlq_count == 0
        and len(workers) == 1 and workers[0][0] == 2
        and reads == names and writes == [(name, count) for name in names]
        and commits == [True] * (count + 1)
        and acks == [(name, "delivered") for name in names]
        and finalized == [(name, True) for name in names]
        and [p.name for p in outputs] == [name + ".out" for name in names]
        and actual == digests and moved_names == names and not list(src.iterdir())
        and all(p.is_file() and not p.is_symlink() and p.name.endswith(".out") for p in dst.iterdir())
    )
    metrics = {
        **timings,
        **({f"sampled_peak_{k}": max(s[k] for s in samples) for k in samples[0]} if samples else {}),
        "memory_samples": len(samples),
        "periodic_samples": periodic_samples,
        "first_write_sampled_workers": (
            first_write_sample["measured_workers"] if first_write_sample else 0
        ),
        "memory_failure_reasons": sorted(sample_errors),
        "process_start_method": workers[0][1] if workers else "not-started",
        "memory_scope": "sampled concurrent runner + observed worker/descendant RSS/PSS; helpers only if visible",
    }
    observed = {
        "status": result.status.value, "error": result.error, "errors": result.errors,
        "counts": [result.records_in, result.records_out, result.records_skipped],
        "worker_count": workers[0][0] if workers else 0,
        "reads": reads, "writes": writes, "commits": commits, "acks": acks, "finalized": finalized,
        "output_names": [p.name for p in outputs], "output_sha256": actual,
        "moved": moved_names, "remaining": sorted(p.name for p in src.iterdir()),
    }
    ok = semantic_ok and memory_ok
    if not memory_ok:
        witness = {
            "kind": "c05-memory-coverage",
            "reasons": sorted(sample_errors),
            "observed_workers": observed_workers,
            "semantic_ok": semantic_ok,
        }
    else:
        witness = None if semantic_ok else {"kind": "unexpected-order-or-receipt"}
    return {"elapsed_seconds": elapsed, "oracle_ok": ok, "observables": observed,
            "failure_witness": witness, "metrics": metrics}
