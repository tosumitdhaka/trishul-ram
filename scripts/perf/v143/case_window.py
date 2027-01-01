"""A1148 WINDOW: retained bytes, independent physical consumer and matched costs.

A successful witness is assurance about the bounded fresh, one-file local path,
not a promise about mixed writers, migration, arbitrary input, or throughput.
"""

import copy
import json
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

from guard import PIN, TREE, git
from window_probe import A, B, T, canonical, events, need, pipe, sha

HERE = Path(__file__).resolve().parent
SEEDS = (42, 143, 1143)
PAIRS = 8  # Four AB and four BA for every seed and comparison, after warmup.
LIMIT = 1.05
TESTS = {
    "test_window_aggregate_structured": 47,
    "test_rest_local_part_identity": 58,
    "test_controller_lifecycle": 12,
    "test_controller_worker_w12": 10,
    "test_executor_stateful_w11": 16,
    "test_transform_perf_parity": 9,
    "test_transform_state": 24,
    "test_v111_release_gate_hardening": 17,
    "test_window_aggregate": 34,
    "test_window_aggregate_ordering": 14,
}


def put(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, indent=2, ensure_ascii=True, allow_nan=False)
        f.write("\n")


def source(p):
    need(
        Path(git(p, "rev-parse", "--show-toplevel")).resolve() == p.resolve(),
        "source checkout",
    )
    return [git(p, "rev-parse", "HEAD"), git(p, "rev-parse", "HEAD^{tree}")]


def env(src, work):
    # Never import the globally installed pinned package in place of the assigned arm.
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(work),
        "TMPDIR": str(work),
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONHASHSEED": "0",
        "PYTHONPATH": str(src),
    }


def child(src, work, args, *, allowed=0):
    cmd = [
        sys.executable,
        "-B",
        "-s",
        str(HERE / "window_probe.py"),
        str(src),
        *map(str, args),
    ]
    p = subprocess.run(
        cmd, cwd=work, env=env(src, work), capture_output=True, text=True, timeout=90
    )
    need(
        p.returncode == allowed,
        f"{args!r} unexpected exit {p.returncode}: {p.stdout[-1500:]} {p.stderr[-4000:]}",
    )
    return p


def stream(name, src, work, args, raw, *, allowed=0):
    p = child(src, work, args, allowed=allowed)
    (raw / f"{name}.log").write_text(p.stdout + "\n" + p.stderr, encoding="utf-8")
    return p


def setup(folder, v2):
    (folder / "in").mkdir(parents=True)
    (folder / "out").mkdir()
    cfg = pipe(folder, v2)
    # JSON is a strict YAML subset. Preserve operation order, including SQLite state blob order.
    (folder / "pipe.yaml").write_text(json.dumps(cfg, indent=2) + "\n")
    return cfg


def files(path):
    need(
        all(f.is_file() and not f.is_symlink() for f in path.iterdir()),
        "unexpected subdir/alias in output",
    )
    return {f.name: f.read_bytes() for f in sorted(path.iterdir())}


def disk(rows_by_file):
    out = []
    for filename, data in rows_by_file.items():
        need(
            filename.endswith(".json") and isinstance(r := json.loads(data), list) and r,
            "bad/empty physical output",
        )
        out.extend(r)
    return out


def raw_row(folder):
    uri = (folder / "state.db").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM transform_state ORDER BY pipeline_name").fetchall()
    need(
        len(rows) == 1 and rows[0]["pipeline_name"] == "wa-witness",
        "unexpected persisted row set",
    )
    return dict(rows[0])


def expected_row(index, g, values, first, last, complete=True):
    def stamp(i):
        return datetime.fromtimestamp(T + i, UTC).isoformat().replace("+00:00", "Z")

    return dict(
        a=g[0],
        b=g[1],
        rows=len(values),
        total=float(sum(values)),
        first=first,
        last=last,
        sample_count=len(values),
        window_start=stamp(index * 60),
        window_end=stamp((index + 1) * 60),
        window_complete=complete,
    )


