import collections
import gc
import hashlib
import importlib.util
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
BASELINE, CANDIDATE, R, WORK = map(lambda p: Path(p).resolve(), sys.argv[1:5])
E = R / "evidence"
E.mkdir()
F = json.loads((HERE / "local_empty_stability_plan.json").read_text())
SOURCES = {"baseline": BASELINE, "candidate": CANDIDATE}


def sha(b):
    return hashlib.sha256(b).hexdigest()


def save(p, obj):
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n")


def dataset(profile, seed):
    return R / "fixtures" / f"{seed}-{profile}"


def source_cfg(profile, seed, seconds=None):
    f = F["profiles"][profile]
    c = {"type": "local", "path": str(dataset(profile, seed)), "file_pattern": "*"}
    if f["suffix"]:
        c["file_done_suffix"] = ".done"
    if seconds is None:
        seconds = f["seconds"]
    if seconds:
        c["file_stability_seconds"] = seconds
    if f["age"]:
        c["file_min_age_seconds"] = f["age"]
    return c


def read_manifest(profile, seed):
    d = dataset(profile, seed)
    return json.loads(d.with_suffix(".manifest.json").read_text())


def expected(profile, seed):
    c = F["profiles"][profile]
    return [r for r in read_manifest(profile, seed) if (not c["age"] or r["old"])]


def prepare():
    (R / "fixtures").mkdir()
    for seed in F["seeds"]:
        for profile, c in F["profiles"].items():
            d = dataset(profile, seed)
            d.mkdir()
            order = list(range(c["old"] + c["young"]))
            rng = random.Random(seed)
            rng.shuffle(order)
            rows = []
            for i in order:
                old = i < c["old"]
                name = f"part-{i:04d}.json" + (".done" if c["suffix"] else "")
                p = d / name
                obj = {
                    "id": i,
                    "label": f"local-{seed}-{i}",
                    "value": i + 0.125,
                    "flag": bool(i % 2),
                }
                b = json.dumps([obj], separators=(",", ":")).encode()
                p.write_bytes(b)
                stamp = time.time() - (7200 if old else 10)
                os.utime(p, (stamp, stamp))
                rows.append(
                    {
                        "name": name,
                        "id": i,
                        "old": old,
                        "mtime_ns": p.stat().st_mtime_ns,
                        "sha256": sha(b),
                        "bytes": len(b),
                    }
                )
            save(d.with_suffix(".manifest.json"), sorted(rows, key=lambda r: r["name"]))


def verify(profile, seed, items):
    cfg = F["profiles"][profile]
    d = dataset(profile, seed)
    ex = expected(profile, seed)
    assert len(ex) == len(items)
    result = []
    for (raw, meta), r in zip(items, ex):
        stripped = r["name"][:-5] if cfg["suffix"] else r["name"]
        assert meta == {"source_filename": stripped, "source_path": str(d / r["name"])}
        assert sha(raw) == r["sha256"] and len(raw) == r["bytes"]
        obj = json.loads(raw)[0]
        assert type(obj["id"]) is int and type(obj["value"]) is float and type(obj["flag"]) is bool
        result.append({"meta": meta, "sha256": sha(raw), "bytes": len(raw), "id": obj["id"]})
    return result


def modules():
    sys.path.insert(0, str(CANDIDATE))
    import tram.connectors.local.source as cand

    old = BASELINE / "tram/connectors/local/source.py"
    spec = importlib.util.spec_from_file_location(
        "tram.connectors.local._a0290_exact_baseline", old
    )
    base = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = base
    spec.loader.exec_module(base)
    assert (
        Path(cand.__file__).resolve() == CANDIDATE / "tram/connectors/local/source.py"
        and Path(base.__file__) == old
    )

    def deny(event, args):
        if event in ("socket.bind", "socket.connect", "socket.sendto"):
            raise AssertionError(event)

    sys.addaudithook(deny)
    deps = (
        "tram.interfaces.base_source",
        "tram.connectors.config_utils",
        "tram.core.exceptions",
        "tram.registry.registry",
    )
    actual = {}
    for name in deps:
        mod = __import__(name, fromlist=["x"])
        path = Path(mod.__file__).resolve()
        assert path == CANDIDATE / (name.replace(".", "/") + ".py")
        actual[name] = {"path": str(path), "sha256": sha(path.read_bytes())}
    identity = {
        "baseline": {"path": str(old), "sha256": sha(old.read_bytes())},
        "candidate": {
            "path": str(Path(cand.__file__).resolve()),
            "sha256": sha(Path(cand.__file__).read_bytes()),
        },
        "common_imports": actual,
    }
    file = E / "direct-identity.json"
    if file.exists():
        assert json.loads(file.read_text()) == identity
    else:
        save(file, identity)
    return {"A": base, "B": cand}


