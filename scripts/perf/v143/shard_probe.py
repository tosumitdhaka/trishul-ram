"""Synthetic SHARD-ACK probe. No production fixtures or monkeypatch of mp context."""

import csv
import hashlib
import io
import json
import multiprocessing
import os
import re
import resource
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch


def need(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def put(path, value):
    with path.open("x") as f:
        json.dump(value, f, indent=2, sort_keys=True)


def payload(i, seed=None):
    # Each seeded row has independent deterministic synthetic contents while
    # preserving the exact string length, schema and newline shard boundaries.
    return (
        "p" * 98
        if seed is None
        else hashlib.shake_256(f"v143-shard:{seed}:{i}".encode()).hexdigest(49)
    )


def rows(start=0, stop=120, seed=None):
    return b"".join(
        json.dumps({"id": i, "v": payload(i, seed)}, separators=(",", ":")).encode() + b"\n"
        for i in range(start, stop)
    )


def csv_bytes(ids, seed=None):
    f = io.StringIO(newline="")
    writer = csv.writer(f)
    writer.writerow(["id", "payload"])
    writer.writerows((i, payload(i, seed)) for i in ids)
    return f.getvalue().encode()


def source_ok(source):
    import tram
    from tram.pipeline import executor, process_sharding

    for mod in (tram, executor, process_sharding):
        need(
            Path(mod.__file__).resolve().is_relative_to(source / "tram"),
            f"wrong source: {mod.__file__}",
        )
    return {
        str(Path(m.__file__).resolve().relative_to(source)): sha(Path(m.__file__).read_bytes())
        for m in (tram, executor, process_sharding)
    }


def env(source, wd):
    return {
        "PYTHONPATH": str(source),
        "HOME": str(wd),
        "TMPDIR": "/tmp",
        "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "42",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "NO_PROXY": "*",
        "no_proxy": "*",
    }


def config(w, name, workers, minimum, tracker=False, sinks=1):
    src = dict(type="local", path=str(w / "in"), file_pattern="*.ndjson", skip_processed=tracker)
    if not tracker:
        src["move_after_read"] = str(w / "moved")
    c = {
        "name": name,
        "enabled": False,
        "schedule": {"type": "manual"},
        "on_error": "abort",
        "process_workers": workers,
        "source": src,
        "serializer_in": {"type": "ndjson"},
        "serializer_out": {"type": "csv"},
        "transforms": [
            {"type": "filter", "condition": f"id >= {minimum}"},
            {"type": "project", "fields": {"id": "id", "payload": "v"}},
        ],
        "sinks": [
            {
                "type": "local",
                "path": str(w / ("out" if i == 0 else f"out{i}")),
                "filename_template": "{source_filename}.csv",
                "retry_count": 0,
            }
            for i in range(sinks)
        ],
    }
    if tracker:
        c["delivery"] = {"contract": "strict"}
    return c


def memory_point(pid):
    snap = Path(f"/proc/{pid}/smaps_rollup").read_text()
    values = {}
    for unit in ("Rss", "Pss"):
        m = re.search(rf"^{unit}:\s+(\d+) kB", snap, re.M)
        need(m is not None, f"missing {unit} memory sample")
        values[unit.lower() + "_kib"] = int(m.group(1))
    return values


def process_task(fn, task, wd, source):
    """Runs *inside* the actual native executor worker; no fake worker futures."""
    receipt = fn(task)
    import tram.pipeline.process_sharding as ps

    need(
        Path(ps.__file__).resolve().is_relative_to(Path(source) / "tram"),
        "wrong child runtime source",
    )
    with (Path(wd) / f"tasks-{os.getpid()}.jsonl").open("a") as f:
        print(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "ppid": os.getppid(),
                    "method": multiprocessing.get_start_method(),
                    "source": str(ps.__file__),
                    "shard_index": task["meta"].get("shard_index"),
                    "raw_bytes_sha": sha(task["raw_bytes"]) if not task.get("file_path") else None,
                    "in": receipt["records_in"],
                    "out": receipt["records_out"],
                    "bytes_sha": sha(receipt.get("output_bytes", b"")),
                    "peak_worker_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    "worker_sample_monotonic_ns": time.monotonic_ns(),
                    "worker_memory_at_task_completion": memory_point(os.getpid()),
                }
            ),
            file=f,
        )
    return receipt