def expected(v2):
    if not v2:
        return [
            expected_row(0, A, [11, 21], 11, 21),
            expected_row(1, B, [22, 12], 22, 12),
        ]
    return [
        expected_row(0, B, [21], 21, 21),
        expected_row(0, A, [11], 11, 11),
        expected_row(1, B, [22], 22, 22),
        expected_row(1, A, [12], 12, 12),
    ]


def consume(actual, want):
    need(
        canonical(actual) == canonical(want),
        f"physical consumer mismatch: {actual!r} vs {want!r}",
    )


def witness(label, src, work, raw, v2):
    w = work / label
    ev = raw / label
    ev.mkdir()
    setup(w, v2)
    event, clock = events()
    collected = []
    pids = set()
    before_files = {}
    prior_stats = {}
    revisions = []
    prior_row = None
    sizes = []
    for stage, batch in enumerate((event, clock, [], []), 1):
        input_bytes = canonical(batch)
        (w / "in/events.json").write_bytes(input_bytes)
        line = stream(f"tick-{stage}", src, w, ["tick", w, stage], ev)
        res = json.loads(line.stdout.strip().splitlines()[-1])
        want = [
            [],
            expected(v2),
            [expected_row(4, ("tick", "advance"), [100], 100, 100, False)],
            [],
        ][stage - 1]
        need(
            res["status"] == "success"
            and res["error"] is None
            and res["records_out"] == len(want)
            and res["records_in"] == [4, 1, 1, 0][stage - 1]
            and res["pid"] not in pids,
            "bad fresh-process result",
        )
        pids.add(res["pid"])
        need(files(w / "in") == {"events.json": input_bytes}, "source modified")
        now_files = files(w / "out")
        need(
            all(now_files.get(k) == b for k, b in before_files.items()),
            "published sibling rewritten",
        )
        stamps = {f.name: (f.stat().st_ino, f.stat().st_mtime_ns) for f in (w / "out").iterdir()}
        need(
            all(stamps.get(k) == old for k, old in prior_stats.items()),
            "previously published file replaced/touched",
        )
        prior_stats = stamps
        added = {k: b for k, b in now_files.items() if k not in before_files}
        need(len(added) == int(bool(want)), "extra/absent physical file")
        for filename, payload in added.items():
            (ev / f"{stage}-actual-{filename}").write_bytes(payload)
        consume(disk(added), want)
        meta = raw_row(w)
        blob = meta["state_json"].encode("utf-8")
        sizes.append(len(blob))
        (ev / f"state-{stage}.json").write_bytes(blob)
        put(
            ev / f"row-{stage}.json",
            {k: v for k, v in meta.items() if k != "state_json"} | {"state_sha256": sha(blob)},
        )
        st = json.loads(blob)
        need(set(st) == {"window_aggregate:0"}, "unexpected sibling state")
        st = st["window_aggregate:0"]
        need(
            ("group_key_version" in st) == v2 and (not v2 or st["group_key_version"] == 2),
            "wrong key format",
        )
        groups, cells = len(st["windows"]), sum(map(len, st["windows"].values()))
        need(
            (groups, cells) == ([(2, 4) if v2 else (1, 2), (1, 1), (0, 0), (0, 0)][stage - 1]),
            "unexpected persisted groups/cells",
        )
        need(
            meta["revision"] == 0
            and meta["generation"] is None
            and meta["updated_by"] == f"stage{min(stage, 3)}"
            and meta["config_sha256"] == sha((w / "pipe.yaml").read_bytes()),
            "row changed owner/revision/config",
        )
        if stage == 4:
            need(meta == prior_row, "empty repeated flush advanced or rewrote state")
        prior_row = meta
        revisions.append(meta["revision"])
        before_files = now_files
        collected.append(sha(blob))

    cli = w / "cli"
    setup(cli, v2)
    (cli / "in/events.json").write_bytes(canonical(event + clock))
    stream("tram-run", src, cli, ["cli", "run", cli / "pipe.yaml"], ev)
    payloads = files(cli / "out")
    need(
        len(payloads) == 1 and files(cli / "in") == {"events.json": canonical(event + clock)},
        "CLI file/source counts",
    )
    consume(disk(payloads), expected(v2))
    (ev / "cli-output.json").write_bytes(next(iter(payloads.values())))
    if not v2:
        cfg = pipe(cli, True)
        bad = cli / "explicit.yaml"
        bad.write_bytes(canonical(cfg))
        p = stream(
            "old-reader-refusal",
            src,
            cli,
            ["cli", "validate", "--json", bad],
            ev,
            allowed=1,
        )
        j = json.loads(p.stdout)
        need(
            j["valid"] is False
            and any("group_key_format" in s and "extra_forbidden" in s for s in j["errors"]),
            "wrong old reader refusal",
        )
        need(files(cli / "out") == payloads, "validation modified output")
    cal = json.loads(stream("calendar", src, w, ["calendar", "v2" if v2 else "legacy"], ev).stdout)
    return dict(
        state_sha256=collected,
        state_bytes=sizes,
        revision=revisions,
        completed=expected(v2),
        partial_count=1,
        repeat_count=0,
        fixture_sha256=sha(canonical([event, clock, [], []])),
        cli_sha256=sha(next(iter(payloads.values()))),
        dst_and_missing_null=cal,
    )


