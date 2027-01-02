"""Independently reconstruct all FRONTIER raw receipts and bounded repeat decisions."""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import struct
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need

PACKET = "FRONTIER"
MODULES = ("case_frontier.py", "frontier_probe.py", "frontier_gate.py", "test_frontier_adapter.py")
TESTS = {
    "test_kafka_frontier_autocommit": 12, "test_kafka_connectors": 128, "test_stream_microbatching": 49,
}
NODE_SHA256 = "a4b782de9389f2af6a73f34a3e17b9d5ae1f6bffe8477199500835defe8b5d46"
SOURCES = {
    "old": "3d20a8dac1091af35657533a6cfd46bd5df1f60f",
    "new": "a231afe01279670dbfa39a97bb5873bae206de88",
}
SOURCE_SHA256 = {
    "old": "f8f68587fc061fe0263e958c6448b4c6f1945fc7204f56490bf3d614bb0670d9",
    "new": "c3e870912e4e53f23526acf5c8d912bb9c0cf3ed6120c91ddbe3f979feda7393",
}
TEST_BLOBS = {
    "test_kafka_frontier_autocommit": "e8dba15ff988f4d6a2e27cb27ec9cdbedac8c983",
    "test_kafka_connectors": "d41eac73c0e2a1fa2cbfdf0cb4c1e7824c77a378",
    "test_stream_microbatching": "3a49013509b02d37ddc6c5c0878f01a5f1d4ef5d",
}
TEST_IDS = [2, 4, 8, 102, 104, 108, 20, 22, 24, 26, 28, 120, 122, 124, 126, 128]
SEEDS = (42, 143, 1143)
PAIRS_PER_SEED = 2
LIMIT = 1.05
PROFILES = tuple(
    (n, mode, density)
    for n in (1000, 10000, 100000)
    for mode in ("auto-managed", "auto-direct")
    for density in ("busy", "sparse")
) + tuple(
    (n, mode, density)
    for n, density in ((100000, "busy"), (10000, "sparse"))
    for mode in ("manual-managed", "manual-direct")
)
# Untimed 10k rows: all source modes × busy/sparse. This is not a timing profile.
WITNESSES = tuple(
    (10000, mode, density)
    for mode in ("auto-managed", "auto-direct", "manual-managed", "manual-direct")
    for density in ("busy", "sparse")
)
METRICS = ("elapsed_ns", "first_yield_p95_ns", "steady_p95_ns")
EXACT_COUNTERS = (
    "read_min_keys", "observed_entries", "tombstone_entries", "frontiers", "ooo", "pending",
)
HEX64 = re.compile(r"[a-f0-9]{64}")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read(root, name):
    p = root / name
    need(p.is_file() and not p.is_symlink(), "missing/symlink FRONTIER receipt " + name)
    return p.read_bytes()


def get(root, name):
    return json.loads(read(root, name))


def hashes(root):
    need(root.is_dir() and not root.is_symlink(), "missing FRONTIER raw root")
    all_paths = list(root.rglob("*"))
    need(not any(p.is_symlink() for p in all_paths), "raw receipt alias")
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in all_paths if p.is_file()}


def identity(root):
    need(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root.resolve(), "source root")
    need(not git(root, "status", "--porcelain", "--untracked-files=all"), "dirty source checkout")
    p = root / "tram/connectors/kafka/source.py"
    return {
        "commit": git(root, "rev-parse", "HEAD"),
        "tree": git(root, "rev-parse", "HEAD^{tree}"),
        "source_sha256": digest(p.read_bytes()), "source_blob": git(root, "hash-object", str(p)),
    }


