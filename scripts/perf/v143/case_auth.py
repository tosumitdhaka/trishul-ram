"""A0134: strict correctness + paired real manager API measurements; AUTH job only."""

import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from auth_trial import cases, insist, pg_url

ROOT = Path(__file__).resolve().parent
PIN = "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2"
TREE = "849492937dd803f6e5e68cd9fb0162ea07f542b2"
FOCUSED = "tests/unit/test_run_history_scoped_page.py"
BLOCKS = 8  # AB, BA repeated four times; 48 observations/arm/case/backend.
REPS = 6
BACKENDS = ("sqlite", "postgresql")
REVIEW_THRESHOLD = 1.05
MAX_SECONDS = 25 * 60


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def refs(root):
    insist(
        not git(root, "status", "--porcelain", "--untracked-files=all"),
        "dirty AUTH comparison source",
    )
    return [git(root, "rev-parse", k) for k in ("HEAD", "HEAD^{tree}")]


def put(path, obj):
    with path.open("x") as f:
        json.dump(obj, f, indent=2, sort_keys=True)


def environment(home):
    # Do not inherit stored app configuration, credentials, proxies or alternate Python imports.
    home.mkdir()
    return {
        "PATH": os.environ["PATH"],
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "143",
        "TRAM_AUTH_HISTORY_TEST_PG_URL": pg_url().render_as_string(hide_password=False),
    }


def run_checked(argv, cwd, env, log, timeout):
    # Only controlled fixture data can enter child console output; never preserve credentials/headers.
    def save(text):
        log.write_text(
            text.replace(env["TRAM_AUTH_HISTORY_TEST_PG_URL"], "<disposable-postgresql>")
        )

    try:
        p = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:

        def partial(x):
            return x.decode(errors="replace") if isinstance(x, bytes) else x or ""

        save(partial(exc.stdout) + partial(exc.stderr) + "\nAUTH evidence timeout; no retry.\n")
        raise RuntimeError(f"AUTH timed out; see {log.name}") from None
    save(p.stdout + p.stderr)
    insist(p.returncode == 0, f"AUTH subprocess exited {p.returncode}; see {log.name}")


def expected_tests():
    return {
        f"{prefix}[{backend}-{ident}]"
        for backend in BACKENDS
        for prefix, params in [
            ("test_old_scoped_rows_page_count_and_csv", ("bounded-name-filter", "streamed-scope")),
            ("test_queue_cutoff_precision_and_ties", ("finite-scope", "streamed-scope")),
        ]
        for ident in params
    }


def checked_junit(file):
    ts = list(ET.parse(file).iter("testcase"))
    names = [el.attrib["name"] for el in ts]
    insist(
        len(names) == len(set(names)) == 8 and set(names) == expected_tests(),
        "expected four real PostgreSQL and four SQLite tests; none missing/added/duplicated",
    )
    insist(not any(list(el) for el in ts), "skipped, error, failed, or unexpected JUnit entries")
    return sorted(names)


def focused(candidate, evidence, tmp, budget):
    env = environment(tmp / "home-tests")
    insist((candidate / FOCUSED).is_file(), "focused test module missing")
    file = evidence / "auth-focused.xml"
    # Verify modules and invoke actual pytest in the very same interpreter.
    code = (
        "import sys; sys.path[:0]=sys.argv[1:3]; from pathlib import Path; "
        "from auth_trial import verify_modules; verify_modules(Path(sys.argv[1])); "
        "import pytest; raise SystemExit(pytest.main(sys.argv[3:]))"
    )
    run_checked(
        [
            sys.executable,
            "-c",
            code,
            str(candidate),
            str(ROOT),
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "log_cli=false",
            "--basetemp",
            str(tmp / "pytest-tmp"),
            "--junitxml",
            str(file),
            FOCUSED,
        ],
        candidate,
        env,
        evidence / "auth-focused.log",
        budget(240),
    )
    return checked_junit(file)