def legacy_injection(src, anchor_result, work, raw):
    w = work / "old-persisted-into-v2"
    setup(w, True)
    (w / "in/events.json").write_bytes(canonical(events()[0]))
    need(
        json.loads(stream("init", src, w, ["tick", w, 1], raw).stdout)["status"] == "success",
        "negative setup",
    )
    old_blob = (raw / "anchor/state-1.json").read_bytes()
    need(sha(old_blob) == anchor_result["state_sha256"][0], "stale legacy blob")
    with sqlite3.connect(w / "state.db") as db:
        db.execute(
            "UPDATE transform_state SET state_json=? WHERE pipeline_name='wa-witness'",
            (old_blob.decode(),),
        )
    before = raw_row(w)
    (w / "in/events.json").write_bytes(canonical(events()[1]))
    res = json.loads(stream("refuse-real-legacy-state", src, w, ["tick", w, 2], raw).stdout)
    need(
        res["status"] == "failed"
        and res["error"]
        and res["records_out"] == 0
        and raw_row(w) == before
        and not files(w / "out")
        and files(w / "in") == {"events.json": canonical(events()[1])},
        "real ambiguous legacy state not refused unchanged",
    )
    return dict(
        legacy_state_sha256=sha(old_blob),
        status=res["status"],
        error=res["error"],
        preserved_revision=before["revision"],
    )


def bad_tail(src, work, raw, reason):
    """An earlier record would emit; the *last* record is invalid. Observe actual disk/DB."""
    w = work / reason
    ev = raw / reason
    ev.mkdir()
    cfg = setup(w, True)

    def r(group, offset, v):
        return {"a": group[0], "b": group[1], "t": T + offset, "v": v}

    if reason == "overflow":
        cfg["pipeline"]["transforms"][0]["operations"] = {"total": "sum:v"}
        (w / "pipe.yaml").write_text(json.dumps(cfg, indent=2) + "\n")
        initial = [r(("early", "window"), 1, 3), r(A, 61, 1e308)]
        bad = [r(("advance", "clock"), 181, 7), r(A, 62, 1e308)]
        expected_marker = "overflowed"
    else:
        initial = events()[0]
        bad = [*events()[1], {"a": "bad", "b": "last", "v": 42}]
        expected_marker = "timestamp"
    (w / "in/events.json").write_bytes(canonical(initial))
    init = json.loads(stream("init", src, w, ["tick", w, 1], ev).stdout)
    need(
        init["status"] == "success" and init["records_out"] == 0 and not files(w / "out"),
        "initial state fixture",
    )
    begin = raw_row(w)
    raw_before = begin["state_json"].encode()
    (ev / "state-before.json").write_bytes(raw_before)
    content = canonical(bad)
    (w / "in/events.json").write_bytes(content)
    (ev / "input-bad.json").write_bytes(content)
    failed = json.loads(stream("bad-final-record", src, w, ["tick", w, 3], ev).stdout)
    end = raw_row(w)
    (ev / "state-after.json").write_bytes(end["state_json"].encode())
    need(
        failed["status"] == "failed"
        and expected_marker in str(failed["error"]).lower()
        and not files(w / "out")
        and end == begin
        and files(w / "in") == {"events.json": content},
        "bad tail emitted or altered persisted state",
    )
    (w / "in/events.json").write_bytes(canonical(events()[1]))
    ok = json.loads(stream("reopen-recovery", src, w, ["tick", w, 3], ev).stdout)
    need(ok["status"] == "success", "failed state unrecoverable")
    found = disk(files(w / "out"))
    if reason == "overflow":
        groups = {
            (x["a"], x["b"]): (x["total"], x["sample_count"], x["window_complete"]) for x in found
        }
        need(
            len(found) == 3
            and groups
            == {
                ("early", "window"): (3, 1, True),
                A: (1e308, 1, True),
                ("tick", "advance"): (100, 1, False),
            },
            "overflow recovery wrong",
        )
    else:
        done = [x for x in found if x["window_complete"]]
        consume(done, expected(True))
        consume(
            [x for x in found if not x["window_complete"]],
            [expected_row(4, ("tick", "advance"), [100], 100, 100, False)],
        )
    return dict(
        failure=failed,
        prior_state_sha256=sha(raw_before),
        revision_before_after=begin["revision"],
        bad_file_sha256=sha(content),
        files_after_failure=[],
        recovered_rows=len(found),
    )


