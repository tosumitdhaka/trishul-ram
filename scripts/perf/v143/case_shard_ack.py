"""G02 whole-unit correctness first. Paired timing only on identical delivered work."""

import collections
import json
import math
import os
import platform
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path
from xml.etree import ElementTree as ET

from guard import PIN, TREE, git
from shard_deployed import run_deployed
from shard_probe import config, csv_bytes, env, memory_point, need, put, rows, sha

HERE = Path(__file__).resolve().parent
SEEDS = (42, 143, 1143)
PAIRS = 7
SAMPLE_INTERVAL_S = 0.025
TRIAL_LIMIT_S = 20
TIMING_BUDGET_S = 720
THRESHOLD = 1.05
TESTS = {
    "test_g02_explicit_local_filter": 29,
    "test_perf_c02_csv_sharding": 20,
    "test_perf_c05_reference_retention": 12,
}


def ref(p):
    return {"commit": git(p, "rev-parse", "HEAD"), "tree": git(p, "rev-parse", "HEAD^{tree}")}


def fixtures(w, name, n, minimum, files=1, sinks=1, seed=None):
    (w / "in").mkdir(parents=True)
    for idx, f in enumerate(["a.ndjson", "z.ndjson"][:files]):
        (w / "in" / f).write_bytes(rows(120 * idx, 120 * (idx + 1), seed))
    cfg = config(w, name, n, minimum, sinks=sinks)
    (w / "pipeline.yaml").write_text(json.dumps(cfg))