def context_identity(context, sources, root):
    need(
        context["mode"] in ("parent", "child") and PACKET in context["active_adapters"],
        "unadmitted FRONTIER context",
    )
    need(set(sources) == {"baseline", "candidate", "anchor"}, "wrong source lanes")
    for side, commit, tree, version in (
        ("baseline", context["baseline"], context["baseline_tree"], "old"),
        ("candidate", context["merge"], context["candidate_tree"], "new"),
        ("anchor", PIN, TREE, "old"),
    ):
        s = sources[side]
        need(set(s) == {"commit", "tree", "source_sha256", "source_blob"}, "unknown source fields")
        need(
            s["commit"] == commit and s["tree"] == tree
            and s["source_sha256"] == SOURCE_SHA256[version] and s["source_blob"] == SOURCES[version],
            "source identity / approved product drift: " + side,
        )
    need(sources["candidate"] == identity(root), "candidate live source mismatch")
    if context["mode"] == "child":
        need(context["registered_work"] == [PACKET] and context["base"] == context["baseline"], "wrong child base")
    else:
        need(sources["baseline"] == sources["anchor"], "parent baseline must be release tag")
    files = context["harness_files_sha256"]
    for k in MODULES:
        need(files.get(k) == digest((root / "scripts/perf/v143" / k).read_bytes()), "harness identity " + k)


def test_census(blob, expected_hash=NODE_SHA256):
    cases = list(ET.fromstring(blob).iter("testcase"))
    seen = []
    counter = Counter()
    for case in cases:
        n, cls = case.attrib.get("name"), case.attrib.get("classname")
        matching = set(cls.split(".")) & TESTS.keys() if cls else set()
        need(
            n and cls and len(matching) == 1
            and not any(case.find(s) is not None for s in ("skipped", "failure", "error")),
            "wrong/missing/skipped/failed test",
        )
        seen.append((cls, n))
        counter[next(iter(matching))] += 1
    need(dict(counter) == TESTS and len(set(seen)) == len(seen) == 189, "incomplete/duplicate 189-case census")
    need(digest(json.dumps(sorted(seen), separators=(",", ":")).encode()) == expected_hash, "wrong exact test node IDs")
    return dict(counter)


def test_file_sha(root):
    out = {}
    for k, blob in TEST_BLOBS.items():
        p = root / "tests/unit" / (k + ".py")
        need(git(root, "hash-object", str(p)) == blob, "test product scope changed")
        out[k] = digest(p.read_bytes())
    return out


def profile_name(profile):
    return "-".join(map(str, profile))