def scope_refusals(src, work, raw):
    w = work / "scope"
    cfg = setup(w, True)
    variants = {
        "glob": ("source", "file_pattern", "*.json"),
        "delete": ("source", "delete_after_read", True),
        "move": ("source", "move_after_read", str(w / "moved")),
        "checkpoint": ("source", "skip_processed", True),
        "mmap": ("source", "mmap_chunk_bytes", 42),
        "mixed": ("pipeline", "sinks", [cfg["pipeline"]["sinks"][0]] * 2),
        # Validate only; these harmless loopback URLs are never contacted.
        "remote-adapter-source": (
            "pipeline",
            "source",
            {"type": "rest", "url": "http://127.0.0.1:1/unused"},
        ),
        "remote-adapter-sink": (
            "pipeline",
            "sinks",
            [{"type": "rest", "url": "http://127.0.0.1:1/unused"}],
        ),
        "distributed": ("pipeline", "workers", {"count": "all"}),
        "escaped": ("sink", "filename_template", "{{run_id}}_{{part}}.json"),
    }
    for label, (k, key, value) in variants.items():
        local = copy.deepcopy(cfg)
        root = local["pipeline"]
        target = root if k == "pipeline" else root["sinks"][0] if k == "sink" else root[k]
        target[key] = value
        config = w / f"{label}.yaml"
        config.write_bytes(canonical(local))
        p = stream(
            f"refuse-{label}",
            src,
            w,
            ["cli", "validate", "--json", config],
            raw,
            allowed=1,
        )
        j = json.loads(p.stdout)
        need(
            j["valid"] is False and any("structured_v2" in s for s in j["errors"]),
            f"wrong scope error {label}",
        )
    need(
        not files(w / "out") and not files(w / "in") and not (w / "moved").exists(),
        "scope validation I/O",
    )
    return sorted(variants)


def focused(src, work, raw):
    xml = raw / "tests.xml"
    files_ = [str(src / "tests/unit" / (k + ".py")) for k in TESTS]
    args = [
        sys.executable,
        "-B",
        "-s",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        *files_,
        "--rootdir",
        str(src),
        "--basetemp",
        str(work / "pytest"),
        "--junitxml",
        str(xml),
    ]
    with (raw / "pytest.log").open("x") as log:
        res = subprocess.run(
            args,
            cwd=work,
            env=env(src, work),
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=300,
        )
    need(
        res.returncode == 0,
        "required pytest failed; see window/tests.xml and pytest.log",
    )
    counts = {k: 0 for k in TESTS}
    seen = set()
    for case in ElementTree.parse(xml).iter("testcase"):
        name = case.attrib["name"]
        cls = case.attrib["classname"]
        which = [k for k in TESTS if k in cls.split(".")]
        need(
            len(which) == 1
            and (cls, name) not in seen
            and not any(case.find(x) is not None for x in ("failure", "error", "skipped")),
            "skipped, duplicate, unregistered or failed case",
        )
        seen.add((cls, name))
        counts[which[0]] += 1
    need(
        all(counts[k] >= n for k, n in TESTS.items()),
        f"required modules missing cases: {counts}",
    )
    return counts