def execute(source, w, iteration, fault, raw, *, seed=None, labels=None, deadline=None):
    dest = w / str(iteration)
    dest.mkdir()
    cmd = [
        sys.executable,
        "-s",
        "-B",
        str(HERE / "shard_probe.py"),
        str(source),
        str(w),
        fault,
        str(dest),
    ]
    samples = []
    started = time.monotonic_ns()
    with (dest / "cli.log").open("x") as log:
        if seed is None:
            p = subprocess.run(
                cmd,
                env=env(source, w),
                cwd=w,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=65,
            )
        else:
            need(labels is not None and deadline is not None, "missing timed study contract")
            cmd.append(str(seed))
            p = subprocess.Popen(
                cmd,
                env=env(source, w),
                cwd=w,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            cutoff = min(deadline, time.monotonic() + TRIAL_LIMIT_S)
            try:
                while p.poll() is None:
                    need(
                        time.monotonic() < cutoff, "timing budget exceeded; retain partial evidence"
                    )
                    try:
                        m = memory_point(p.pid)
                        samples.append({"elapsed_ns": time.monotonic_ns() - started, **m})
                    except (FileNotFoundError, ProcessLookupError):
                        pass  # child may have exited between poll and proc read
                    time.sleep(SAMPLE_INTERVAL_S)
            finally:
                if p.poll() is None:
                    os.killpg(p.pid, signal.SIGKILL)
                    p.wait()
    process_wall_ns = time.monotonic_ns() - started
    need(p.returncode == 0, "probe process failed: " + (dest / "cli.log").read_text()[-2400:])
    r = json.loads((dest / "result.json").read_text())
    if seed is not None:
        need(samples, "missing periodic parent RSS/PSS samples")
        r["sample_interval_ms"] = 25
        r["parent_memory_samples"] = samples
        r["process_wall_ns_incl_poll"] = process_wall_ns
    raw.write(
        json.dumps(
            {
                "case": w.name,
                "iteration": iteration,
                "source": ref(source),
                "seed": seed,
                **(labels or {}),
                **r,
            },
            sort_keys=True,
        )
        + "\n"
    )
    raw.flush()
    for name, got in r["imports"].items():
        need(got == sha((source / name).read_bytes()), "wrong consumer source hash " + name)
    return r


def all_input(files, seed=None):
    return {
        f: {"bytes": len(data), "sha": sha(data)}
        for f, data in zip(("a.ndjson", "z.ndjson"), (rows(seed=seed), rows(120, 240, seed)))
        if f == "a.ndjson" or files == 2
    }


def check(r, n, minimum, files=1, old=False, again=False, mixed=False, sinks=1, seed=None):
    empty_old = old and minimum == 120 and n == 1 and files == 1
    source = all_input(files, seed)
    expected_ids = {
        f: [i for i in range(k * 120, (k + 1) * 120) if i >= minimum] for k, f in enumerate(source)
    }
    outputs = {}
    for f, ids in expected_ids.items():
        if ids:
            b = csv_bytes(ids, seed)
            outputs[f + ".csv"] = {"bytes": len(b), "sha": sha(b), "ids": ids}
    hot = not again or empty_old
    expected_counts = [120 * files, sum(map(len, expected_ids.values())), 0] if hot else [0, 0, 0]
    need(
        (r["exit"], r["counts"]) == (0, expected_counts),
        "wrong CLI result: " + str((r["exit"], r["counts"], r["exception"])),
    )
    actual = r["files"]
    need(
        actual
        == {
            "in": source if empty_old else {},
            "moved": {} if empty_old else source,
            "out": outputs,
            "out1": outputs if sinks == 2 else {},
        },
        "consumer file/content mismatch",
    )
    ack = [x[1:] for x in r["events"] if x[0] == "ack"]
    expected_ack = (
        [[f, "delivered" if ids else "filtered"] for f, ids in expected_ids.items()]
        if hot and not empty_old
        else []
    )
    need(ack == expected_ack, "ACK differs from physical oracle")
    ev = r["events"]
    if not empty_old and hot:
        for f, reason in expected_ack:
            j = ev.index(["ack", f, reason])
            for folder in ("out", "out1")[:sinks]:
                need(
                    ["commit", folder, True] in ev[:j]
                    and ["finalize_source", folder, True] in ev[:j],
                    "missing confirmed pre-ACK sink barrier",
                )
    need(not any(x[0] == "commit" and not x[2] for x in ev), "negative commit in positive control")
    if len(expected_ack) == 1 and sinks == 2:
        barriers = [e for e in ev if e[0] in ("commit", "finalize_source", "ack")]
        need(
            barriers
            == [
                ["commit", "out", True],
                ["commit", "out1", True],
                ["finalize_source", "out", True],
                ["finalize_source", "out1", True],
                ["ack", *expected_ack[0]],
                ["commit", "out", True],
                ["commit", "out1", True],
            ],
            "two-sink completion barrier/order mismatch",
        )
    native = n == 2 and hot and not mixed
    tasks = r["workers"]
    need(bool(tasks) == native, "missing real child or unexpectedly sharded")
    need(any(x == ["pool", "forkserver"] for x in ev) == native, "missing native pool provenance")
    if native:
        need(
            sum(t["in"] for t in tasks) == files * 120
            and sum(t["out"] for t in tasks) == sum(map(len, expected_ids.values())),
            "native work mismatch",
        )
        if files == 1:
            # Position, not completion order or task size, identifies an empty
            # FIRST shard. Reconstruct both input ranges with the independent producer.
            parts = sorted((t["shard_index"], t["in"], t["out"], t["raw_bytes_sha"]) for t in tasks)
            need(
                parts
                == [
                    (0, 61, max(0, 61 - minimum), sha(rows(0, 61, seed))),
                    (1, 59, min(59, max(0, 120 - minimum)), sha(rows(61, 120, seed))),
                ],
                "native input position/content or surviving shard mismatch",
            )
    if mixed and hot:
        reads = [x[1] for x in ev if x[0] == "read"]
        need(reads == list(source) * 2, "mixed fallback did not replay exact units")
    writes = [x[1:] for x in ev if x[0] == "write"]
    if not hot or empty_old or not outputs:
        need(not writes, "unexpected byte writes")
    return {
        "files": actual,
        "writes": writes,
        "ack": ack,
        "commits": [x for x in ev if x[0] in ("commit", "finalize_source")],
        "counts": r["counts"],
    }


def correctness(source, root, evidence, old, raw):
    name = "anchor" if old else "candidate"
    controls = []
    for n, minimum, mode, k, sinks in [
        (1, 120, "plain", 1, 1),
        (2, 120, "plain", 1, 1),
        (1, 90, "plain", 1, 1),
        (2, 90, "plain", 1, 1),
        (2, 90, "late", 2, 1),
        (2, 90, "mixed", 2, 1),
        (1, 120, "second-hook", 1, 2),
        (1, 120, "plain", 1, 2),
    ]:
        w = root / f"{name}-{mode}-n{n}-m{minimum}-s{sinks}"
        fixtures(w, "shard-ack", n, minimum, k, sinks)
        for it in (1, 2):
            fault = mode if it == 1 else "plain"
            r = execute(source, w, it, fault, raw)
            adverse = it == 1 and mode in ("second-hook", "late")
            if adverse:
                need(
                    r["files"] == {"in": all_input(k), "moved": {}, "out": {}, "out1": {}}
                    and not any(x[0] == "ack" for x in r["events"]),
                    "unsafe source ACK in adverse case",
                )
                if mode == "late":
                    need(
                        r["exit"] != 0 and [x[0] for x in r["events"]] == ["read", "read", "late"],
                        "late admission effects",
                    )
                else:
                    need(
                        ["rejected-hook", "out1"] in r["events"]
                        and ["finalize_source", "out", True] in r["events"]
                        and r["exit"] == 0
                        and r["counts"] == [120, 0, 0],
                        "second sink hook fault not exercised",
                    )
            else:
                check(
                    r,
                    n,
                    minimum,
                    k,
                    old,
                    again=it == 2 and mode not in ("second-hook", "late"),
                    mixed=fault == "mixed",
                    sinks=sinks,
                )
            controls.append(
                {
                    "case": w.name,
                    "iteration": it,
                    "counts": r["counts"],
                    "acks": [x for x in r["events"] if x[0] == "ack"],
                    "input_files": len(r["files"]["in"]),
                    "child_pids": sorted({x["pid"] for x in r["workers"]}),
                }
            )
    put(evidence / f"shard-{name}-correctness.json", controls)


def focused(source, room, evidence):
    # Do not use pytest from a different checkout. A neutral cwd + selected
    # package import is required, especially for old-red tests.
    import_check = "from pathlib import Path;import tram,pyarrow;assert Path(tram.__file__).resolve().is_relative_to(Path(__import__('sys').argv[1])/'tram');print(tram.__file__,pyarrow.__version__)"
    e = env(source, room)
    checks = subprocess.check_output(
        [sys.executable, "-s", "-B", "-c", import_check, str(source)], env=e, cwd=room, text=True
    )
    xml = evidence / "shard-focused.xml"
    paths = [source / "tests" / "unit" / (n + ".py") for n in TESTS]
    with (evidence / "shard-focused.log").open("x") as log:
        p = subprocess.run(
            [
                sys.executable,
                "-s",
                "-B",
                "-m",
                "pytest",
                "-q",
                "-o",
                "addopts=",
                "-p",
                "no:cacheprovider",
                "--junitxml",
                str(xml),
                *map(str, paths),
            ],
            env=e,
            cwd=room,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=300,
        )
    need(
        p.returncode == 0,
        "focused tests failed: " + (evidence / "shard-focused.log").read_text()[-1800:],
    )
    cases = ET.parse(xml).findall(".//testcase")
    need(
        not any(t.findall("failure") + t.findall("skipped") + t.findall("error") for t in cases),
        "focused skip/fail",
    )
    need(len({(t.get("classname"), t.get("name")) for t in cases}) == len(cases), "duplicate tests")
    counts = collections.Counter(t.get("classname").split(".")[-1] for t in cases)
    need(counts == TESTS, "focused gate count drift: " + str(counts))
    put(
        evidence / "shard-focused.json",
        {
            "source": ref(source),
            "source_check": checks.strip(),
            "counts": counts,
            "skips": 0,
            "xml_sha": sha(xml.read_bytes()),
            "files": {p.name: sha(p.read_bytes()) for p in paths},
        },
    )


def metrics(ns):
    med = statistics.median(ns)
    return {
        "median": med,
        "p95_nearest_rank": sorted(ns)[math.ceil(0.95 * len(ns)) - 1],
        "min": min(ns),
        "max": max(ns),
        "mad": statistics.median(abs(x - med) for x in ns),
    }


def timing(baseline, candidate, root, raw, study_log):
    output = {}
    deadline = time.monotonic() + TIMING_BUDGET_S
    want_hashes = {seed: sha(rows(seed=seed)) for seed in SEEDS}
    need(len(set(want_hashes.values())) == len(SEEDS), "confirmation seeds not independent")

    def study(n, profile, seed, phase, ident, expected_work):
        pairs = []
        for i in range(PAIRS + 1):
            # Seven measured pairs necessarily have a 4/3 order imbalance;
            # alternate the starting order across the six predeclared profiles.
            # Repeats intentionally reuse the identical order and exact fixture.
            order = "AB" if (i + phase) % 2 == 0 else "BA"
            sides = {}
            for label in order:
                need(time.monotonic() < deadline, "bounded timing budget exceeded")
                source = baseline if label == "A" else candidate
                w = root / f"timed-n{n}-seed{seed}-study{ident}-p{i}-{label}"
                fixtures(w, "same-survivors", n, 90, seed=seed)
                data = (w / "in" / "a.ndjson").read_bytes()
                need(sha(data) == want_hashes[seed], "fixture drift")
                labels = {
                    "profile": profile,
                    "study": ident,
                    "side": label,
                    "pair": i,
                    "order": order,
                    "warmup": i == 0,
                    "input_sha256": want_hashes[seed],
                    "input_bytes": len(data),
                }
                try:
                    r = execute(
                        source, w, 1, "plain", raw, seed=seed, labels=labels, deadline=deadline
                    )
                    parity = check(r, n, 90, seed=seed)
                    # Exact same independent bytes, counts, ordered typed IDs &
                    # expected ACK/commit trace for each repetition, not just A/B.
                    work = sha(json.dumps(parity, sort_keys=True).encode())
                    if expected_work is None:
                        expected_work = work
                    need(work == expected_work, "timed study performed unequal work")
                except Exception as ex:
                    print(
                        json.dumps(
                            {
                                "failure": str(ex),
                                "kind": type(ex).__name__,
                                "case": w.name,
                                "source": ref(source),
                                "seed": seed,
                                **labels,
                            },
                            sort_keys=True,
                        ),
                        file=raw,
                        flush=True,
                    )
                    raise
                mem = r["parent_memory_samples"]
                worker_points = [t["worker_memory_at_task_completion"] for t in r["workers"]]
                sides[label] = {
                    "ns": r["cli_wall_ns"],
                    "process_wall_ns_incl_poll": r["process_wall_ns_incl_poll"],
                    "self_peak_rss_kib": r["peak_self_rss_kib"],
                    "sampled_parent_peak_rss_kib": max(t["rss_kib"] for t in mem),
                    "sampled_parent_peak_pss_kib": max(t["pss_kib"] for t in mem),
                    "largest_worker_peak_rss_kib": max(
                        (t["peak_worker_rss_kib"] for t in r["workers"]), default=0
                    ),
                    "largest_worker_task_pss_kib": max(
                        (m["pss_kib"] for m in worker_points), default=0
                    ),
                    "physical_receipt": work,
                    "sample_count": len(mem),
                }
            need(
                set(sides) == {"A", "B"}
                and sides["A"]["physical_receipt"] == sides["B"]["physical_receipt"],
                "incomplete or unequal timed pair",
            )
            pairs.append({"i": i, "order": order, "warmup": i == 0, **sides})
        measured = pairs[1:]
        ratios = [p["B"]["ns"] / p["A"]["ns"] for p in measured]
        summary = {
            "profile": profile,
            "seed": seed,
            "study": ident,
            "pairs": PAIRS,
            "input_sha256": want_hashes[seed],
            "physical_receipt": expected_work,
            "paired_raw": pairs,
            "bins": {
                side: {
                    k: metrics([p[side][k] for p in measured])
                    for k in (
                        "ns",
                        "process_wall_ns_incl_poll",
                        "self_peak_rss_kib",
                        "sampled_parent_peak_rss_kib",
                        "sampled_parent_peak_pss_kib",
                        "largest_worker_peak_rss_kib",
                        "largest_worker_task_pss_kib",
                    )
                }
                for side in ("A", "B")
            },
            "paired_candidate_over_baseline_time": metrics(ratios),
            "median_paired_B_over_A_time": statistics.median(ratios),
            "regression_signal_over_5pct": statistics.median(ratios) > THRESHOLD,
        }
        # Preserve the original study before attempting its possible repeat.
        print(json.dumps(summary, sort_keys=True), file=study_log, flush=True)
        return summary, expected_work

    for ni, (n, profile) in enumerate(
        ((1, "ordinary-serial-survivors"), (2, "adverse-native-first-empty-survivors"))
    ):
        for si, seed in enumerate(SEEDS):
            phase = (ni + si) % 2
            first, frozen = study(n, profile, seed, phase, 1, None)
            # Exactly one bounded identical repeat iff the predeclared median
            # paired B/A shift exceeds 5%, even if the first is noisy.
            retry = (
                study(n, profile, seed, phase, 2, frozen)[0]
                if first["regression_signal_over_5pct"]
                else None
            )
            output[f"{profile}/{seed}"] = {
                "first": first,
                "repeat": retry,
                "review_signal": "reproduced >5% shift: review correctness overhead"
                if retry and retry["regression_signal_over_5pct"]
                else "initial >5% shift not reproduced; retain both"
                if retry
                else "no threshold trigger; not a speedup claim",
            }
    return output


def run(
    baseline: Path, candidate: Path, anchor: Path, evidence: Path, workroot: Path, context: dict
) -> None:
    need(
        sys.platform.startswith("linux") and not os.environ.get("G02_TEST_PORTABLE_SPAWN"),
        "normal Linux forkserver required",
    )
    need(ref(anchor) == {"commit": PIN, "tree": TREE}, "wrong release old-red")
    for p, commit, tree in [
        (baseline, "baseline", "baseline_tree"),
        (candidate, "merge", "candidate_tree"),
    ]:
        need(ref(p) == {"commit": context[commit], "tree": context[tree]}, "wrong source ref")
    root = workroot / "shard-w"
    root.mkdir()
    for source in (baseline, candidate, anchor):
        need(
            not git(source, "status", "--porcelain", "--untracked-files=all"),
            "dirty input checkout",
        )
    focused(candidate, root, evidence)
    with (evidence / "shard-raw.jsonl").open("x") as raw:
        correctness(anchor, root, evidence, True, raw)
        correctness(candidate, root, evidence, False, raw)
        for old, source in ((True, anchor), (False, candidate)):
            label = "anchor" if old else "candidate"
            run_deployed(
                source, root / ("deployed-" + label), old, evidence / f"shard-{label}-deployed.json"
            )
        with (evidence / "shard-studies.jsonl").open("x") as studies:
            timed = timing(baseline, candidate, root, raw, studies)
    put(
        evidence / "shard-timing.json",
        {
            "machine": platform.platform(),
            "owner": "benchmark not a throughput claim",
            "equal_work": "120 NDJSON to 30 exactly byte-identical surviving rows; ordinary serial and adverse native first-empty shard control; seeded payloads retain exact width/order/typed schema, instrumented CLI excludes interpreter startup; each trial fresh interpreter; one discarded warmup + 7 alternating pairs/profile/seed",
            "seed_values": list(SEEDS),
            "memory_scope": "CLI process periodic RSS/PSS samples (25ms nominal interval, actual timestamps; includes startup); OS peak RSS parent and largest individual native worker; actual native worker PSS/RSS at task completion. Not concurrent or summed process tree, not guaranteed peak PSS. Zero worker metric in serial denotes no native worker.",
            "tails": "Seven measured pairs give nearest-rank p95=max, sparse and not statistically meaningful; no p99 or aggregate speed claim.",
            "repeat_policy": "Median paired B/A>1.05 triggers one identical bounded repeat; originals preserved; reproducible shift requires reviewer decision; no reroll.",
            "timing_budget_s": TIMING_BUDGET_S,
            "trial_timeout_s": TRIAL_LIMIT_S,
            "results": timed,
        },
    )
    put(
        evidence / "shard-complete.json",
        {
            "source": {
                "baseline": ref(baseline),
                "candidate": ref(candidate),
                "anchor": ref(anchor),
            },
            "release_anchor_serial": {
                "first_read": 120,
                "filtered_ack": 0,
                "mark": 0,
                "delivered_checkpoints": 0,
                "restart_read": 120,
            },
            "candidate_serial": {
                "first_read": 120,
                "filtered_ack": 1,
                "mark": 1,
                "delivered_checkpoints": 0,
                "restart_read": 0,
            },
            "focused_passed": 61,
            "native": "actual default Linux forkserver child PID+per-task counts",
            "deployed": "separate loopback manager and worker processes; started twice from persistent SQLite including run history, manager processed files/checkpoint receipts and worker completion journal",
            "limits": "Local whole-unit NDJSON exact intentional built-ins only. Existing native hook/error dispositions, mutable source identity/SHARD-ID and #139 remain separate. No speed claim for fewer repeated reads; no power-loss or multi-host acceptance.",
            "evidence_sha256": {
                p.name: sha(p.read_bytes()) for p in sorted(evidence.glob("shard-*")) if p.is_file()
            },
        },
    )
