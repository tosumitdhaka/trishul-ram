"""Independent A0219 ordinary-source resource and physical-output receipt census."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need

PACKET = "LIFE-SRC.elasticsearch-source"
PROFILES = ("normal", "early4", "cancel16")
LANES = ("baseline", "candidate", "anchor")
MODULES = ("case_es_lifecycle.py", "es_lifecycle_probe.py", "es_lifecycle_gate.py", "test_es_lifecycle_adapter.py")
SRC = "tram/connectors/elasticsearch/source.py"
SOURCE_BLOBS = {"old": "59615a4463ec3b6b7b180b1ce6f8654c74ca3eef", "new": "af40c00642723d145a9d60e9f3364c5005609ecb"}
SOURCE_SHA = {"old": "7f234026353970965d39323741fec33004e2e172b880809fba258471530e505b", "new": "6c3e1856ac43120fda7ab0bbc73f78f0a55c638ad2e716bbb7910ff38f44d23a"}
FILES = (
    SRC, "tram/connectors/local/sink.py", "tram/connectors/file_sink_common.py",
    "tram/pipeline/executor.py", "tram/pipeline/loader.py", "tram/models/pipeline.py",
    "tram/cli/main.py", "tram/serializers/json_serializer.py", "tram/registry/registry.py",
    "tram/interfaces/base_source.py", "pyproject.toml",
)
TESTS = {"test_elasticsearch_source_lifecycle": 41, "test_elasticsearch_connectors": 7}
TEST_BLOBS = {
    "test_elasticsearch_source_lifecycle": "406ddd7aece4d92d0351db0a757cb1efb2f44e62",
    "test_elasticsearch_connectors": "2653668416c8989400b38ad718237ec86d3f4c93",
}
TEST_SHA = {
    "test_elasticsearch_source_lifecycle": "d6b1dab095e91620e82dcbfc55d3522797035459339c4b34319f67cbfc5367ae",
    "test_elasticsearch_connectors": "1219283b4d3a76ecc3ca7d76275972c48385e0b067adbf37353d3767149a0525",
}
NODES_SHA = "2e01d33fe03b95cf83296895518c15045312f312881bb2cfde56a2eb9b719e3f"
# Set by the reviewed oracle control suite; exact count, not a permissive smoke.
CONTROL_COUNT = 10


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def read(root, name):
    p = root / name
    need(p.is_file() and not p.is_symlink(), "missing or aliased ES lifecycle receipt: " + name)
    return p.read_bytes()


def get(root, name):
    return json.loads(read(root, name))


def files_sha(root):
    need(root.is_dir() and not root.is_symlink(), "ES evidence root missing or aliased")
    paths = list(root.rglob("*"))
    need(all(not p.is_symlink() and (p.is_dir() or p.is_file()) for p in paths), "ES evidence alias or special file")
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in paths if p.is_file()}


def committed_identity(repo, ref):
    items = {
        path: {
            "blob": git(repo, "rev-parse", ref + ":" + path),
            "sha256": digest(subprocess.check_output(["git", "-C", str(repo), "show", ref + ":" + path])),
        }
        for path in FILES
    }
    return {"commit": ref, "tree": git(repo, "rev-parse", ref + "^{tree}"), "files": items}


def live_identity(root):
    need(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root.resolve(), "ES checkout root")
    need(not git(root, "status", "--porcelain", "--untracked-files=all"), "dirty ES checkout")
    ret = committed_identity(root, git(root, "rev-parse", "HEAD"))
    for path, val in ret["files"].items():
        need(digest(read(root, path)) == val["sha256"], "live ES source drift " + path)
    return ret


def test_file_sha(root):
    ret = {}
    for test, blob in TEST_BLOBS.items():
        p = "tests/unit/" + test + ".py"
        h = digest(read(root, p))
        need(git(root, "hash-object", str(root / p)) == blob and h == TEST_SHA[test], "ES focused test drift " + test)
        ret[p] = h
    return ret


def context_identity(context, sources, root):
    need(context["mode"] in ("child", "parent") and PACKET in context["active_adapters"], "unadmitted ES recipe")
    need(set(sources) == set(LANES), "ES lanes")
    bindings = {
        "baseline": (context["baseline"], context["baseline_tree"], "old"),
        "candidate": (context["merge"], context["candidate_tree"], "new"),
        "anchor": (PIN, TREE, "old"),
    }
    for lane, (ref, tree, version) in bindings.items():
        ident = sources[lane]
        need(ident == committed_identity(root, ref) and ident["tree"] == tree, "ES ref/file mismatch " + lane)
        need(ident["files"][SRC] == {"blob": SOURCE_BLOBS[version], "sha256": SOURCE_SHA[version]}, "unreviewed ES source " + lane)
    need(sources["candidate"] == live_identity(root), "ES candidate not live exact source")
    if context["mode"] == "child":
        need(context["registered_work"] == [PACKET] and context["base"] == context["baseline"], "wrong ES child context")
    else:
        need(sources["baseline"] == sources["anchor"], "ES parent baseline must be pinned release")
    for fn in MODULES:
        need(context["harness_files_sha256"].get(fn) == digest(read(root, "scripts/perf/v143/" + fn)), "ES harness drift " + fn)


def test_census(blob, expected_hash=NODES_SHA):
    suite = ET.fromstring(blob)
    cases = list(suite.iter("testcase"))
    seen = []
    counts = Counter()
    for case in cases:
        cls, name = case.get("classname"), case.get("name")
        module = cls.split(".")[-1] if cls else None
        need(module in TESTS and name and not any(case.find(x) is not None for x in ("failure", "skipped", "error")), "wrong, skipped or failed ES test")
        seen.append(module + "::" + name)
        counts[module] += 1
    node_hash = digest(("\n".join(sorted(seen)) + "\n").encode())
    need(len(cases) == len(set(seen)) == 48 and dict(counts) == TESTS and node_hash == expected_hash, "wrong exact ES 48-node census")
    need(
        len(list(suite.iter("testsuite"))) == 1
        and all(int(s.get("tests", -1)) == 48 and all(int(s.get(k, -1)) == 0 for k in ("errors", "failures", "skipped")) for s in suite.iter("testsuite")),
        "ES JUnit summary does not attest all pass",
    )
    return {"counts": dict(counts), "unique": len(seen), "node_digest": node_hash}


def row(i):
    # Independently defined expected typed, ordered record.
    return {"id": i, "value": f"fixture-{i}-λ", "rating": i * 2 if i % 2 == 0 else None}


def expected_pages(stage):
    return [list(range(1, 3)), list(range(3, 5)), [5], []][stage - 1]


def page_payload(stage, node):
    return {
        "_scroll_id": f"fixture-{node}-{stage}",
        "hits": {"hits": [{"_source": row(i), "_index": "fixture", "_id": str(i)} for i in expected_pages(stage)]},
    }


def resource_oracle(profile, fixed):
    need(profile in PROFILES, "unknown ES profile")
    count, stage = (16, 2) if profile == "cancel16" else (1, 4 if profile == "normal" else 2)
    events, nodes, contexts = [], [], []
    for node in range(1, count + 1):
        def add(op, detail):
            events.append([len(events) + 1, node, op, detail])

        add("node-open", {})
        add("search", {"query": {"scroll": "2m"}, "body": {"query": {"match_all": {}}, "size": 2}})
        add("page", {"stage": 1, "body": page_payload(1, node)})
        for page in range(2, stage + 1):
            add("scroll", {"query": {}, "body": {"scroll_id": f"fixture-{node}-{page - 1}", "scroll": "2m"}})
            add("page", {"stage": page, "body": page_payload(page, node)})
        clear = fixed or profile == "normal"
        token = f"fixture-{node}-{stage}"
        if clear:
            add("clear", {"query": {}, "body": {"scroll_id": token}, "timeout": 2.0 if fixed else "default"})
            add("clear-receipt", {"succeeded": True, "num_freed": 1})
        if fixed:
            add("node-close-attempt", {})
            add("node-closed", {})
        nodes.append([node, int(fixed)])
        contexts.append([node, token, stage, int(clear)])
    return {"events": events, "nodes": nodes, "contexts": contexts}


def ledger(folder):
    need((folder / "wire.sqlite").is_file() and not (folder / "wire.sqlite").is_symlink(), "missing ES SQLite wire ledger")
    with sqlite3.connect((folder / "wire.sqlite").resolve().as_uri() + "?mode=ro", uri=True) as db:
        need(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "ES SQLite integrity")
        need(db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall() == [("contexts",), ("events",), ("nodes",)], "ES SQLite schema")
        return {
            "events": [[i, n, op, json.loads(detail)] for i, n, op, detail in db.execute("SELECT seq,node,op,detail FROM events ORDER BY seq")],
            "nodes": [list(r) for r in db.execute("SELECT id,closed FROM nodes ORDER BY id")],
            "contexts": [list(r) for r in db.execute("SELECT node,token,stage,released FROM contexts ORDER BY node")],
        }


def validate_ledger(actual, profile, fixed):
    need(actual == resource_oracle(profile, fixed), "ES cursor/node/read/cleanup ledger differs from independent exact oracle")


def expected_output(profile):
    need(profile in ("normal", "early4"), "not a physical output profile")
    pages = 3 if profile == "normal" else 2
    return {f"consumer/part-{stage:05d}.json": json.dumps([row(i) for i in expected_pages(stage)]).encode() for stage in range(1, pages + 1)}


def validate_output(files, profile):
    need(files == expected_output(profile), "ES physical filenames/bytes/order/rows differ")
    ordered = [r["id"] for p in sorted(files) for r in json.loads(files[p])]
    return {"ids": ordered, "files_sha256": {k: digest(v) for k, v in files.items()}, "bytes": sum(map(len, files.values()))}


def validate_observations(obs, profile, fixed):
    if profile == "cancel16":
        need(len(obs) == 16, "incomplete ES cancellation observations")
        pages = [
            {"bytes_hex": json.dumps([row(i) for i in expected_pages(stage)]).encode().hex(), "meta": {"index": "fixture"}}
            for stage in (1, 2)
        ]
        expected = [
            {"pages": pages, "resources": {"unclosed_nodes": 0 if fixed else i, "unreleased_contexts": 0 if fixed else i}}
            for i in range(1, 17)
        ]
        need(obs == expected, "ES direct cancellation outputs or remaining-resource indicators differ")
    else:
        expected = [
            {"commit": {"confirmed": True, "tier": "fsynced_local"}},
            {"resources": {"unclosed_nodes": int(not fixed), "unreleased_contexts": int(not fixed and profile == "early4")}},
        ]
        need(obs == expected, "ES CLI actual Local commit/ACK/resource observations differ")


def expected_names():
    names = {"provenance.json", "focused.xml", "pytest.log", "oracle-controls.log"}
    for lane in LANES:
        for profile in PROFILES:
            sub = f"{lane}-{profile}/"
            names.update(sub + n for n in ("wire.sqlite", "producer.json", "stdout.json", "stderr.txt"))
            if profile != "cancel16":
                names.update({sub + "pipeline.yaml", sub + "cli.txt"})
                names.update(sub + n for n in expected_output(profile))
    return names


def validate_manifest(raw, claimed):
    observed = files_sha(raw)
    required_dirs = {
        q.as_posix() for name in expected_names() for q in Path(name).parents if q.as_posix() != "."
    }
    actual_dirs = {q.relative_to(raw).as_posix() for q in raw.rglob("*") if q.is_dir()}
    need(observed == claimed and set(observed) == expected_names() and actual_dirs == required_dirs, "missing/extra/stale ES receipt file or directory")


def verify_case(folder, profile, lane, sdk, transport, pids, source):
    fixed = lane == "candidate"
    stdout, stderr = read(folder, "stdout.json"), read(folder, "stderr.txt")
    data = json.loads(stdout)
    producer = get(folder, "producer.json")
    pid = data["pid"]
    need(type(pid) is int and pid > 0 and pid not in pids, "ES producer missing/reused PID")
    pids.add(pid)
    need(
        producer == {"pid": pid, "profile": profile, "lane": lane, "returncode": 0,
                     "stdout_sha256": digest(stdout), "stderr_sha256": digest(stderr)}
        and stdout == encode(data) + b"\n"
        and data["sdk"] == sdk and data["transport"] == transport and data["profile"] == profile,
        "ES producer/version/profile envelope mismatch",
    )
    need(data["source"] == {
        "commit": source["commit"], "tree": source["tree"],
        "imported": {path: source["files"][path]["sha256"] for path in
                     (SRC, "tram/connectors/local/sink.py", "tram/pipeline/executor.py")},
    }, "ES probe did not import exact lane sources")
    validate_ledger(ledger(folder), profile, fixed)
    validate_observations(data["observations"], profile, fixed)
    core = {"profile", "pid", "sdk", "transport", "source", "observations"}
    if profile == "cancel16":
        need(set(data) == core, "ES unexpected direct result fields")
        return {"iterations": 16, **data["observations"][-1]["resources"]}
    expected_count = 5 if profile == "normal" else 4
    need(
        set(data) == core | {"batch", "exit"} and data["exit"] == 0 and
        data["batch"] == {"status": "success", "records_in": expected_count, "records_out": expected_count, "records_skipped": 0, "error": None},
        "ES CLI result mismatch",
    )
    # Check the exact synthetic pipeline, not merely the CLI output or its totals.
    config = {
        "name": "es-lifecycle-fixture", "on_error": "abort",
        "source": {"type": "elasticsearch", "hosts": ["http://127.0.0.1:1"], "index": "fixture", "batch_size": 2},
        "serializer_in": {"type": "json"}, "serializer_out": {"type": "json", "ensure_ascii": False},
        "transforms": [],
        "sinks": [{"type": "local", "path": "consumer", "file_mode": "single", "filename_template": "part-{part}.json", "retry_count": 0}],
    }
    if profile == "early4":
        config["batch_size"] = 4
    need(get(folder, "pipeline.yaml") == config and read(folder, "cli.txt"), "ES pipeline config/CLI receipt absent")
    output = {p.relative_to(folder).as_posix(): p.read_bytes() for p in (folder / "consumer").rglob("*") if p.is_file()}
    return validate_output(output, profile) | data["observations"][-1]["resources"]


def verify_es_lifecycle(evidence, context, root):
    raw = evidence / "es-lifecycle"
    receipt = get(evidence, "es-lifecycle-complete.json")
    validate_manifest(raw, receipt["raw_sha256"])
    prov = get(raw, "provenance.json")
    need(prov["packet"] == PACKET and prov["context"] == context and prov["offline"] is True, "ES scope provenance")
    context_identity(context, prov["sources"], root)
    need(prov["harness"] == {fn: digest(read(root, "scripts/perf/v143/" + fn)) for fn in MODULES}, "ES harness fingerprint")
    need(prov["sdk"].startswith("8.") and prov["transport"].startswith("8.") and prov["python"].startswith("3.13."), "ES required supported runtime")
    tested = test_file_sha(root)
    tests = test_census(read(raw, "focused.xml"))
    need(read(raw, "pytest.log") and tested == prov["test_files"], "ES exact test files/pytest log")
    controls = read(raw, "oracle-controls.log").decode()
    need(f"Ran {CONTROL_COUNT} tests" in controls and controls.rstrip().endswith("OK"), "ES oracle controls missing")
    pids = set()
    results = {
        f"{lane}-{profile}": verify_case(raw / f"{lane}-{profile}", profile, lane, prov["sdk"], prov["transport"], pids, prov["sources"][lane])
        for lane in LANES for profile in PROFILES
    }
    independent = {
        "status": "ordinary-synthetic-source-lifecycle-correctness-review-required",
        "packet": PACKET, "sources": prov["sources"], "tests": tests, "test_files": tested,
        "sdk": prov["sdk"], "transport": prov["transport"], "cases": results, "raw_sha256": files_sha(raw),
        "timing_policy": "untimed correctness qualification; no new speed or provider resource claim",
    }
    need(receipt == independent, "ES summary differs from independent raw receipt gate")
    return independent