def stats(xs):
    m = statistics.median(xs)
    return {
        "median": m,
        "MAD": statistics.median(abs(x - m) for x in xs),
        "min": min(xs),
        "max": max(xs),
    }


def compare_pair(left, right, v2):
    for label in ("seed", "fixture_sha256", "groups", "rows", "ordered_output_sha256"):
        need(left[label] == right[label], "unequal successful work: " + label)
    need((left["rows"], left["groups"]) == (10000, 1300), "benchmark size")
    if not v2:
        need(
            (left["state_bytes"], left["state_sha256"])
            == (right["state_bytes"], right["state_sha256"]),
            "ordinary persisted state parity",
        )
    else:
        need(
            left["state_sha256"] != right["state_sha256"],
            "structured persistence not exercised",
        )


def study(src_a, src_b, work, raw, seed, mode, attempt):
    warmups = []
    pairs = []
    # Identical order for any one permitted repeat. Seed 143 starts BA.
    first_left = seed != 143

    def once(arm):
        source_, fmt = (src_a, "legacy") if arm == "A" else (src_b, mode)
        res = json.loads(child(source_, work, ["bench", fmt, seed]).stdout)
        need(res["seed"] == seed and res["mode"] == fmt, "wrong arm/seed")
        return res

    for arm in ("A", "B"):
        warmups.append(once(arm))
    compare_pair(*warmups, v2=mode == "v2")
    name = f"{mode}-{seed}-{attempt}"
    with (raw / (name + ".jsonl")).open("x") as f:
        f.write(json.dumps({"warmups": warmups}) + "\n")
        f.flush()
        for i in range(PAIRS):
            order = ["A", "B"] if (i % 2 == 0) == first_left else ["B", "A"]
            runs = {s: once(s) for s in order}
            compare_pair(runs["A"], runs["B"], mode == "v2")
            for j, arm in enumerate(("A", "B")):
                for key in (
                    "fixture_sha256",
                    "ordered_output_sha256",
                    "state_sha256",
                    "state_bytes",
                ):
                    need(runs[arm][key] == warmups[j][key], "repetition drift: " + key)
            pairs.append(runs)
            f.write(json.dumps(dict(index=i, order=order, runs=runs)) + "\n")
            f.flush()
    summaries = {}
    for stage in ("apply", "serialize", "hydrate", "watermark", "whole"):
        for unit in ("cpu_ns", "wall_ns"):
            a = [p["A"]["timing"][stage][unit] for p in pairs]
            b = [p["B"]["timing"][stage][unit] for p in pairs]
            need(min(a + b) > 0, "timer resolution")
            summaries[stage + "/" + unit] = {
                "baseline": stats(a),
                "candidate": stats(b),
                "paired_B_over_A": stats([n / d for n, d in zip(b, a, strict=True)]),
            }
    memory = {
        k: {arm: stats([p[arm][k] for p in pairs]) for arm in ("A", "B")}
        for k in ("process_peak_rss_kib", "end_rss_kib", "end_pss_kib", "state_bytes")
    }
    return dict(
        summary=summaries,
        memory=memory,
        raw=name + ".jsonl",
        pairs=PAIRS,
        trigger_metrics=[k for k, g in summaries.items() if g["paired_B_over_A"]["median"] > LIMIT],
        ordered_output_sha256=warmups[0]["ordered_output_sha256"],
        fixture_sha256=warmups[0]["fixture_sha256"],
    )


