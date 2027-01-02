"""Stdlib independent receipt gate: valid Local JSON -> ordinary Influx SDK HTTP."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need

PACKET = "PRECISION"
ADAPTER = "INFLUX-PRECISION"
SCOPE = "partial A0523 supported InfluxDB SDK precision only; no E13, OUTCOME or CODEC"
RAW = "influx-precision"
RECEIPT = "influx-precision-complete.json"
PIP = "influx-pip.json"
CHECK = "influx-pip-check.log"
UNIT = "tests/unit/test_influxdb_connectors.py"
FOCUSED = "tests/integration/test_influxdb_precision.py"
SINK = "tram/connectors/influxdb/sink.py"
PRODUCT = {
    SINK: "2033e8abcf487a21005369278505e2124b67c85d",
    UNIT: "4d344a2094894999669277bc1bce5a3e2e265590",
    FOCUSED: "64cb8c15bbc9db568d4d88a4854ecb2028886cab",
}
OLD = {
    SINK: "b7aa2258ca4e47aed84dc3c9db280ba37de905f6",
    UNIT: "d84bf3b8baf6901ed51dd18775274c123241da62",
}
OLD_SHA = "4263ba37055e6db13f590ba4a094fda3dd1d764e91cc1ff9bd72377518d3a34d"
HISTORICAL_WITNESS = {
    "status": "retained prior ordinary valid-input witness; no old execution rerun",
    "sink_blob": OLD[SINK],
    "sink_sha256": OLD_SHA,
    "sdk": "1.50.0",
    "result": "AttributeError NANOSECONDS before client construction; no request",
    "original_receipt_sha256": "f14d1a2c99c5bc25f6b3fb84f81be7d77cd1fe9b1b8baa4a5e9ef80e0feaa4c3",
    "original_archive_sha256": "bd9afd318e20d86735c1cda1aa814474c5046e061f04c7ce6bc03d2be7f2085c",
}
RUNTIME = (
    SINK,
    "tram/connectors/influxdb/source.py",
    "tram/cli/main.py",
    "tram/models/pipeline.py",
    "tram/pipeline/loader.py",
    "tram/pipeline/executor.py",
    "tram/serializers/json_serializer.py",
    "tram/connectors/local/source.py",
)
HARNESS = (
    "case_influx_precision.py",
    "influx_precision_gate.py",
    "influx_precision_probe.py",
    "test_influx_precision_adapter.py",
)
SDK_VERSION = "1.50.0"
SDK_WHEEL_SHA = "f172975cf7f0c95bfe74f288b31273393b164d2c58a948de55497d9956ab49be"
SDK_SOURCE = {
    "influxdb_client/domain/write_precision.py": "f2bfacf32b6eb583b6bda96657c480ad4b2d404c64a222d9f580b50bba1e2d76",
    "influxdb_client/client/write/point.py": "cba6b4f5389869a35ae13c170cc3740380e852b10416481e0ed839b3547c78cc",
    "influxdb_client/client/write_api.py": "08cd6a76c25e1090e93bbced7ce50b356a4c1fecaf9cbe9c874ef76fca9b61e3",
}
SDK_ID = {
    "version": SDK_VERSION,
    "source_sha256": SDK_SOURCE,
    "precision": {"NS": "ns", "US": "us", "MS": "ms", "S": "s"},
    "write_precision_keyword": True,
}
CASES = ("ns", "us", "ms", "s", "omitted", "timestamp-absent")
TIMES = {"ns": 1781523265123456789, "us": 1781523265123456, "ms": 1781523265123, "s": 1781523265}
UNIT_SOURCE_CLASS = "tests.unit.test_influxdb_connectors.TestInfluxDbSource"
UNIT_SINK_CLASS = "tests.unit.test_influxdb_connectors.TestInfluxDbSink"
INTEGRATION_CLASS = "tests.integration.test_influxdb_precision"
TESTS = {
    *(
        (UNIT_SOURCE_CLASS, n)
        for n in (
            "test_import_error_raises_source_error",
            "test_query_returns_records",
            "test_meta_has_row_count",
        )
    ),
    *(
        (UNIT_SINK_CLASS, n)
        for n in ("test_import_error_raises_sink_error", "test_empty_records_skipped")
    ),
    *(
        (UNIT_SINK_CLASS, f"test_write_points_contract[{n}]")
        for n in ("ns-ns", "us-us", "ms-ms", "s-s", "None-ns", "unknown-ns")
    ),
    *(
        (INTEGRATION_CLASS, f"test_real_sdk_timestamp_precision[{n}]")
        for n in ("ns", "us", "ms", "s", "None")
    ),
    *(
        (INTEGRATION_CLASS, n)
        for n in (
            "test_real_sdk_without_timestamp_preserves_point_default",
            "test_real_sdk_through_run_command",
        )
    ),
}
SUFFIXES = (
    "input.json",
    "config.json",
    "request.bin",
    "request.json",
    "imports.json",
    "stdout.log",
    "stderr.log",
    "process.json",
)
HEX = re.compile(r"[0-9a-f]{64}")


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read(path):
    need(path.is_file() and not path.is_symlink(), "missing/nonregular receipt: " + str(path))
    return path.read_bytes()


def put(path, obj):
    with path.open("xb") as f:
        f.write(encode(obj))


def snapshot(src):
    need(
        Path(git(src, "rev-parse", "--show-toplevel")).resolve() == src
        and not git(src, "status", "--porcelain", "--untracked-files=all"),
        "wrong or dirty source",
    )
    return [git(src, "rev-parse", k) for k in ("HEAD", "HEAD^{tree}")]


def hashes(root, files):
    return {f: digest(read(root / f)) for f in files}


def provenance(baseline, root, anchor, context):
    baseline, root, anchor = map(Path.resolve, (baseline, root, anchor))
    refs = {
        s: snapshot(p) for s, p in (("baseline", baseline), ("candidate", root), ("anchor", anchor))
    }
    need(
        refs
        == {
            "baseline": [context["baseline"], context["baseline_tree"]],
            "candidate": [context["merge"], context["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "source ref/tree mismatch",
    )
    need(
        context["mode"] in ("child", "parent") and ADAPTER in context["active_adapters"],
        "wrong Precision adapter context",
    )
    need(
        context.get("packet_scopes", {}).get(ADAPTER) == {"packet": PACKET, "scope": SCOPE},
        "wrong Precision scope",
    )
    if context["mode"] == "child":
        need(
            context["registered_work"] == [PACKET] and context["base"] == context["baseline"],
            "wrong Precision child context",
        )
    else:
        need(refs["baseline"] == refs["anchor"], "wrong Precision parent baseline")
    for src in (baseline, anchor):
        need(not (src / FOCUSED).exists(), "old focused test unexpectedly present")
        for path, blob in OLD.items():
            need(git(src, "hash-object", str(src / path)) == blob, "old Precision preimage drift")
        need(digest(read(src / SINK)) == OLD_SHA, "historical preimage SHA drift")
    for path, blob in PRODUCT.items():
        need(git(root, "hash-object", str(root / path)) == blob, "reviewed product drift: " + path)
    runtime = hashes(root, RUNTIME)
    if context["mode"] == "child":
        for path in RUNTIME:
            if path != SINK:
                need(
                    runtime[path] == digest(read(baseline / path)),
                    "ordinary unowned runtime change",
                )
    own = hashes(root / "scripts/perf/v143", HARNESS)
    need(
        all(context["harness_files_sha256"].get(p) == h for p, h in own.items()),
        "reviewed harness source drift",
    )
    return {
        "refs": refs,
        "runtime_sha256": runtime,
        "product_sha256": hashes(root, PRODUCT),
        "harness_sha256": own,
        "context_sha256": digest(encode(context)),
        "historical_old_red": HISTORICAL_WITNESS,
    }


def validate_pip(report, check):
    need(check == b"No broken requirements found.\n", "missing genuine pip check success")
    obj = json.loads(report)
    need(
        obj.get("version") == "1"
        and obj.get("pip_version")
        and isinstance(obj.get("install"), list),
        "invalid pip installation report",
    )
    entries = [
        x
        for x in obj["install"]
        if x.get("metadata", {}).get("name", "").lower().replace("_", "-")
        in ("tram", "influxdb-client")
    ]
    need(len(entries) == 2, "missing or duplicate package report")
    packages = {x["metadata"]["name"].lower().replace("_", "-"): x for x in entries}
    need(set(packages) == {"tram", "influxdb-client"}, "wrong pip package census")
    tram = packages["tram"]
    sdk = packages["influxdb-client"]
    local = urlsplit(tram["download_info"]["url"])
    need(
        tram["metadata"]["version"] == "1.14.2"
        and tram.get("requested") is True
        and set(tram.get("requested_extras", ())) == {"dev", "influxdb", "metrics", "snmp"}
        and local.scheme == "file"
        and not local.netloc
        and Path(unquote(local.path)).name == "influx-pkg"
        and "dir_info" in tram["download_info"],
        "wrong pinned-source qualification install",
    )
    remote = urlsplit(sdk["download_info"]["url"])
    archive = sdk["download_info"].get("archive_info", {})
    need(
        sdk["metadata"]["version"] == SDK_VERSION
        and sdk.get("requested") is True
        and remote.scheme == "https"
        and remote.netloc == "files.pythonhosted.org"
        and remote.path.endswith("/influxdb_client-1.50.0-py3-none-any.whl")
        and archive.get("hashes", {}).get("sha256") == SDK_WHEEL_SHA,
        "wrong exact supported SDK wheel/report",
    )
    return {
        "sdk_version": SDK_VERSION,
        "sdk_wheel_sha256": SDK_WHEEL_SHA,
        "tram_version": "1.14.2",
        "profile": "dev,influxdb",
        "report_sha256": digest(report),
        "check_sha256": digest(check),
    }


def junit(data):
    tree = ET.fromstring(data)
    suite = list(tree.iter("testsuite"))
    cases = list(tree.iter("testcase"))
    need(
        len(TESTS) == 18
        and len(suite) == 1
        and all(
            suite[0].get(k) == v
            for k, v in (("tests", "18"), ("errors", "0"), ("failures", "0"), ("skipped", "0"))
        ),
        "wrong required JUnit totals (18 exact, no skips)",
    )
    observed = [(x.get("classname"), x.get("name")) for x in cases]
    need(
        len(observed) == 18 and set(observed) == TESTS and all(not list(x) for x in cases),
        "missing/foreign/duplicate/non-passing focused test",
    )
    return [list(x) for x in sorted(TESTS)]


def case_inputs(case, port):
    need(
        case in CASES and type(port) is int and 1024 <= port <= 65535,
        "invalid ordinary profile/port",
    )
    unit = case if case in TIMES else "ns"
    cfg = {
        "type": "influxdb",
        "url": f"http://127.0.0.1:{port}",
        "token": "synthetic-only",
        "org": "qa-org",
        "bucket": "qa-bucket",
        "measurement": "room",
        "tag_fields": ["site"],
        "timestamp_field": "at",
    }
    if case == "timestamp-absent":
        cfg["precision"] = "ms"
        rows = [{"site": "east", "count": 7}, {"site": "west", "count": 8}]
    else:
        if case != "omitted":
            cfg["precision"] = unit
        stamp = TIMES[unit]
        rows = [
            {"site": "east", "count": 7, "temp": 12.5, "at": stamp},
            {"site": "west", "count": 8, "temp": 13.5, "at": stamp + 1},
        ]
    config = {
        "pipeline": {
            "name": "influx-precision-local",
            "source": {"type": "local", "path": "input"},
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "sink": cfg,
        }
    }
    return rows, config


def expected_lines(case):
    # Deliberately independent of SDK Point or product serializer.
    if case == "timestamp-absent":
        return "ns", b"room,site=east count=7i\nroom,site=west count=8i"
    unit = case if case in TIMES else "ns"
    stamp = TIMES[unit]
    return unit, (
        f"room,site=east count=7i,temp=12.5 {stamp}\nroom,site=west count=8i,temp=13.5 {stamp + 1}"
    ).encode()


def validate_case(case, inputs, config, request, body, imports, process, log, prov):
    port = request.get("port")
    rows, cfg = case_inputs(case, port)
    need(
        encode(json.loads(inputs)) == encode(rows) and encode(json.loads(config)) == encode(cfg),
        "actual ordinary input/config drift",
    )
    need(
        imports == {"runtime_sha256": prov["runtime_sha256"], "sdk": SDK_ID},
        "wrong actual source/SDK imports",
    )
    need(
        process == {"exit": 0, "requests": 1, "response": 204}
        and b"2 records in, 2 out, 0 skipped" in log,
        "wrong actual CLI work/result",
    )
    target = urlsplit(request["target"])
    unit, expected = expected_lines(case)
    query = parse_qs(target.query, strict_parsing=True, keep_blank_values=True)
    need(
        set(request) == {"method", "target", "port", "response"}
        and request["method"] == "POST"
        and request["response"] == 204
        and not target.scheme
        and not target.netloc
        and not target.fragment
        and target.path == "/api/v2/write"
        and query == {"org": ["qa-org"], "bucket": ["qa-bucket"], "precision": [unit]},
        "wrong ordinary request path/query/precision",
    )
    need(body == expected, "wrong ordered raw line protocol, integer epoch or field/tag")
    return {
        "precision": unit,
        "records": 2,
        "request_count": 1,
        "body_bytes": len(body),
        "body_sha256": digest(body),
        "input_sha256": digest(inputs),
        "config_sha256": digest(config),
    }


def validate_raw(raw, prov, pip):
    expected = {"junit.xml", "pytest.log", "pytest-imports.json"} | {
        f"{c}.{s}" for c in CASES for s in SUFFIXES
    }
    need(
        raw.is_dir() and not raw.is_symlink() and {p.name for p in raw.iterdir()} == expected,
        "missing or extra raw Precision files",
    )
    need(
        json.loads(read(raw / "pytest-imports.json"))
        == {"runtime_sha256": prov["runtime_sha256"], "sdk": SDK_ID},
        "wrong actual focused source/SDK",
    )
    tests = junit(read(raw / "junit.xml"))
    cases = {}
    for c in CASES:

        def r(s):
            return read(raw / f"{c}.{s}")

        cases[c] = validate_case(
            c,
            r("input.json"),
            r("config.json"),
            json.loads(r("request.json")),
            r("request.bin"),
            json.loads(r("imports.json")),
            json.loads(r("process.json")),
            r("stdout.log") + r("stderr.log"),
            prov,
        )
    return {
        "status": "ordinary-valid-local-http-204-only",
        "packet": PACKET,
        "adapter": ADAPTER,
        "scope": SCOPE,
        "provenance": prov,
        "dependency": pip,
        "focused": tests,
        "cases": cases,
        "actual_records": 12,
        "raw_sha256": hashes(raw, sorted(expected)),
        "timing_or_persistence_credit": None,
    }


def collect_report(evidence, context, baseline, root, anchor):
    return validate_raw(
        evidence / RAW,
        provenance(baseline, root, anchor, context),
        validate_pip(read(evidence / PIP), read(evidence / CHECK)),
    )


def verify_influx_precision(evidence, context, baseline, root, anchor):
    actual = collect_report(evidence, context, baseline, root, anchor)
    need(
        json.loads(read(evidence / RECEIPT)) == actual,
        "Precision receipt differs from independent raw readback",
    )
    return actual