def statistics_for(samples):
    n = len(samples)
    insist(n == BLOCKS * REPS and all(type(x) is int and x > 0 for x in samples), "missing timings")
    med = statistics.median(samples)
    return {
        "n": n,
        "p50_ns": med,
        "mad_ns": statistics.median(abs(x - med) for x in samples),
        "p95_ns_nearest_rank": sorted(samples)[math.ceil(0.95 * n) - 1],
    }


def analyze(raw, backends=BACKENDS):
    axes = {"A", "B"}
    report = {}
    labels = {**cases("terminal"), **cases("queue")}
    insist(
        backends == tuple(b for b in BACKENDS if b in backends) and backends,
        "invalid study backends",
    )
    insist(len(raw) == len(backends) * 2 * BLOCKS, "incomplete raw AUTH run")
    for backend in backends:
        arm = {}
        for side in sorted(axes):
            runs = [x for x in raw if x["side"] == side and x["backend"]["backend"] == backend]
            runs.sort(key=lambda x: x["block"])
            insist([x["block"] for x in runs] == list(range(BLOCKS)), "incomplete blocks")
            insist(all(set(x["cases"]) == set(labels) for x in runs), "missing/extra cases")
            arm[side] = runs
        fixture = arm["A"][0]["fixtures"]
        insist(
            set(fixture) == {"terminal", "queue"}
            and all(r["fixtures"] == fixture for runs in arm.values() for r in runs),
            "pair fixture drift",
        )
        table = {}
        for label, (_, _, _, expected) in labels.items():
            result = {}
            paired = {}
            for side in sorted(axes):
                local = [r["cases"][label] for r in arm[side]]
                observed = (
                    []
                    if side == "A" and label.startswith(("sparse_page", "sparse_csv"))
                    else expected
                )
                insist(
                    all(
                        x["actual"] == observed
                        and x["expect"] == expected
                        and len(x["samples_ns"]) == REPS
                        and x["probe"]["history_statements"] > 0
                        for x in local
                    ),
                    f"wrong or missing independent consumer: {side}/{label}",
                )
                medians = [statistics.median(x["samples_ns"]) for x in local]
                result[side] = {
                    **statistics_for([t for x in local for t in x["samples_ns"]]),
                    "block_p50_ns": medians,
                    "sql_statements_mean_untimed_probe": statistics.mean(
                        x["probe"]["statements"] for x in local
                    ),
                    "history_statements_mean_untimed_probe": statistics.mean(
                        x["probe"]["history_statements"] for x in local
                    ),
                    "sql_execute_p50_ns_untimed_probe": statistics.median(
                        x["probe"]["execute_ns"] for x in local
                    ),
                }
                paired[side] = medians
            if observed_equal := (arm["A"][0]["cases"][label]["actual"] == expected):
                ratio = statistics.median(
                    b / a for a, b in zip(paired["A"], paired["B"], strict=True)
                )
                result.update(
                    paired_median_B_over_A=ratio,
                    slower_blocks=sum(b > a for a, b in zip(paired["A"], paired["B"], strict=True)),
                    review_signal="repeat-identical-study"
                    if ratio > REVIEW_THRESHOLD
                    else "no-median-threshold-trigger",
                )
            else:
                result.update(
                    paired_median_B_over_A=None,
                    review_signal="incorrect-to-correct; no speed comparison",
                )
            result["equal_consumer_work"] = observed_equal
            table[label] = result
        report[backend] = table
    return report


def requested_repeats(first):
    """Predeclare a single repeat of the entire mixture for affected backends."""
    insist(set(first) == set(BACKENDS), "initial study must cover both backends")
    return {
        backend: sorted(
            label
            for label, row in first[backend].items()
            if row["equal_consumer_work"] and row["paired_median_B_over_A"] > REVIEW_THRESHOLD
        )
        for backend in BACKENDS
        if any(
            row["equal_consumer_work"] and row["paired_median_B_over_A"] > REVIEW_THRESHOLD
            for row in first[backend].values()
        )
    }


