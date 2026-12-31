"""Compare two clean product trees using one frozen consumer-checking harness.

Each timed sample is a fresh process. Warmups warm OS caches, not the Python
interpreter. The inner entry-point time and end-to-end child wall time are
separate. Timing is advisory; missing evidence or wrong results always fail.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
HEX = re.compile(r"[0-9a-f]{40}\Z")
IDENT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\Z")
MAX_JSON = 256 * 1024
MAX_TRIAL_EVIDENCE = 16 * 1024 * 1024


class Invalid(ValueError):
    """Invalid input or evidence."""


def require(ok, message):
    if not ok:
        raise Invalid(message)


def canon(value):
    # Python == equates True and 1; canonical JSON preserves the distinction.
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )


def read_json(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            require(key not in obj, f"duplicate JSON field: {key!r}")
            obj[key] = value
        return obj

    require(len(raw) <= MAX_JSON, "oversized JSON evidence")
    obj = json.loads(raw, object_pairs_hook=unique)
    canon(obj)  # rejects NaN/Infinity, including overflow from large exponents
    return obj


def git(root, *argv):
    return subprocess.run(
        ["git", "-C", str(root), *argv],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


def snapshot(path, expected):
    root = Path(path).resolve(strict=True)
    require(
        Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root,
        "source root is not checkout root",
    )
    sha = git(root, "rev-parse", "HEAD")
    tree = git(root, "rev-parse", "HEAD^{tree}")
    require(expected is None or expected == sha, f"unexpected tested commit: {sha}")
    require(
        not git(root, "status", "--porcelain", "--untracked-files=normal"),
        f"source checkout is not clean: {root}",
    )
    return {"path": str(root), "sha": sha, "tree": tree}


def valid_sha(x):
    return isinstance(x, str) and HEX.fullmatch(x)


def ancestry(b, c, args):
    base, head = args.pr_base, args.pr_head
    require((base is None) == (head is None), "provide both --pr-base and --pr-head")
    root = Path(c["path"])
    if base is not None:
        require(valid_sha(base) and valid_sha(head), "invalid PR object ids")
        merge_base = git(root, "merge-base", base, head)
        if c["sha"] == head:
            require(merge_base == base, "stale standalone PR head: test actual merged tree")
        else:
            require(
                git(root, "show", "-s", "--format=%P", c["sha"]).split() == [base, head],
                "tested commit is not the stated synthetic PR merge",
            )
    else:
        merge_base = git(root, "merge-base", b["sha"], c["sha"])
    require(
        args.expected_merge_base is None or args.expected_merge_base == merge_base,
        "merge-base mismatch",
    )
    return {"pr_base": base, "pr_head": head, "merge_base": merge_base}


def fingerprint(directory):
    # Frozen case adapters, driver, schema and any co-located fixture bytes.
    paths = [
        p
        for p in directory.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    ]
    # Legacy entry-point/oracle and corpus helpers used by bootstrap adapters.
    legacy = directory.parent / "microbench"
    paths.extend(legacy / n for n in ("bench_e2e.py", "corpus.py") if (legacy / n).is_file())
    rows = {
        str(p.relative_to(directory.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(paths)
    }
    return hashlib.sha256(canon(rows).encode()).hexdigest()


def environment():
    versions = {
        d.metadata["Name"]: d.version
        for d in importlib.metadata.distributions()
        if d.metadata["Name"]
    }
    return {
        "python": sys.version,
        "platform": platform.platform(),
        "sys_platform": sys.platform,
        "process_resources_policy": (
            "Linux: whole runner only, max RSS KiB and user/system CPU seconds; no child/PSS data"
            if sys.platform.startswith("linux")
            else "Unsupported platform: no runner-resource measurement"
        ),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "executable": sys.executable,
        "dependencies": dict(sorted(versions.items())),
        "fresh_process_per_trial": True,
    }


def run_child(argv, cwd, timeout, *, want_json=False):
    # Keep stdout/stderr away from archived evidence (and from unbounded capture).
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}
    }
    env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONHASHSEED="0")
    with tempfile.TemporaryFile() as log:
        start = time.perf_counter()
        with subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log if want_json else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                raise Invalid(f"case process exceeded {timeout}s") from None
        elapsed = time.perf_counter() - start
        if want_json:
            log.seek(0)
            return rc, elapsed, read_json(log.read(MAX_JSON + 1))
        return rc, elapsed, None


def declarations(meta):
    require(type(meta) is list and 1 <= len(meta) <= 128, "invalid/empty case registry")
    result = {}
    for m in meta:
        require(type(m) is dict, "invalid case declaration")
        key, profiles = m.get("id"), m.get("profiles")
        require(
            isinstance(key, str) and IDENT.fullmatch(key) and key not in result,
            "invalid/duplicate case ID",
        )
        require(
            type(profiles) is list
            and 1 <= len(profiles) <= 16
            and all(isinstance(p, str) and IDENT.fullmatch(p) for p in profiles)
            and len(set(profiles)) == len(profiles),
            "invalid/duplicate case profiles",
        )
        w = m.get("expected_baseline_failure")
        require(
            w is False or (type(w) is dict and w and set(w) <= set(profiles)),
            "invalid expected-baseline-failure declaration",
        )
        for detail in (w or {}).values():
            require(
                type(detail) is dict
                and set(detail)
                in ({"source_sha", "failure_witness"}, {"source_shas", "failure_witness"}),
                "baseline failure requires exact SHA(s) and witness only",
            )
            shas = detail["source_shas"] if "source_shas" in detail else [detail["source_sha"]]
            require(
                type(shas) is list
                and 0 < len(shas) <= 64
                and all(valid_sha(s) for s in shas)
                and len(set(shas)) == len(shas)
                and type(detail["failure_witness"]) is dict
                and bool(detail["failure_witness"]),
                "invalid baseline failure SHA/witness",
            )
        result[key] = m
    return result


def expected_witness(m, profile, sha):
    detail = (m["expected_baseline_failure"] or {}).get(profile)
    if detail and sha in detail.get("source_shas", [detail.get("source_sha")]):
        return detail["failure_witness"]
    return None


def validate_resources(receipt, *, system=None):
    """Linux getrusage(RUSAGE_SELF) only; do not equate RSS with PSS or job total."""
    system = sys.platform if system is None else system
    usage = receipt.get("process_resources")
    if not system.startswith("linux"):
        require(usage is None, "runner resources unsupported on this platform")
        return None
    require(
        type(usage) is dict
        and set(usage) == {"scope", "peak_rss_kib", "user_cpu_seconds", "system_cpu_seconds"},
        "missing/invalid Linux runner resources",
    )
    require(usage["scope"] == "whole-runner-process-only", "invalid runner resource scope")
    rss = usage["peak_rss_kib"]
    require(type(rss) is int and rss > 0, "invalid runner peak RSS KiB")
    for key in ("user_cpu_seconds", "system_cpu_seconds"):
        value = usage[key]
        require(
            type(value) in (float, int) and math.isfinite(value) and value >= 0,
            f"invalid runner {key}",
        )
    return usage


def validate(r, rc, src, case, profile, seed, witness):
    require(type(r) is dict, "receipt is not an object")
    require(
        r.get("case") == case
        and r.get("profile") == profile
        and type(r.get("seed")) is int
        and r["seed"] == seed,
        "receipt identity mismatch",
    )
    p = r.get("provenance")
    require(
        type(p) is dict
        and p.get("source_root") == src["path"]
        and p.get("source_sha") == src["sha"]
        and p.get("tree") == src["tree"],
        "receipt source/tree provenance mismatch",
    )
    import_path = p.get("import_path")
    require(
        isinstance(import_path, str)
        and Path(import_path).is_absolute()
        and Path(import_path).resolve(strict=True)
        == (Path(src["path"]) / "tram" / "__init__.py").resolve(strict=True),
        "receipt package import provenance mismatch",
    )
    duration = r.get("elapsed_seconds")
    require(
        type(duration) in (float, int) and math.isfinite(duration) and duration > 0,
        "missing/invalid timed entry point",
    )
    require(type(r.get("observables")) is dict and r["observables"], "missing consumer observables")
    require("failure_witness" in r, "missing failure_witness field")
    if witness is None:
        require(
            rc == 0 and r.get("oracle_ok") is True and r["failure_witness"] is None,
            "trial failed independent consumer oracle",
        )
    else:
        require(
            rc == 1
            and r.get("oracle_ok") is False
            and canon(r["failure_witness"]) == canon(witness),
            "baseline did not reproduce its declared exact failure witness",
        )
    metrics = r.get("metrics", {})
    require(type(metrics) is dict, "invalid metrics object")
    return {
        "elapsed_seconds": duration,
        "oracle_ok": r["oracle_ok"],
        "failure_witness": r["failure_witness"],
        "observables": r["observables"],
        "metrics": metrics,
        "process_resources": validate_resources(r),
        "provenance": p,
    }


def trial(runner, root, src, case, profile, seed, timeout, witness):
    with tempfile.TemporaryDirectory(prefix="trial-", dir=root) as tmp:
        d = Path(tmp)
        work = d / "work"
        work.mkdir()
        receipt = d / "receipt.json"
        rc, wall, _ = run_child(
            [
                sys.executable,
                "-B",
                str(runner),
                "--source-root",
                src["path"],
                "--case",
                case,
                "--profile",
                profile,
                "--seed",
                str(seed),
                "--workdir",
                str(work),
                "--output",
                str(receipt),
            ],
            d,
            timeout,
        )
        require(
            receipt.is_file() and not receipt.is_symlink() and receipt.stat().st_size <= MAX_JSON,
            "missing/oversized/invalid fresh trial receipt",
        )
        parsed = read_json(receipt.read_bytes())
        try:
            result = validate(parsed, rc, src, case, profile, seed, witness)
        except Invalid as exc:
            # Path-independent digest plus bounded witness; never archive stdout or environment values.
            detail = {
                "return_code": rc,
                "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
            }
            if isinstance(parsed, dict):
                detail["oracle_ok"] = parsed.get("oracle_ok")
                detail["witness_preview"] = canon(parsed.get("failure_witness"))[:1000]
            exc.failure_evidence = detail
            raise
        result.update(wall_seconds=wall, return_code=rc)
        return result


def summary(trials):
    timed = [r for r in trials if r["phase"] == "timed"]
    by = {
        side: {r["pair"]: r["elapsed_seconds"] for r in timed if r["side"] == side}
        for side in ("baseline", "candidate")
    }
    require(
        by["baseline"] and by["baseline"].keys() == by["candidate"].keys(),
        "missing paired measurements",
    )
    ratios = [by["baseline"][i] / by["candidate"][i] for i in by["baseline"]]

    def desc(values):
        values = list(values)
        median = statistics.median(values)
        return {"median": median, "mad": statistics.median(abs(x - median) for x in values)}

    return {
        "baseline_seconds": desc(by["baseline"].values()),
        "candidate_seconds": desc(by["candidate"].values()),
        "paired_baseline_over_candidate": desc(ratios),
        "timing_policy": "advisory; inspect medians, MAD, counters, controls and receipts",
    }


def compare(args, result, runner):
    require(
        1 <= args.warmups <= 10 and 1 <= args.reps <= 50 and 1 <= args.timeout <= 900,
        "out-of-range warmups, reps or timeout",
    )
    b, c = snapshot(args.baseline, args.expected_base), snapshot(args.candidate, args.expected_head)
    for source in (b, c):
        require(
            not args.out.resolve().is_relative_to(Path(source["path"])),
            "output must be outside both source trees",
        )
    fp = fingerprint(runner.parent)
    result["provenance"] = {
        "baseline": b,
        "candidate": c,
        "harness_sha256": fp,
        **ancestry(b, c, args),
    }
    result["environment"] = environment()
    count = 0
    trial_bytes = 0
    with tempfile.TemporaryDirectory(prefix="tram-frozen-bench-") as tmp:
        root = Path(tmp)
        rc, _, meta = run_child(
            [sys.executable, "-B", str(runner), "--list-cases"], root, args.timeout, want_json=True
        )
        require(rc == 0, "case registry failed")
        cases = declarations(meta)
        chosen = args.case or list(cases)
        require(
            len(set(chosen)) == len(chosen) and all(k in cases for k in chosen),
            "missing or duplicate requested case",
        )
        requested_profiles = args.profile or []
        require(
            len(set(requested_profiles)) == len(requested_profiles), "duplicate requested profile"
        )
        for case in chosen:
            m = cases[case]
            profiles = requested_profiles or m["profiles"]
            require(all(p in m["profiles"] for p in profiles), "missing requested profile")
            for profile in profiles:
                witness = expected_witness(m, profile, b["sha"])
                require(
                    witness is None or b["tree"] != c["tree"],
                    "identical tested trees cannot claim a baseline-only correctness failure",
                )
                row = {
                    "case": case,
                    "profile": profile,
                    "baseline_expected_failure": witness,
                    "trials": [],
                }
                result["results"].append(row)
                stable = {}
                for phase, n in (("warmup", args.warmups), ("timed", args.reps)):
                    for pair in range(n):
                        order = (
                            ("baseline", "candidate")
                            if pair % 2 == 0
                            else ("candidate", "baseline")
                        )
                        got = {}
                        for side in order:
                            result["current_trial"] = {
                                "case": case,
                                "profile": profile,
                                "phase": phase,
                                "pair": pair,
                                "side": side,
                            }
                            r = trial(
                                runner,
                                root,
                                b if side == "baseline" else c,
                                case,
                                profile,
                                args.seed,
                                args.timeout,
                                witness if side == "baseline" else None,
                            )
                            r.update(side=side, phase=phase, pair=pair)
                            trial_bytes += len(canon(r).encode())
                            require(
                                trial_bytes <= MAX_TRIAL_EVIDENCE,
                                "trial evidence exceeds total budget",
                            )
                            row["trials"].append(r)
                            key = canon(r["observables"])
                            require(
                                stable.setdefault(side, key) == key,
                                f"{side} consumer output drifted across repetitions",
                            )
                            got[side] = key
                        require(
                            witness is not None or got["baseline"] == got["candidate"],
                            "consumer observables differ across baseline and candidate",
                        )
                row["summary"] = summary(row["trials"])
                if witness is not None:
                    # Broken output is not a comparable performance baseline.
                    row["summary"]["paired_baseline_over_candidate"] = None
                    row["summary"]["timing_policy"] = (
                        "correctness-only: unequal useful output, no speedup claim"
                    )
                count += 1
        require(count > 0 and fingerprint(runner.parent) == fp, "missing cases or changed harness")
        require(
            snapshot(args.baseline, b["sha"]) == b and snapshot(args.candidate, c["sha"]) == c,
            "source changed while running",
        )
    result.pop("current_trial", None)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("baseline", "candidate", "out"):
        p.add_argument(f"--{flag}", type=Path, required=True)
    for flag, default in (("reps", 7), ("warmups", 1), ("seed", 42), ("timeout", 120)):
        p.add_argument(f"--{flag}", type=int, default=default)
    p.add_argument("--case", action="append")
    p.add_argument("--profile", action="append")
    for flag in ("expected-head", "expected-base", "pr-head", "pr-base", "expected-merge-base"):
        p.add_argument(f"--{flag}")
    return p


def main(argv=None, *, runner=None):
    args = parser().parse_args(argv)
    runner = Path(runner or HERE / "case_runner.py").resolve()
    result = {
        "schema_version": 1,
        "status": "failed",
        "errors": [],
        "results": [],
        "provenance": {},
        "config": {
            "reps": args.reps,
            "warmups": args.warmups,
            "seed": args.seed,
            "timeout": args.timeout,
        },
        "started_at": datetime.now(UTC).isoformat(),
    }
    # Exclusive creation: never mistake an earlier run's JSON for fresh evidence.
    if any(args.out.resolve().is_relative_to(p.resolve()) for p in (args.baseline, args.candidate)):
        print("output cannot be in a source checkout", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        out = args.out.open("x", encoding="utf-8")
    except FileExistsError:
        print("output already exists; refusing stale evidence", file=sys.stderr)
        return 2
    with out:
        try:
            compare(args, result, runner)
            result["status"] = "passed"
        except (
            Invalid,
            ValueError,
            OSError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as err:
            result["errors"].append(f"{type(err).__name__}: {str(err)[:500]}")
            if hasattr(err, "failure_evidence"):
                result["failure_evidence"] = err.failure_evidence
        result["finished_at"] = datetime.now(UTC).isoformat()
        json.dump(
            result, out, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        )
        out.write("\n")
    if result["status"] != "passed":
        print("; ".join(result["errors"]), file=sys.stderr)
        return 1
    print(f"PASS: {len(result['results'])} case/profile pairs; evidence: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
