"""H bootstrap only. Product never supplies the expected visible outputs."""

import json
import os
import random
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from guard import canon, digest, need

HERE = Path(__file__).resolve().parent
PROFILES = {"ordinary": (128, "json"), "adverse": (513, "msgpack"), "small": (1, "json")}


def rows(seed, n):
    r = random.Random(seed)
    return [
        {
            "id": i,
            "key": r.choice(["", "हिंदी", "a,\n", "beta"]),
            "value": (True, 0, 1.5, None, "1")[i % 5],
        }
        for i in range(n)
    ]


def deadline(elapsed):
    need(elapsed < 45_000_000_000, "trial timeout")


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        need(key not in obj, "duplicate key in emitted object")
        obj[key] = value
    return obj


def consumer(out, fmt, expected):
    paths = sorted(p.relative_to(out).as_posix() for p in out.rglob("*"))
    name = "rows." + fmt
    need(paths == [name], "missing/stale/extra physical output")
    p = out / name
    need(not p.is_symlink() and p.is_file(), "nonregular physical output")
    data = p.read_bytes()
    if fmt == "msgpack":
        # Different decoder implementation from the measured native extension.
        from msgpack.fallback import unpackb

        got = unpackb(data, raw=False, strict_map_key=True, object_pairs_hook=unique_object)
    else:
        got = json.loads(data, object_pairs_hook=unique_object)
    need(canon(got) == canon(expected), "wrong typed rows/order")
    return {
        "visible_rows": len(got),
        "bytes": len(data),
        "physical_sha256": digest(data),
        "typed_rows_sha256": digest(canon(got)),
        "files": [name],
    }


def trial(source, workroot, seed, profile):
    n, fmt = PROFILES[profile]
    expected = rows(seed, n)
    with tempfile.TemporaryDirectory(dir=workroot) as d:
        w = Path(d)
        inp = w / "input"
        out = w / "out"
        inp.mkdir()
        out.mkdir()
        payload = canon(expected)
        (inp / "rows.json").write_bytes(payload)
        cfg = {
            "name": "v143-h-aa",
            "source": {
                "type": "local",
                "path": str(inp),
                "file_pattern": "rows.json",
                "skip_processed": False,
            },
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": fmt},
            "transforms": [],
            "sinks": [
                {
                    "type": "local",
                    "path": str(out),
                    "filename_template": "rows." + fmt,
                    "overwrite": True,
                }
            ],
        }
        config = w / "pipeline.yml"
        config.write_text(json.dumps(cfg))
        meta = w / "meta"
        log = w / "cli.log"
        env = {
            "HOME": str(w),
            "TMPDIR": str(w),
            "PATH": os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"]),
            "TZ": "UTC",
            "LC_ALL": "C.UTF-8",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "PYTHONHASHSEED": "42",
        }
        samples = []
        with log.open("w") as stream:
            start = time.perf_counter_ns()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-s",
                    "-P",
                    "-B",
                    str(HERE / "entry.py"),
                    str(source),
                    str(config),
                    str(meta),
                ],
                cwd=w,
                env=env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                while proc.poll() is None:
                    delta = time.perf_counter_ns() - start
                    deadline(delta)
                    try:
                        snap = Path(f"/proc/{proc.pid}/smaps_rollup").read_text()
                        m = re.search(r"^Pss:\s+(\d+) kB", snap, re.M)
                        if m:
                            samples.append([delta, int(m.group(1))])
                    except (FileNotFoundError, ProcessLookupError):
                        pass
                    time.sleep(0.025)
            finally:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            wall = time.perf_counter_ns() - start
        if proc.returncode:
            raise RuntimeError(f"CLI exit {proc.returncode}: " + log.read_text()[-1600:])
        measured = json.loads(meta.read_text())
        need(
            measured["ns"] > 0
            and measured["self_ru_maxrss_KiB"] > 0
            and samples
            and len(measured["imports"]) > 1,
            "incomplete source or resource receipt",
        )
        return {
            "consumer": consumer(out, fmt, expected),
            "entry_ns": measured["ns"],
            "wall_ns_incl_poll": wall,
            "self_pss_samples_ns_KiB": samples,
            "self_rss_highwater_KiB": measured["self_ru_maxrss_KiB"],
            "imports": measured["imports"],
            "versions": measured["versions"],
            "python": measured["python"],
            "packer": measured["packer_class"],
            "input_bytes": len(payload),
            "fixture_sha256": digest(payload),
            "input_rows": n,
        }


def stats(nums):
    m = statistics.median(nums)
    return {"median": m, "MAD": statistics.median(abs(v - m) for v in nums)}


def compare(sources, refs, output, tmp, *, profiles, seeds):
    raw = output.with_suffix(".jsonl")
    report = {}
    # One fresh process/pair/side; warmup primes OS, not Python. No percentile from 7 timings.
    with raw.open("x") as f:
        for profile in profiles:
            for seed in seeds:
                group = []
                key = f"{profile}/{seed}"
                seen = None
                for pair in range(8):
                    for side in ("A", "B") if pair % 2 == 0 else ("B", "A"):
                        try:
                            v = trial(sources[side], tmp, seed, profile)
                        except Exception as exc:
                            f.write(
                                json.dumps(
                                    {
                                        "profile": profile,
                                        "seed": seed,
                                        "pair": pair,
                                        "side": side,
                                        "failure": str(exc),
                                    }
                                )
                                + "\n"
                            )
                            f.flush()
                            raise
                        v.update(
                            phase="warmup" if not pair else "measured",
                            pair=pair,
                            side=side,
                            seed=seed,
                            profile=profile,
                            commit=refs[side][0],
                            tree=refs[side][1],
                        )
                        f.write(json.dumps(v, sort_keys=True) + "\n")
                        f.flush()
                        inv = (
                            v["fixture_sha256"],
                            v["consumer"],
                            v["versions"],
                            v["packer"],
                            v["python"],
                        )
                        if seen is None:
                            seen = inv
                        need(seen == inv, "fixtures, dependencies or physical consumers differ")
                        if pair:
                            group.append(v)
                a = {x["pair"]: x["entry_ns"] for x in group if x["side"] == "A"}
                b = {x["pair"]: x["entry_ns"] for x in group if x["side"] == "B"}
                need(set(a) == set(b) == set(range(1, 8)), "incomplete pairs")
                report[key] = {
                    "units": "ns",
                    "A": stats(a.values()),
                    "B": stats(b.values()),
                    "paired_A_over_B": stats([a[k] / b[k] for k in a]),
                    "consumer": seen[1],
                    "review_signal": (
                        "repeat-one-identical-study-before-decision"
                        if statistics.median([b[k] / a[k] for k in a]) > 1.05
                        else "no-threshold-trigger; not evidence of a product speedup"
                    ),
                }
    with output.open("x") as f:
        json.dump(
            {
                "scope": "bootstrap controls only; not a benefit, failure waiver, or a product lane approval",
                "raw_sha256": digest(raw.read_bytes()),
                "cases": report,
            },
            f,
            indent=2,
        )