def oracle(profile, seed):
    """Independent closed-form ordered fixture, exact SDK call/commit ledger, no probe import."""
    n, mode, density = profile
    step = 125 if density == "busy" else 5
    h = hashlib.sha256()
    ledger = []
    end_calls = (n // 4 + step - 1) // step
    if density == "sparse":
        idles = 1 + (end_calls - 1) // 5
    else:
        idles = 1
    for begin in range(0, n // 4, step):
        stop = min(begin + step, n // 4)
        live = [
            (p, index)
            for p in range(4)
            for index in range(begin, stop)
            if (index + p + seed) % 5 != 0
        ]
        for k, (p, index) in enumerate(live):
            o = 1000 + index + index // 17
            b = struct.pack("!II", seed, 4 * index + p)
            b += struct.pack("!iiI?", p, o, 2, k == len(live) - 1)
            h.update(b + f"{p}:{o}|fixture/frontier-fixture/{p}\n".encode())
        ledger.append(dict.fromkeys(map(str, range(4)), 1000 + stop + (stop - 1) // 17))
    return {
        "delivered": n * 4 // 5, "ordered_sha256": h.hexdigest(),
        "polls": end_calls + idles, "empty_polls": idles,
        "end_offsets": end_calls, "position_calls": end_calls * 4,
        "commit_ledger": [] if mode.startswith("auto") else ledger,
        "final_lag": [0] * 4,
    }


def positive_int(v):
    return type(v) is int and v > 0


def finite_positive(v):
    return type(v) in (int, float) and math.isfinite(v) and v > 0


def p95(xs):
    return sorted(xs)[math.ceil(len(xs) * .95) - 1]


def validate_producer(arm, side, known_pids):
    """Bind actual canonical raw stdout + stderr and measured Popen execution window."""
    p = arm["producer"]
    need(
        set(p) == {"side", "pid", "launch_ns", "return_ns", "returncode", "stdout_sha256",
                   "stdout_bytes", "stderr_sha256", "stderr_bytes"},
        "wrong producer envelope",
    )
    pid = arm["pid"]
    need(
        positive_int(pid) and pid not in known_pids and p["pid"] == pid
        and p["side"] == arm["probe_side"] == side and type(p["returncode"]) is int
        and p["returncode"] == 0, "missing/reused or mismatched producer PID or side",
    )
    started, finished = arm["probe_begin_ns"], arm["probe_finish_ns"]
    launch, returned = p["launch_ns"], p["return_ns"]
    need(
        all(positive_int(i) for i in (started, finished, launch, returned))
        and launch < started < finished < returned, "invalid monotonic producer/probe execution window",
    )
    stdout = encode({k: v for k, v in arm.items() if k not in ("producer", "stderr")}) + b"\n"
    stderr = arm["stderr"].encode("utf-8")
    need(
        p["stdout_sha256"] == digest(stdout) and p["stdout_bytes"] == len(stdout)
        and p["stderr_sha256"] == digest(stderr) and p["stderr_bytes"] == len(stderr),
        "raw producer stdout/stderr digest or byte count mismatch",
    )
    known_pids.add(pid)
    return launch, returned


def validate_common(arm, profile, seed, side, source, sdk_version, known_pids, expected=None):
    n, mode, density = profile
    need(
        (arm["n"], arm["mode"], arm["density"], arm["seed"]) == (n, mode, density, seed)
        and arm["identity"] == source and arm["kafka_python"] == sdk_version,
        "wrong arm/source/SDK/seed",
    )
    window = validate_producer(arm, side, known_pids)
    expected = expected if expected is not None else oracle(profile, seed)
    need(all(arm[k] == v for k, v in expected.items()), "ordered data/metadata/commit/lag mismatch")
    auto = mode.startswith("auto")
    need(
        arm["explicit_commit_count"] == len(expected["commit_ledger"])
        and arm["config"] == [{"enable_auto_commit": auto, "bootstrap_servers": ["fixture.invalid:9092"]}],
        "SDK call/auto configuration drift",
    )
    counts = {k: arm["frontier"][k] for k in EXACT_COUNTERS}
    need(all(type(v) is int and v >= 0 for v in counts.values()), "malformed map counters")
    want = dict.fromkeys(EXACT_COUNTERS, 0)
    if auto and side == "A":
        want.update(read_min_keys=4, observed_entries=n, tombstone_entries=n // 5)
    elif not auto:
        want.update(read_min_keys=4)
        if mode.endswith("managed"):
            want.update(frontiers=4)
        else:
            want.update(tombstone_entries=n // 5)
    need(counts == want, "wrong exact observed/tombstone/frontier cardinality")
    # Exact allocated empty map bytes measured in each assigned Python process.
    b, empty = arm["frontier"]["deep_bytes"], arm["empty_dict_bytes"]
    need(positive_int(empty) and positive_int(b), "missing reachable-byte counter")
    need(
        b == empty * 6 if auto and side == "B" else b > empty * 6,
        "wrong terminal frontier reachable bytes",
    )
    return expected, window


def validate_arm(arm, profile, seed, side, source, sdk_version, known_pids, expected=None):
    need(
        arm["protocol"] == "symmetric-source-consumer-no-transient-map-walk-v3"
        and not {"before_poll_state", "within_yield_state", "observations"} & arm.keys(),
        "old instrumented or transient-scanning timed receipt",
    )
    expected, window = validate_common(arm, profile, seed, side, source, sdk_version, known_pids, expected)
    samples = arm["first_yield_ns"]
    need(
        isinstance(samples, list) and len(samples) == expected["end_offsets"]
        and len(samples) >= 2 and all(positive_int(x) for x in samples),
        "missing, extra, invalid poll-to-first-yield samples",
    )
    need(
        arm["first_yield_p95_ns"] == p95(samples)
        and arm["steady_p95_ns"] == p95(samples[1:])
        and arm["cold_first_yield_ns"] == samples[0]
        and arm["first_yield_p50_ns"] == statistics.median(samples)
        and positive_int(arm["elapsed_ns"]) and arm["elapsed_ns"] > sum(samples),
        "raw timing disagreement or impossible elapsed",
    )
    need(
        all(positive_int(arm[k]) for k in ("rss_before_kib", "rss_terminal_kib", "rss_peak_kib")),
        "missing Linux process RSS evidence",
    )

    need(arm["elapsed_ns"] <= arm["probe_finish_ns"] - arm["probe_begin_ns"], "elapsed outside real probe window")
    return window


def validate_witness(arm, profile, side, source, sdk_version, known_pids):
    need(
        profile in WITNESSES and arm["protocol"] == "untimed-map-key-observation-v3"
        and not set(METRICS) & arm.keys() and "first_yield_ns" not in arm,
        "untimed witness missing or contaminated by timed fields",
    )
    expected, _ = validate_common(arm, profile, 42, side, source, sdk_version, known_pids)
    observations = arm["observations"]
    need(set(observations) == {"before_poll", "before_yield", "after_yield", "terminal"}, "incomplete transient snapshots")
    census = {"before_poll": expected["polls"], "before_yield": expected["delivered"],
              "after_yield": expected["delivered"]}
    maximum = {}
    actual = []
    for stage, count in census.items():
        snapshots = observations[stage]
        need(isinstance(snapshots, list) and len(snapshots) == count, "missing or extra transient snapshots: " + stage)
        need(all(isinstance(v, list) and len(v) == 6
                 and all(type(k) is int and 0 <= k <= 4 for k in v) for v in snapshots),
             "invalid transient map key census")
        maximum[stage] = [max(v[i] for v in snapshots) for i in range(6)]
        actual.extend(snapshots)
    terminal = observations["terminal"]
    need(isinstance(terminal, list) and len(terminal) == 6
         and all(type(k) is int and 0 <= k <= 4 for k in terminal), "wrong terminal key census")
    frontier = arm["frontier"]
    need(
        observations["before_poll"][0] == [0] * 6
        and terminal[0] == frontier["read_min_keys"] and terminal[3] == frontier["frontiers"]
        and terminal[5] == frontier["pending"]
        and bool(terminal[1]) >= bool(frontier["observed_entries"])
        and bool(terminal[2]) >= bool(frontier["tombstone_entries"])
        and bool(terminal[4]) >= bool(frontier["ooo"]), "terminal/transient witness cardinality disagreement",
    )
    if profile[1].startswith("auto") and side == "B":
        need(all(not any(v) for v in actual) and not any(terminal),
             "transient map breach even if final six maps are empty")
    else:
        need(
            all(any(maximum[stage]) for stage in census) and any(terminal),
            "missing actual old/manual transient observation",
        )
    return {"census": census, "max_map_keys": maximum, "terminal_map_keys": terminal,
            "frontier": frontier}


def expected_orders(index):
    # One retained warmup duo then AB+BA once per each of 3 declared seeds.
    order = ("A", "B") if index % 2 == 0 else ("B", "A")
    return [(SEEDS[0], order, True)] + [
        (seed, order_ if index % 2 == 0 else tuple(reversed(order_)), False)
        for seed in SEEDS
        for order_ in (("A", "B"), ("B", "A"))
    ]


def study_summary(rows, profile, index, sources, sdk, known_pids):
    orders = expected_orders(index)
    need(len(rows) == len(orders), "missing/extra balanced pairs or warmup")
    measured = []
    mapped = {"A": "baseline", "B": "candidate"}
    all_frontiers = {"A": [], "B": []}
    first_launch = last_return = None
    cache = {seed: oracle(profile, seed) for seed in SEEDS}
    for i, (row, (seed, order, warmup)) in enumerate(zip(rows, orders, strict=True)):
        need(
            set(row) == {"index", "seed", "order", "warmup", "arms"}
            and row["index"] == i and row["seed"] == seed
            and row["order"] == list(order) and row["warmup"] is warmup
            and list(row["arms"]) == list(order),
            "raw pair order, seed, or repeat census drift",
        )
        for side in order:
            arm = row["arms"][side]
            launch, returned = validate_arm(arm, profile, seed, side, sources[mapped[side]], sdk, known_pids, cache[seed])
            need(last_return is None or last_return < launch, "actual arm launch order reversed or overlapping")
            first_launch = launch if first_launch is None else first_launch
            last_return = returned
            all_frontiers[side].append(arm["frontier"])
        a, b = (row["arms"][s] for s in ("A", "B"))
        need(a["empty_dict_bytes"] == b["empty_dict_bytes"], "different Python allocator empty-map size")
        if profile[1].startswith("manual"):
            need(a["frontier"] == b["frontier"], "manual tracking changed")
        if not warmup:
            measured.append(row)
    for side in ("A", "B"):
        need(all(f == all_frontiers[side][0] for f in all_frontiers[side]), "retained map state drift")
    result = {}
    for k in (*METRICS, "cold_first_yield_ns"):
        a = [r["arms"]["A"][k] for r in measured]
        b = [r["arms"]["B"][k] for r in measured]
        ratios = [y / x for x, y in zip(a, b, strict=True)]
        need(all(finite_positive(x) for x in ratios), "invalid ratios")
        result[k] = {
            "A_median": statistics.median(a), "B_median": statistics.median(b),
            "median_B_over_A": statistics.median(ratios), "min": min(ratios), "max": max(ratios),
            "ratios_by_seed": {str(seed): [r for r, row in zip(ratios, measured, strict=True)
                                         if row["seed"] == seed] for seed in SEEDS},
        }
    return {
        "timing": result,
        "repeat_required": [k for k in METRICS if result[k]["median_B_over_A"] > LIMIT],
        "frontiers": {s: fs[0] for s, fs in all_frontiers.items()},
        "rss_kib": {
            k: {side: statistics.median(r["arms"][side][k] for r in measured) for side in ("A", "B")}
            for k in ("rss_before_kib", "rss_terminal_kib", "rss_peak_kib")
        },
        "measured_pairs": len(measured), "warmup_arms": 2,
        "first_launch_ns": first_launch, "last_return_ns": last_return,
    }


def repeat_check(initial, repeat):
    need(bool(initial["repeat_required"]) == (repeat is not None), "missing or unsolicited bounded repeat")
    return {
        "initial": initial["repeat_required"],
        "repeat": repeat["repeat_required"] if repeat is not None else [],
        "repeated_adverse": sorted(set(initial["repeat_required"])
                                  & set(repeat["repeat_required"] if repeat is not None else [])),
    }


def check_physical(raw, label, workers, receipt, src, sdk, pids):
    need(
        receipt["identity"] == src and receipt["kafka_python"] == sdk
        and receipt["workers"] == workers and receipt["status"] == "success"
        and receipt["records_in"] == receipt["records_out"] == 16
        and receipt["sdk_auto"] == [True] and receipt["explicit_commits"] == 0
        and receipt["end_offsets"] == 3 and receipt["position_calls"] == 6
        and receipt["gauge"] == [20, 20],
        "actual configured physical consumer/status mismatch",
    )
    validate_producer(receipt, label, pids)
    data = read(raw, f"physical-{label}-{workers}.jsonl")
    rows = [json.loads(line) for line in data.splitlines()]
    want = [{"id": n} for n in TEST_IDS]
    need(
        rows == want if workers == 1 else sorted(rows, key=lambda r: r["id"]) == sorted(want, key=lambda r: r["id"]),
        "physical row identity/order/count mismatch",
    )
    need(receipt["sha256"] == digest(data) and receipt["bytes"] == len(data), "physical byte digest mismatch")


def check_controls(control, source, sdk, side, pids, label):
    need(control["identity"] == source and control["kafka_python"] == sdk, "control source identity")
    validate_producer(control, label, pids)
    need(len(control["lag"]) == 4, "missing actual exported-lag controls")
    seen = set()
    for row in control["lag"]:
        a, t = row["auto"], row["all_tombstones"]
        need(type(a) is bool and type(t) is bool and (a, t) not in seen, "duplicate or wrong control")
        seen.add((a, t))
        need(
            row["ids"] == ([] if t else list(range(24)))
            and row["commits"] == ([] if a else [8, 16, 24])
            and row["gauge"] == [10, 74, 74, 0] and row["end_offsets"] == row["position_calls"] == 3,
            "all/payload-only tombstone or exported gauge/commit mismatch",
        )
        f = row["frontier"]
        want = dict.fromkeys(EXACT_COUNTERS, 0)
        if a and side == "old":
            want.update(read_min_keys=1, observed_entries=24, tombstone_entries=24 if t else 0)
        if not a:
            want.update(read_min_keys=1, frontiers=1)
        need({k: f[k] for k in EXACT_COUNTERS} == want and positive_int(f["deep_bytes"]), "control frontier")
    need(len(control["lifecycle"]) == 4, "missing real callback/epoch controls")
    seen_life = set()
    seq = [["a", 0, 100], ["b", 0, 105], ["c", 1, 200], ["d", 1, 204],
           ["a", 0, 100], ["b", 0, 105], ["e", 1, 207]]
    for row in control["lifecycle"]:
        kind, auto = row["kind"], row["auto"]
        need(
            kind in ("rebalance", "session") and type(auto) is bool
            and (kind, auto) not in seen_life, "unexpected or duplicate lifecycle control",
        )
        seen_life.add((kind, auto))
        count = 2 if kind == "session" else 1
        epochs = [x[3] for x in row["seq"]]
        need(
            [x[:3] for x in row["seq"]] == seq
            and epochs[:4] == [2] * 4
            and epochs[4:] == ([4, 4, 4] if kind == "session" else [4, 4, 2])
            and row["commits"] == ([] if auto else [[0, {"1": 205}], [count - 1, {"0": 106, "1": 208}]])
            and row["final"] == ({} if auto else {"0": 106, "1": 208})
            and row["consumer_auto"] == [auto] * count and row["closed"] == [1] * count
            and row["stale_clean"] is True and row["held_gap"] is True,
            "callback, gap, duplicate ACK, old generation, restore or explicit commit drift",
        )
    return control


def jsonl(root, name):
    # Reject blank/partial lines, missing fields, duplicate/malformed pairs via subsequent exact census.
    return [json.loads(line) for line in read(root, name).splitlines()]


def verify_frontier(evidence, context, candidate):
    raw = evidence / "frontier"
    report = get(evidence, "frontier-complete.json")
    need(report["status"] == "synthetic-source-correctness-and-trials-complete-review-required", "false completion status")
    need(hashes(raw) == report["raw_sha256"], "missing/stale/unexpected raw evidence")
    provenance = get(raw, "provenance.json")
    need(provenance["context"] == context and provenance["sources"] == report["sources"], "stale provenance context")
    sources = report["sources"]
    context_identity(context, sources, candidate)
    need(provenance["synthetic_offline"] is True and provenance["packet"] == PACKET
         and provenance["protocol_revision"] == report["protocol_revision"] == 3, "wrong probe scope/protocol")
    need(provenance["harness"] == {p: context["harness_files_sha256"][p] for p in MODULES}, "harness raw provenance drift")
    sdk = provenance["kafka_python"]
    need(isinstance(sdk, str) and sdk == report["kafka_python"], "SDK provenance mismatch")
    need(test_file_sha(candidate) == report["test_file_sha256"], "test file identity mismatch")
    need(test_census(read(raw, "tests.xml")) == report["tests"], "missing exact test receipt")
    controls = read(raw, "oracle-controls.log").decode()
    need("Ran 10 tests" in controls and controls.rstrip().endswith("OK"), "negative controls missing or failed")
    pids = set()
    expected_files = {"provenance.json", "tests.xml", "pytest.log", "oracle-controls.log"}
    control_sets = {}
    for label, src in sources.items():
        for workers in (1, 2):
            name = f"physical-{label}-{workers}"
            receipt = get(raw, name + ".json")
            check_physical(raw, label, workers, receipt, src, sdk, pids)
            expected_files.update({name + ".json", name + ".jsonl"})
        name = f"controls-{label}.json"
        control_sets[label] = check_controls(get(raw, name), src, sdk, "new" if label == "candidate" else "old", pids, label)
        expected_files.add(name)
    need(control_sets["anchor"]["lag"] == control_sets["baseline"]["lag"], "anchor/control behavior drift")
    need(
        control_sets["anchor"]["lifecycle"] == control_sets["baseline"]["lifecycle"] == control_sets["candidate"]["lifecycle"],
        "old/new callback or explicit commit receipts differ",
    )
    need(
        [r for r in control_sets["candidate"]["lag"] if not r["auto"]]
        == [r for r in control_sets["baseline"]["lag"] if not r["auto"]],
        "manual exported gauge/ack/map control drift",
    )
    witnessed, witness_records = {}, {}
    for side, label in (("A", "baseline"), ("B", "candidate")):
        for profile in WITNESSES:
            name = f"transient-{side}-{profile_name(profile)}"
            rec = get(raw, name + ".json")
            witnessed[name] = validate_witness(rec, profile, side, sources[label], sdk, pids)
            witness_records[name] = rec["observations"]
            expected_files.add(name + ".json")
    need(witnessed == report["transient"], "untimed transient summary is not derived from raw")
    for profile in WITNESSES:
        if profile[1].startswith("manual"):
            tail = profile_name(profile)
            need(witnessed[f"transient-A-{tail}"] == witnessed[f"transient-B-{tail}"]
                 and witness_records[f"transient-A-{tail}"] == witness_records[f"transient-B-{tail}"],
                 "manual untimed observation contract changed")
    studies = report["studies"]
    need(set(studies) == {profile_name(p) for p in PROFILES}, "missing or extra profile")
    decisions = {}
    last_return = None
    for i, profile in enumerate(PROFILES):
        name = profile_name(profile)
        first = study_summary(jsonl(raw, name + "-1.jsonl"), profile, i, sources, sdk, pids)
        need(last_return is None or last_return < first["first_launch_ns"], "overlap across profiles/attempts")
        last_return = first["last_return_ns"]
        expected_files.add(name + "-1.jsonl")
        repeat_name = name + "-2.jsonl"
        second = None
        if first["repeat_required"]:
            second = study_summary(jsonl(raw, repeat_name), profile, i, sources, sdk, pids)
            need(last_return < second["first_launch_ns"], "repeat before initial return or overlapping")
            last_return = second["last_return_ns"]
            expected_files.add(repeat_name)
        decision = repeat_check(first, second)
        need(studies[name] == {"initial": first, "repeat": second, "decision": decision}, "summary is not derived from raw")
        decisions[name] = decision
    need(set(report["raw_sha256"]) == expected_files, "unexpected extra, missing, or rerolled raw artifact")
    return {
        "status": "review-required" if any(d["initial"] or d["repeat"] for d in decisions.values()) else "complete-not-approval",
        "tests": report["tests"], "profiles": len(studies), "pids": len(pids),
        "untimed_witnesses": len(witnessed), "transient_snapshot_census": {k: v["census"] for k, v in witnessed.items()},
        "repeat_decisions": decisions, "raw_sha256": report["raw_sha256"],
    }