def repeat_disposition(first, repeated):
    """Keep both studies independent. Never choose the better ratio or pool them."""
    triggers = requested_repeats(first)
    insist(set(repeated) == set(triggers), "missing or unexpected repeat backend")
    all_rows = {}
    for backend in triggers:
        insist(set(first[backend]) == set(repeated[backend]), "repeat profile drift")
        rows = {}
        for label, initial in first[backend].items():
            again = repeated[backend][label]
            a, b = initial["paired_median_B_over_A"], again["paired_median_B_over_A"]
            insist(
                initial["equal_consumer_work"] == again["equal_consumer_work"],
                "repeat work mismatch",
            )
            if not initial["equal_consumer_work"]:
                status = "incorrect-to-correct; no speed comparison"
            elif a > REVIEW_THRESHOLD and b > REVIEW_THRESHOLD:
                status = "persistent-adverse-review-required"
            elif a > REVIEW_THRESHOLD:
                status = "initial-trigger-not-reproduced; review both sets"
            elif b > REVIEW_THRESHOLD:
                status = "repeat-only-adverse-review-required"
            else:
                status = "neither-study-triggered"
            rows[label] = {
                "initial_paired_B_over_A": a,
                "repeat_paired_B_over_A": b,
                "status": status,
            }
        all_rows[backend] = rows
    return all_rows


def compare_trial_identity(receipt, baseline_receipts, expected):
    side = receipt["side"]
    insist(receipt["source"] == expected[side], "actual subprocess commit/tree mismatch")
    for previous in baseline_receipts:
        if previous["side"] == side:
            insist(previous["modules"] == receipt["modules"], "loaded source drift")
        if previous["backend"]["backend"] == receipt["backend"]["backend"]:
            insist(
                previous["backend"]["version"] == receipt["backend"]["version"],
                "database version changed",
            )
            insist(previous["fixtures"] == receipt["fixtures"], "fixture drift across studies")


def study(sources, expected, backends, evidence, tmp, prior, name, budget):
    raw = []
    rawpath = evidence / ("auth-raw.jsonl" if name == "initial" else "auth-repeat-raw.jsonl")
    with rawpath.open("x") as stream:
        for backend in backends:
            for block in range(BLOCKS):
                # Same AB/BA pairing, request ordering seed, and fixture; fresh processes
                # (and PG schemas) avoid sharing any per-arm mutated application state.
                for side in ("A", "B") if block % 2 == 0 else ("B", "A"):
                    label = f"{name}-{backend}-{block}-{side}"
                    outfile = tmp / f"{label}.json"
                    run_checked(
                        [
                            sys.executable,
                            str(ROOT / "auth_trial.py"),
                            str(sources[side]),
                            str(tmp / (label + "-work")),
                            str(outfile),
                            side,
                            backend,
                            str(block),
                            str(REPS),
                        ],
                        tmp,
                        environment(tmp / (label + "-home")),
                        evidence / f"auth-{label}.log",
                        budget(125),
                    )
                    r = json.loads(outfile.read_bytes())
                    insist(
                        (r["block"], r["side"], r["backend"]["backend"]) == (block, side, backend),
                        "mispaired AUTH subprocess",
                    )
                    compare_trial_identity(r, [*prior, *raw], expected)
                    r["study"] = name
                    raw.append(r)
                    stream.write(json.dumps(r, sort_keys=True) + "\n")
                    stream.flush()
    return raw, rawpath, analyze(raw, backends)