def direct():
    mods = modules()
    out = E / "direct"
    out.mkdir()

    def run(module, profile, seed, seconds=None):
        return list(module.LocalSource(source_cfg(profile, seed, seconds)).read())

    def timed(module, label, mode, profile, seed, rep, pos):
        gc.collect()
        a = time.perf_counter_ns()
        b = time.process_time_ns()
        rows = run(module, profile, seed)
        w = time.perf_counter_ns() - a
        c = time.process_time_ns() - b
        result = verify(profile, seed, rows)
        receipt = {
            "profile": profile,
            "seed": seed,
            "rep": rep,
            "mode": mode,
            "arm": label,
            "position": pos,
            "wall_ns": w,
            "cpu_ns": c,
            "files": len(result),
            "result_sha256": sha(json.dumps(result, separators=(",", ":")).encode()),
        }
        with (out / "arms.jsonl").open("a") as fp:
            fp.write(json.dumps(receipt) + "\n")
        return receipt

    for seed in F["seeds"]:
        for mod in mods.values():
            verify("default", seed, run(mod, "default", seed))
        for profile in F["profiles"]:
            for rep in range(7):
                # deterministic interleave both modes, balanced A/B order.
                for mode in ["ab", "aa"] if (seed + rep) % 2 else ["aa", "ab"]:
                    order = ["A", "B"] if (rep + seed + (mode == "aa")) % 2 else ["B", "A"]
                    paired = {
                        "profile": profile,
                        "seed": seed,
                        "rep": rep,
                        "mode": mode,
                        "order": "".join(order),
                    }
                    for pos, label in enumerate(order):
                        mod = mods[label] if mode == "ab" else mods["A"]
                        paired[label] = timed(mod, label, mode, profile, seed, rep, pos)
                    with (out / "pairs.jsonl").open("a") as fp:
                        fp.write(json.dumps(paired) + "\n")
            print("complete", seed, profile, flush=True)


def trace():
    mods = modules()
    out = E / "trace"
    out.mkdir()
    for label, mod in mods.items():
        for profile in F["profiles"]:
            for seconds in [None, 30] if profile in ("empty", "all-young") else [None]:
                d = dataset(profile, 42)
                payload = source_cfg(profile, 42, seconds)
                phase = ["initial"]
                counts = collections.Counter()
                sorts = []
                sleeps = []
                seen = []
                astat = Path.stat
                ais = Path.is_file
                aglob = Path.glob
                stable = mod.LocalSource._stable_candidates

                def own(p):
                    return str(p) == str(d) or str(p).startswith(str(d) + "/")

                def stat(path, *a, **k):
                    if own(path):
                        counts[phase[0] + "_stat"] += 1
                    return astat(path, *a, **k)

                def isfile(path, *a, **k):
                    if own(path):
                        counts[phase[0] + "_is_file"] += 1
                    return ais(path, *a, **k)

                def glob(path, *a, **k):
                    if own(path):
                        counts["glob_calls"] += 1
                    for p in aglob(path, *a, **k):
                        if own(p):
                            counts["glob_results"] += 1
                        yield p

                def sr(it, *a, **k):
                    seq = list(it)
                    sorts.append(len(seq))
                    return sorted(seq, *a, **k)

                def st(self, files):
                    phase[0] = "before"
                    seen.append([x.name for x in files])
                    try:
                        return stable(self, files)
                    finally:
                        phase[0] = "read"

                def sl(n):
                    begin = time.monotonic()
                    if seconds != 30:
                        time.sleep(n)
                    sleeps.append(
                        {
                            "requested": n,
                            "elapsed_ms": None
                            if seconds == 30
                            else (time.monotonic() - begin) * 1000,
                        }
                    )
                    phase[0] = "after"

                with (
                    patch.object(Path, "stat", stat),
                    patch.object(Path, "is_file", isfile),
                    patch.object(Path, "glob", glob),
                    patch.object(mod, "sorted", sr, create=True),
                    patch.object(mod.LocalSource, "_stable_candidates", st),
                    patch.object(mod, "time", SimpleNamespace(time=time.time, sleep=sl)),
                ):
                    items = list(mod.LocalSource(payload).read())
                result = verify(profile, 42, items)
                save(
                    out
                    / f"{label}-{profile}-{seconds or payload.get('file_stability_seconds', 0)}.json",
                    {
                        "arm": label,
                        "profile": profile,
                        "configured_seconds": payload.get("file_stability_seconds", 0),
                        "structural_only": seconds == 30,
                        "counts": dict(counts),
                        "sort_input": sorts,
                        "sleep": sleeps,
                        "initial_names": seen,
                        "ordered": result,
                    },
                )