def snap(w, seed=None):
    result = {}
    for folder in ("in", "moved", "out", "out1"):
        files = {}
        for p in sorted((w / folder).rglob("*")):
            if not p.is_dir():
                need(p.is_file() and not p.is_symlink(), "nonregular output")
                b = p.read_bytes()
                obj = {"bytes": len(b), "sha": sha(b)}
                if folder.startswith("out"):
                    reader = csv.DictReader(io.StringIO(b.decode(), newline=""))
                    rr = list(reader)
                    need(
                        reader.fieldnames == ["id", "payload"]
                        and all(
                            set(r) == {"id", "payload"}
                            and r["payload"] == payload(int(r["id"]), seed)
                            and str(int(r["id"])) == r["id"]
                            for r in rr
                        ),
                        "bad CSV content",
                    )
                    obj["ids"] = [int(r["id"]) for r in rr]
                files[str(p.relative_to(w / folder))] = obj
        result[folder] = files
    return result


def probe(source, w, fault, dest, seed=None):
    from typer.testing import CliRunner

    from tram.cli.main import app
    from tram.connectors.local.sink import LocalSink
    from tram.connectors.local.source import LocalSource
    from tram.interfaces.base_source import DecodedBatch
    from tram.pipeline import process_sharding as ps

    imports = source_ok(source)
    events = []
    native = ps.ProcessPoolExecutor

    class Pool(native):
        def __init__(self, *args, **kw):
            method = kw["mp_context"].get_start_method()
            need(method == "forkserver", "real default Linux forkserver required")
            events.append(["pool", method])
            super().__init__(*args, **kw)

        def submit(self, fn, task):
            return super().submit(process_task, fn, task, str(dest), str(source))

    def traced(owner, name):
        real = getattr(owner, name)

        def wrap(self, *a, **kw):
            if name == "finalize_source" and fault == "second-hook" and self.path.name == "out1":
                events.append(["rejected-hook", self.path.name])
                raise OSError("synthetic second sink hook stopped")
            value = real(self, *a, **kw)
            if name in ("write", "commit", "finalize_source"):
                events.append(
                    [
                        name,
                        self.path.name,
                        sha(a[0])
                        if name == "write"
                        else value.confirmed
                        if name == "commit"
                        else a[1],
                    ]
                )
            elif name == "ack":
                events.append([name, a[0]["source_filename"], str(a[1])])
            return value

        return patch.object(owner, name, wrap)

    original = LocalSource.read

    def read(self):
        for b, m in original(self):
            events.append(["read", m["source_filename"], len(b)])
            if fault == "mixed" and m["source_filename"] == "z.ndjson":
                b = DecodedBatch(
                    records=[json.loads(line) for line in b.splitlines()], raw_bytes_len=len(b)
                )
            yield b, m
        if fault == "late":
            events.append(["late", "after-enumeration"])
            raise OSError("synthetic late enumeration failure")

    with ExitStack() as stack:
        for p in (
            patch.object(LocalSource, "read", read),
            patch.object(ps, "ProcessPoolExecutor", Pool),
            traced(LocalSource, "ack"),
            traced(LocalSink, "write"),
            traced(LocalSink, "commit"),
            traced(LocalSink, "finalize_source"),
        ):
            stack.enter_context(p)
        t = time.perf_counter_ns()
        res = CliRunner().invoke(app, ["run", str(w / "pipeline.yaml")], color=False)
        wall = time.perf_counter_ns() - t
    groups = re.search(r"Completed: (\d+) records in, (\d+) out, (\d+) skipped", res.output)
    workers = [
        json.loads(line)
        for f in sorted(dest.glob("tasks-*.jsonl"))
        for line in f.read_text().splitlines()
    ]
    need(
        all(r["method"] == "forkserver" and r["pid"] != os.getpid() for r in workers),
        "non-native or in-process child",
    )
    put(
        dest / "result.json",
        {
            "exit": res.exit_code,
            "exception": repr(res.exception),
            "counts": list(map(int, groups.groups())) if groups else None,
            "events": events,
            "workers": workers,
            "parent_pid": os.getpid(),
            "files": snap(w, seed),
            "imports": imports,
            "cli_wall_ns": wall,
            "peak_self_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "cli_tail": res.output[-1200:],
        },
    )


if __name__ == "__main__":
    probe(
        Path(sys.argv[1]).resolve(),
        Path(sys.argv[2]),
        sys.argv[3],
        Path(sys.argv[4]),
        int(sys.argv[5]) if len(sys.argv) == 6 else None,
    )