def run(
    baseline: Path, candidate: Path, anchor: Path, evidence: Path, workroot: Path, context: dict
) -> None:
    deadline = time.monotonic() + MAX_SECONDS

    def budget(cap):
        available = deadline - time.monotonic()
        insist(available > 0, "AUTH total study deadline exceeded; incomplete evidence")
        return min(available, cap)

    pg_url()  # No SQLite-only pass when missing/mismatched.
    sources = {"A": baseline.resolve(), "B": candidate.resolve()}
    anchor = anchor.resolve()
    expected = {
        "A": [context["baseline"], context["baseline_tree"]],
        "B": [context["merge"], context["candidate_tree"]],
    }

    def verify():
        insist(
            refs(anchor) == [PIN, TREE] and all(refs(p) == expected[k] for k, p in sources.items()),
            "wrong/dirty AUTH input commit or tree",
        )

    verify()
    # Bind the narrowly expected old-red allowance to released route implementation.
    path = "tram/api/routers/runs.py"
    insist(
        git(baseline, "rev-parse", "HEAD:" + path) == git(anchor, "rev-parse", "HEAD:" + path),
        "unknown baseline sparse behavior; do not silently waive a changed baseline",
    )
    tmp = workroot / "auth-work"
    tmp.mkdir()
    tags = (
        "mode",
        "base",
        "head",
        "merge",
        "pr",
        "run",
        "attempt",
        "baseline",
        "baseline_tree",
        "candidate_tree",
    )
    provenance = {k: context[k] for k in tags}
    put(
        evidence / "auth-design.json",
        {
            "provenance": provenance,
            "anchor": [PIN, TREE],
            "seed": 73,
            "blocks": BLOCKS,
            "reps": REPS,
            "warmups_per_block": 1,
            "backends": BACKENDS,
            "design": "Eight block-matched AB/BA; seeded workload order shared across arms; separate fresh datasets and processes",
            "latency": "full in-process authenticated ASGI request, actual database, consumer JSON/CSV decode; excludes setup and HTTP network",
            "probe": "separate unmeasured request per case; all SQL counts and driver execute time (not fetch/decode)",
            "signal": "Equivalent output paired p50 B/A >1.05 triggers one and only one complete identical mixture study for each affected backend. Other profiles are repeated in that backend to preserve warmup/order, not to cherry-pick results.",
            "repeat_policy": "All results from both studies retained; report persistent, nonreproduced and repeat-only triggers without pooling or selecting the favorable result. No additional retries after failures.",
            "deadline_seconds": MAX_SECONDS,
            "tail": "48 observations (8 clusters of 6), nearest-rank empirical p95 only; not a throughput/SLO/p99 claim.",
            "risk": "Earlier SQLite observations included slower admin deep page/sparse count and variable queued latency. No waivers.",
        },
    )
    tests = focused(sources["B"], evidence, tmp, budget)
    raw, rawpath, first = study(sources, expected, BACKENDS, evidence, tmp, [], "initial", budget)
    initial_sha = hashlib.sha256(rawpath.read_bytes()).hexdigest()
    triggers = requested_repeats(first)
    repeat_backends = tuple(db for db in BACKENDS if db in triggers)
    # Freeze the selection BEFORE collecting any new timings.
    put(
        evidence / "auth-repeat-plan.json",
        {
            "raw_sha256": initial_sha,
            "triggered_profiles": triggers,
            "backends": repeat_backends,
            "max_studies_per_backend": 2,
            "same_blocks_and_seeds": True,
            "threshold": REVIEW_THRESHOLD,
        },
    )
    repeat_summary = {}
    repeat_sha = None
    repeat_count = 0
    if repeat_backends:
        verify()
        more, repeatpath, repeat_summary = study(
            sources, expected, repeat_backends, evidence, tmp, raw, "repeat", budget
        )
        repeat_sha = hashlib.sha256(repeatpath.read_bytes()).hexdigest()
        repeat_count = len(more)
    verdicts = repeat_disposition(first, repeat_summary)
    pending = [
        f"{db}/{label}"
        for db, rows in verdicts.items()
        for label, row in rows.items()
        if row["status"]
        in ("persistent-adverse-review-required", "repeat-only-adverse-review-required")
    ]
    verify()
    budget(1)
    put(
        evidence / "auth-report.json",
        {
            "provenance": provenance,
            "tested": tests,
            "summary": first,
            "raw_sha256": initial_sha,
            "repeat": {
                "triggered_profiles": triggers,
                "backends": repeat_backends,
                "summary": repeat_summary,
                "raw_sha256": repeat_sha,
                "arm_receipts": repeat_count,
                "disposition": verdicts,
                "pending_adverse_profiles": pending,
            },
            "performance_disposition": "review-required"
            if triggers
            else "no-initial-threshold-trigger",
            "scope": "Exact functional results + paired synthetic measurements. No blanket speed or integration approval; timing decisions require independent review.",
        },
    )