def cli(ref, profile):
    seed = 42
    src = SOURCES[ref]
    dir = E / "cli" / f"{ref}-{profile}"
    dir.mkdir(parents=True)
    output = dir / "out"
    output.mkdir()
    home = WORK / "cli-homes" / f"{ref}-{profile}"
    home.mkdir(parents=True)
    p = {
        "version": "1",
        "pipeline": {
            "name": "local-empty-stability-qualification",
            "enabled": False,
            "schedule": {"type": "manual"},
            "source": source_cfg(profile, seed),
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "transforms": [
                {
                    "type": "inject_meta",
                    "fields": {"source_filename": "file_name", "source_path": "source_path"},
                }
            ],
            "sinks": [
                {
                    "type": "local",
                    "path": str(output),
                    "filename_template": "{source_stem}.json",
                    "file_mode": "single",
                }
            ],
            "on_error": "abort",
        },
    }
    save(dir / "pipeline.yaml", p)
    exe = Path(sys.executable).with_name("tram")
    env = {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "PYTHONNOUSERSITE": "1",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "PYTHONHASHSEED": "42",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "TMPDIR": str(home),
        "OTEL_SDK_DISABLED": "true",
        "TRAM_STATE_DIR": str(home / "state"),
    }
    env.update(
        PYTHONPATH=str(src),
        PYTHONHASHSEED="42",
        PYTHONDONTWRITEBYTECODE="1",
        HOME=str(home),
        XDG_STATE_HOME=str(home / "state"),
        NO_COLOR="1",
    )
    wrapper = (
        "import runpy,sys,json,hashlib,pathlib;"
        "def_dummy=0\n"
        "def deny(event,args):\n if event in ('socket.bind','socket.connect','socket.sendto'):raise AssertionError(event)\n"
        "sys.addaudithook(deny)\n"
        "from tram.connectors.local import source as s\n"
        "path=pathlib.Path(s.__file__).resolve();assert path==pathlib.Path(sys.argv[1])/'tram/connectors/local/source.py'\n"
        "pathlib.Path(sys.argv[2]).write_text(json.dumps({'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}))\n"
        "sys.argv=[sys.argv[3],'run',sys.argv[4]];runpy.run_path(sys.argv[0],run_name='__main__')"
    )
    a = time.perf_counter_ns()
    q = subprocess.run(
        [
            sys.executable,
            "-B",
            "-s",
            "-c",
            wrapper,
            str(src),
            str(dir / "imports.json"),
            str(exe),
            str(dir / "pipeline.yaml"),
        ],
        cwd=dir,
        env=env,
        capture_output=True,
        timeout=90,
    )
    w = time.perf_counter_ns() - a
    (dir / "console.log").write_bytes(q.stdout + q.stderr)
    assert q.returncode == 0, (ref, profile, q.stdout[-1200:], q.stderr[-1200:])
    ex = expected(profile, seed)
    assert f"{len(ex)} records in, {len(ex)} out, 0 skipped".encode() in q.stdout
    actual = []
    files = []
    for r in ex:
        cfg = F["profiles"][profile]
        name = r["name"]
        fn = name[:-5] if cfg["suffix"] else name
        fname = Path(fn).stem + ".json"
        obj = json.loads((dataset(profile, seed) / name).read_bytes())[0]
        obj["file_name"] = fn
        obj["source_path"] = str(dataset(profile, seed) / name)
        b = (output / fname).read_bytes()
        got = json.loads(b)
        assert got == [obj] and all(type(got[0][k]) is type(v) for k, v in obj.items())
        actual.append(dict(file=fname, id=obj["id"], sha256=sha(b), bytes=len(b)))
        files.append(fname)
    assert sorted(x.name for x in output.iterdir() if x.is_file()) == sorted(files)
    result = {
        "ref": ref,
        "profile": profile,
        "wall_ns": w,
        "physical_rows": len(actual),
        "outputs": actual,
    }
    save(dir / "receipt.json", result)
    return result


if __name__ == "__main__":
    prepare()
    receipts = []
    for i, profile in enumerate(F["profiles"]):
        for ref in ["baseline", "candidate"] if i % 2 == 0 else ["candidate", "baseline"]:
            receipt = cli(ref, profile)
            receipts.append(receipt)
            save(E / "cli-receipts.json", receipts)
            print("CLI", ref, profile, receipt["physical_rows"], flush=True)
    trace()
    direct()
