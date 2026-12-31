"""Ordered target registration kernel and real staged local-file controls."""

from __future__ import annotations

import hashlib
import json
import random
import sys
import time
from pathlib import Path

CASES = [
    {
        "id": "p09",
        "profiles": ["registration", "ordinary", "many-parts"],
        "expected_baseline_failure": False,
    }
]


def digest(values):
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


class _RecordBackend:
    """Publish after kernel timing, recording exact first-seen final order."""

    def __init__(self):
        self.renamed = []

    def exists(self, handle, path):
        return True

    def fsync(self, handle, path):
        pass

    def replace(self, handle, temp, final):
        self.renamed.append((temp, final))

    def fsync_dir(self, handle, path):
        pass


def registration(seed, workdir):
    from tram.connectors.file_sink_common import PublicationManifest, StagedFileTarget
    from tram.connectors.local.sink import LocalSink

    sink = LocalSink({"path": str(workdir)})
    writer = sink._writer
    key = ("sample", "sample", "unit")
    n = 4000
    targets = [StagedFileTarget((), f"temp/{i}", f"final/{i}") for i in range(n)]
    repeats = random.Random(seed).choices(targets, k=n // 10)
    attempts = targets + repeats
    started = time.perf_counter()
    for target in attempts:
        writer._add_staged_target(key, target)
    elapsed = time.perf_counter() - started

    # Container/index only; exclude precreated target objects and their path
    # strings. Report rather than concealing the increased live memory.
    state = writer._manifests[key]
    if isinstance(state, PublicationManifest):
        retained = sys.getsizeof(state.targets)
    elif isinstance(state, dict):
        retained = sys.getsizeof(state) + sum(sys.getsizeof(k) for k in state)
    else:
        raise TypeError("unknown target storage; update memory measurement")
    backend = _RecordBackend()
    writer.publish_source(key, backend=backend, handle=None)
    expected = [(t.temp_path, t.final_path) for t in targets]
    obs = {
        "publication_sha256": digest(backend.renamed),
        "published": len(backend.renamed),
        "pending_after": writer.has_staged_targets(key),
    }
    ok = backend.renamed == expected and not obs["pending_after"]
    return (
        elapsed,
        ok,
        obs,
        {"registration_attempts": len(attempts), "index_container_bytes": retained},
    )


def staged_local(n, seed, workdir):
    from tram.connectors.local.sink import LocalSink

    out = workdir / "out"
    sink = LocalSink(
        {
            "path": str(out),
            "max_records": 1,
            "filename_template": "event_{part}.ndjson",
        }
    )
    rows = [f'{{"seed":{seed},"row":{i}}}'.encode() for i in range(n)]
    meta = {
        "run_id": "trial",
        "source_path": "trial-input",
        "source_filename": "trial-input",
        "serializer_type": "ndjson",
        "output_record_count": 1,
        "enable_safe_finalize": True,
    }
    published = []
    replace = sink._backend.replace

    def record_replace(handle, src, dst):
        replace(handle, src, dst)
        published.append(Path(dst).name)

    sink._backend.replace = record_replace
    started = time.perf_counter()
    try:
        for row in rows:
            sink.write(row, meta)
        receipt = sink.commit()
    finally:
        sink.close()
    elapsed = time.perf_counter() - started
    names = [f"event_{i:05}.ndjson" for i in range(1, n + 1)]
    actual = [(p.name, p.read_bytes().hex()) for p in sorted(out.iterdir())]
    expected = [(name, (row + b"\n").hex()) for name, row in zip(names, rows, strict=True)]
    obs = {
        "publication_order_sha256": digest(published),
        "output_sha256": digest(actual),
        "files": len(actual),
        "receipt": [receipt.sink_key, receipt.tier.value, receipt.confirmed, receipt.notes],
    }
    ok = (
        actual == expected
        and published == names
        and obs["receipt"] == ["local", "fsynced_local", True, ""]
    )
    return elapsed, ok, obs, {}


def run(case_id, profile, seed, workdir):
    if case_id != "p09" or profile not in CASES[0]["profiles"]:
        raise ValueError("unknown P09 workload")
    if profile == "registration":
        elapsed, ok, obs, metrics = registration(seed, workdir)
    else:
        elapsed, ok, obs, metrics = staged_local(4 if profile == "ordinary" else 256, seed, workdir)
    return {
        "elapsed_seconds": elapsed,
        "oracle_ok": ok,
        "observables": obs,
        "metrics": metrics,
        "failure_witness": None if ok else {"consumer_mismatch": obs},
    }