def run(
    baseline: Path,
    candidate: Path,
    anchor: Path,
    evidence: Path,
    workroot: Path,
    context: dict,
) -> None:
    src = {
        "baseline": source(baseline),
        "candidate": source(candidate),
        "anchor": source(anchor),
    }
    need(
        src["baseline"] == [context["baseline"], context["baseline_tree"]]
        and src["candidate"] == [context["merge"], context["candidate_tree"]]
        and src["anchor"] == [PIN, TREE],
        "stale WINDOW source",
    )
    need(
        context["mode"] in ("parent", "child") and "WINDOW" in context["active_adapters"],
        "unadmitted WINDOW context",
    )
    need(
        context["mode"] != "child"
        or (context["registered_work"] == ["WINDOW"] and context["base"] == context["baseline"]),
        "child must measure immediate parent",
    )
    need(
        context["mode"] != "parent" or src["baseline"] == src["anchor"],
        "parent must measure tag",
    )
    w = workroot / "window-work"
    w.mkdir()
    raw = evidence / "window"
    raw.mkdir()
    put(
        raw / "provenance.json",
        {
            "source": src,
            "context": context,
            "python": sys.version,
            "host": platform.platform(),
            "harness_sha256": {
                p.name: sha(p.read_bytes())
                for p in (
                    HERE / "window_probe.py",
                    HERE / "case_window.py",
                    HERE / "test_window_adapter.py",
                )
            },
        },
    )
    with (raw / "oracle-controls.log").open("x") as log:
        p = subprocess.run(
            [sys.executable, "-s", "-B", str(HERE / "test_window_adapter.py"), "-v"],
            cwd=w,
            env=env(candidate, w),
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
    need(p.returncode == 0, "WINDOW oracle failure controls")
    checkpoint = {}
    for name, root, v2 in (
        ("anchor", anchor, False),
        ("baseline", baseline, False),
        ("candidate", candidate, True),
    ):
        checkpoint[name] = witness(name, root, w, raw, v2)
        put(raw / (name + "-physical.json"), checkpoint[name])
    need(
        checkpoint["anchor"] == checkpoint["baseline"],
        "tag/immediate-parent legacy witness diverged",
    )
    need(
        checkpoint["candidate"]["dst_and_missing_null"]
        == checkpoint["anchor"]["dst_and_missing_null"],
        "DST/null changed",
    )
    refusal = legacy_injection(candidate, checkpoint["anchor"], w, raw)
    tails = {why: bad_tail(candidate, w, raw, why) for why in ("overflow", "bad-timestamp")}
    scopes = scope_refusals(candidate, w, raw)
    tests = focused(candidate, w, raw)
    estimates = {}
    for seed in SEEDS:
        ordinary = study(baseline, candidate, w, raw, seed, "legacy", 1)
        repeat = (
            study(baseline, candidate, w, raw, seed, "legacy", 2)
            if ordinary["trigger_metrics"]
            else None
        )
        cost = study(baseline, candidate, w, raw, seed, "v2", 1)
        estimates[str(seed)] = dict(
            default=ordinary,
            default_repeat=repeat,
            explicit_v2_cost=cost,
            repeated_default_adverses=sorted(
                set(ordinary["trigger_metrics"]) & set(repeat["trigger_metrics"])
            )
            if repeat
            else [],
        )
        put(raw / (f"estimates-{seed}.json"), estimates[str(seed)])
    hashes = {str(p.relative_to(raw)): sha(p.read_bytes()) for p in raw.rglob("*") if p.is_file()}
    put(
        evidence / "window-complete.json",
        dict(
            status="bounded-local-correctness-and-trials-complete-not-release-acceptance",
            sources=src,
            tests=tests,
            test_file_sha256={
                k: sha((candidate / "tests/unit" / (k + ".py")).read_bytes()) for k in TESTS
            },
            physical=checkpoint,
            scope=scopes,
            legacy_injection=refusal,
            rejected_file_and_recovery=tails,
            benchmark=estimates,
            raw_sha256=hashes,
            seeds=SEEDS,
            pairs_per_seed=PAIRS,
            one_warmup_per_arm=True,
            policy="Default equivalent-work controls: one exact repeat if any paired phase/whole median B/A > 1.05; retain all sets and require human/critic assessment, not automatic acceptance. No repeat or speed claim for explicit-v2 cost.",
            limits="Real CLI and SQLite checks are untimed. Timings cover only synthetic transform apply/serialize/hydrate/watermark, no startup or storage I/O. Memory is own-process Linux ru_maxrss plus endpoint RSS/PSS, not process-tree bounds. No ratio on wrong legacy output; no automatic data migration, mixed writers, distributed or remote validation. This does not fix the default legacy encoding.",
        ),
    )
