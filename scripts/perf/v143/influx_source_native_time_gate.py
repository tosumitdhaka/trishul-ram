"""Independent A0267 physical-output receipt gate; stdlib only, no optional SDK import."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need
from recipes import INFLUX_SOURCE_NATIVE_TIME as ADAPTER
from recipes import INFLUX_SOURCE_PACKET as PACKET
from recipes import INFLUX_SOURCE_SCOPE as SCOPE

LABEL = "influx-source-native-time"
RECEIPT = LABEL + "-complete.json"
SDK_VERSION = "1.50.0"
SDK_WHEEL_SHA = "f172975cf7f0c95bfe74f288b31273393b164d2c58a948de55497d9956ab49be"
SOURCE = "tram/connectors/influxdb/source.py"
TEST = "tests/unit/test_influxdb_source_native_timestamps.py"
OLD = "9f3ac220ab196bc02fab30a333cca025b2d180fb"
REVIEWED = {
    SOURCE: (
        "d64a04cf0741e803b2a49a2feec05ba3cd9105ef",
        "8c11fd5c26ef0e0db919a16b1eebed74e54d0f41d7ccfcfcf5bf195815d5967e",
    ),
    TEST: (
        "a2b3091991b36a940e2b8149428898ec45b8f939",
        "ef13c5cf69ce5af20ced9994d276336eacfcd065a48fc9765fbae2f0e63617ac",
    ),
}
# Separately reviewed deterministic ordinary-CI test maintenance; not A0267 credit.
MAINTENANCE_PATH = "tests/unit/test_executor.py"
MAINTENANCE_OLD = (
    "81e6bbd6db20ad9c4e28be9e0f2a2137d7005224",
    "a844960ee3bc3059f5ab3b6815b4028ddc692979cfaee29f65ce6eda50912e09",
)
MAINTENANCE_NEW = (
    "cc4ea126a6ec3b8456d418a88172331001b71070",
    "76445634604bef09c230782ebc15f47d06ab9b24e4f54d5cda9e77205c0c8125",
)
RUNTIME = (
    SOURCE,
    "tram/cli/main.py",
    "tram/connectors/local/sink.py",
    "tram/connectors/file_sink_common.py",
    "tram/serializers/json_serializer.py",
    "tram/pipeline/executor.py",
    "tram/pipeline/loader.py",
    "tram/models/pipeline.py",
)
HARNESS = (
    "case_influx_source_native_time.py",
    "influx_source_native_time_gate.py",
    "influx_source_native_time_probe.py",
    "test_influx_source_native_time_adapter.py",
)
SIDES = ("baseline", "candidate")
ARMS = ("primitive", "timestamp")
NODES = {
    "test_real_sdk_source_preserves_typed_rows_and_close[primitive]",
    "test_real_sdk_source_preserves_typed_rows_and_close[native-timestamps]",
    "test_cli_real_flux_source_to_local_json[primitive]",
    "test_cli_real_flux_source_to_local_json[native-timestamps]",
    "test_datetime_json_default_retains_stdlib_type_error[naive-datetime]",
    "test_datetime_json_default_retains_stdlib_type_error[arbitrary-object]",
}
PLAIN_SHA = "33866e4f2086d8e9dd6096d38b6d4ae4bbac6dbfe677724d34b840d296d71bfc"
TIME_SHA = "c6b00400202b89754fd3201adf26fba6fb445179041cdacf3d3c6a7f3f2cff3c"
WIRE_SHA = {
    "primitive": "8fbf436056391e16215435115ada22b9283b2958cb947009266e3df61213a6ad",
    "timestamp": "987d971c0e7d18b8ce6439d74fc82c7c2d066ec52c530f7faad918d852d3debc",
}
ERROR = "InfluxDB query failed: Object of type datetime is not JSON serializable"


def read(path):
    need(
        path.is_file() and not path.is_symlink(),
        "missing/nonregular Influx source receipt: " + str(path),
    )
    return path.read_bytes()


def get(path):
    return json.loads(read(path))


def put(path, value):
    with path.open("x") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def typed(value):
    # Dict order is part of the source JSON contract; bool != integer.
    if type(value) is dict:
        return "dict", [(key, typed(v)) for key, v in value.items()]
    if type(value) is list:
        return "list", [typed(v) for v in value]
    return type(value).__name__, value


def rows(arm):
    plain = [
        {
            "result": "_result",
            "table": 0,
            "_measurement": "synthetic_sensor",
            "_field": "temp",
            "_value": 22.25,
            "healthy": True,
            "sensor": "alpha",
            "sequence": 0,
        },
        {
            "result": "_result",
            "table": 0,
            "_measurement": "synthetic_sensor",
            "_field": "temp",
            "_value": 18.5,
            "healthy": False,
            "sensor": "alpha",
            "sequence": 1,
        },
        {
            "result": "_result",
            "table": 1,
            "_measurement": "synthetic_sensor",
            "_field": "humidity",
            "_value": 51.25,
            "healthy": True,
            "sensor": "beta",
            "sequence": 2,
        },
    ]
    if arm == "timestamp":
        plain[0].update(
            _time="2026-01-02T03:04:05.123456+00:00",
            observed_at="2026-01-02T09:04:05.500000+05:30",
            timestamp_text="2026-01-02T03:04:05.123456Z",
        )
        plain[1].update(
            _time="2026-01-02T03:04:06+00:00",
            observed_at="2026-01-01T22:04:06-05:00",
            timestamp_text="2026-01-02T03:04:06Z",
        )
        plain[2].update(
            _time="2026-01-02T08:34:07+05:30",
            observed_at="2026-01-02T03:04:07+00:00",
            timestamp_text="2026-01-02T08:34:07+05:30",
        )
    return plain


def expected_bytes(arm):
    raw = json.dumps(rows(arm)).encode()
    need(
        (len(raw), digest(raw)) == ((474, PLAIN_SHA) if arm == "primitive" else (872, TIME_SHA)),
        "independent Influx expected bytes drift",
    )
    return raw


def query(arm):
    columns = list(rows(arm)[0])[2:]
    return (
        'from(bucket: "synthetic") |> range(start: -1h)'
        ' |> filter(fn: (r) => r._measurement == "synthetic_sensor")'
        " |> keep(columns: [" + ",".join(map(json.dumps, columns)) + "])"
    )


def wire_receipt(arm, wire, requests):
    need(digest(wire) == WIRE_SHA[arm], "Influx raw valid annotated CSV fixture drift")
    body = {
        "extern": {"imports": [], "body": []},
        "query": query(arm),
        "dialect": {
            "header": True,
            "delimiter": ",",
            "annotations": ["datatype", "group", "default"],
            "commentPrefix": "#",
            "dateTimeFormat": "RFC3339",
        },
    }
    expected = {
        "response_bytes": len(wire),
        "response_sha256": digest(wire),
        "status": 200,
        "requests": [["/api/v2/query?org=offline-synthetic", body]] * 3,
    }
    need(
        typed(requests) == typed(expected),
        "Influx query/three actual normal request receipts drift",
    )


def config(folder, arm, port):
    return {
        "version": "1",
        "pipeline": {
            "name": "influx-source-check",
            "enabled": False,
            "schedule": {"type": "manual"},
            "source": {
                "type": "influxdb",
                "url": f"http://127.0.0.1:{port}",
                "org": "offline-synthetic",
                "token": "fictional-fixture",
                "query": query(arm),
                "timeout": 4,
            },
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "sinks": [
                {
                    "type": "local",
                    "path": str(folder / "out"),
                    "file_mode": "single",
                    "filename_template": "checked.json",
                }
            ],
            "on_error": "abort",
        },
    }


def refs(root):
    need(
        Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root.resolve()
        and not git(root, "status", "--porcelain", "--untracked-files=all"),
        "dirty/wrong Influx source checkout",
    )
    return [git(root, "rev-parse", name) for name in ("HEAD", "HEAD^{tree}")]


def provenance(d, baseline, candidate, anchor):
    paths = {"baseline": baseline, "candidate": candidate, "anchor": anchor}
    observed = {k: refs(p) for k, p in paths.items()}
    need(
        observed
        == {
            "baseline": [d["baseline"], d["baseline_tree"]],
            "candidate": [d["merge"], d["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "Influx source exact-tree context differs",
    )
    need(
        d["mode"] in ("child", "parent")
        and ADAPTER in d["active_adapters"]
        and d["packet_scopes"][ADAPTER] == {"packet": PACKET, "scope": SCOPE},
        "unselected Influx source native time scope",
    )
    need(
        (d["registered_work"] == [PACKET] and d["baseline"] == d["base"])
        if d["mode"] == "child"
        else d["baseline"] == PIN,
        "wrong Influx source baseline or registered packet",
    )
    for label in ("baseline", "anchor"):
        need(
            git(paths[label], "rev-parse", "HEAD:" + SOURCE) == OLD,
            "unreviewed baseline Influx source",
        )
    for path, (blob, sha) in REVIEWED.items():
        need(
            git(candidate, "rev-parse", "HEAD:" + path) == blob
            and digest(read(candidate / path)) == sha,
            "reviewed Influx product/test blob drift",
        )
    maintenance = {}
    for label, path in paths.items():
        expected = MAINTENANCE_NEW if label == "candidate" else MAINTENANCE_OLD
        identity = (
            git(path, "rev-parse", "HEAD:" + MAINTENANCE_PATH),
            digest(read(path / MAINTENANCE_PATH)),
        )
        need(identity == expected, "unreviewed ordinary-CI test maintenance drift")
        maintenance[label] = {"blob": identity[0], "sha256": identity[1]}
    imports = {k: {f: digest(read(p / f)) for f in RUNTIME} for k, p in paths.items()}
    if d["mode"] == "child":
        need(
            all(imports["baseline"][f] == imports["candidate"][f] for f in RUNTIME if f != SOURCE),
            "unrelated immediate Influx runtime drift",
        )
    harness = {f: digest(read(candidate / "scripts/perf/v143" / f)) for f in HARNESS}
    need(
        all(d["harness_files_sha256"].get(f) == h for f, h in harness.items()),
        "Influx harness digest drift",
    )
    return {
        "refs": observed,
        "runtime_sha256": imports,
        "product_sha256": {p: h for p, (_, h) in REVIEWED.items()},
        "ordinary_ci_test_maintenance": {
            "path": MAINTENANCE_PATH,
            "identity": maintenance,
            "A0267_credit": False,
        },
        "harness_sha256": harness,
        "context_sha256": digest(json.dumps(d, sort_keys=True).encode()),
    }


def pip_receipt(ev, anchor):
    report = get(ev / (LABEL + "-pip.json"))
    need(
        report.get("version") == "1"
        and report.get("environment", {}).get("python_version") == "3.13"
        and bool(report.get("pip_version"))
        and type(report.get("install")) is list,
        "wrong Influx pip report",
    )
    chosen = [
        e
        for e in report["install"]
        if e.get("metadata", {}).get("name", "").lower() in {"tram", "influxdb-client"}
    ]
    need(
        len(chosen) == 2
        and {e["metadata"]["name"].lower() for e in chosen} == {"tram", "influxdb-client"},
        "missing or duplicate pinned Influx installation",
    )
    pkgs = {e["metadata"]["name"].lower(): e for e in chosen}
    tram, sdk = pkgs["tram"], pkgs["influxdb-client"]
    need(
        tram["metadata"]["version"] == "1.14.2"
        and tram.get("requested") is True
        and tram.get("is_direct") is True
        and {"dev", "influxdb"} <= set(tram.get("requested_extras", []))
        and set(tram.get("requested_extras", [])) <= {"dev", "influxdb", "metrics", "snmp"},
        "wrong Influx pinned TRAM dependency profile",
    )
    uri = urlparse(tram["download_info"]["url"])
    pkg = Path(unquote(uri.path)).resolve()
    need(
        uri.scheme == "file" and not uri.netloc and pkg == ev.parent.resolve() / (LABEL + "-pkg"),
        "wrong pinned Influx source package path",
    )
    for f in (*RUNTIME, "pyproject.toml"):
        need(read(pkg / f) == read(anchor / f), "pinned Influx installation source differs: " + f)
    sdk_hash = sdk.get("download_info", {}).get("archive_info", {}).get("hashes", {}).get("sha256")
    need(
        sdk["metadata"]["version"] == SDK_VERSION
        and sdk.get("requested") is True
        and sdk.get("is_yanked") is False
        and sdk_hash == SDK_WHEEL_SHA,
        "wrong pinned Influx SDK report/hash",
    )
    need(
        read(ev / (LABEL + "-pip-check.log")).strip() == b"No broken requirements found.",
        "missing successful Influx pip check",
    )
    return {
        "python": report["environment"]["python_full_version"],
        "sdk_version": SDK_VERSION,
        "wheel_sha256": sdk_hash,
        "pip_sha256": digest(read(ev / (LABEL + "-pip.json"))),
        "check_sha256": digest(read(ev / (LABEL + "-pip-check.log"))),
    }


def sdk_oracle(ev, pip):
    venv = ev.parent.resolve() / (LABEL + "-venv")
    mod = venv / "lib/python3.13/site-packages/influxdb_client/__init__.py"
    return {
        "version": SDK_VERSION,
        "python": pip["python"],
        "prefix": str(venv),
        "executable": str(venv / "bin/python"),
        "module": str(mod.resolve()),
        "distribution_module": str(mod.resolve()),
        "module_sha256": digest(read(mod)),
    }


def junit(data):
    root = ET.fromstring(data)
    suites = list(root.iter("testsuite"))
    cases = list(root.iter("testcase"))
    need(
        len(suites) == 1
        and all(
            suites[0].get(k) == v
            for k, v in (("tests", "6"), ("errors", "0"), ("failures", "0"), ("skipped", "0"))
        ),
        "wrong exact Influx JUnit count",
    )
    need(
        len(cases) == 6
        and {c.get("name") for c in cases} == NODES
        and all(
            c.get("classname") == "tests.unit.test_influxdb_source_native_timestamps"
            and not any(c.find(k) is not None for k in ("failure", "error", "skipped"))
            for c in cases
        ),
        "wrong, failed, duplicate or skipped exact Influx test identity",
    )
    return sorted(NODES)


def direct_contract(data, side, arm, expected_imports, sdk):
    expected = rows(arm)
    types = [
        {
            k: "datetime.datetime"
            if arm == "timestamp" and k in {"_time", "observed_at"}
            else "builtins." + type(v).__name__
            for k, v in row.items()
        }
        for row in expected
    ]
    need(
        typed(data["native_rows"]) == typed(expected)
        and typed(data["native_types"]) == typed(types)
        and typed(data["table_lengths"]) == typed([2, 1]),
        "Influx native typed rows/table order drift",
    )
    need(
        data["imports"] == expected_imports and data["sdk"] == sdk,
        "Influx direct SDK/import identity drift",
    )
    need(data["normal_close_events"] == ["call", "return"], "Influx normal client close differs")
    red = side == "baseline" and arm == "timestamp"
    if red:
        err = data["error"]
        need(
            data["source_items"] == []
            and err["class"] == "SourceError"
            and err["cause"] == "TypeError"
            and err["message"] == ERROR
            and "json.dumps(records)" in err["traceback"]
            and ERROR in err["traceback"],
            "wrong baseline Influx valid timestamp failure",
        )
    else:
        need(
            data["error"] is None
            and typed(data["source_items"])
            == typed(
                [
                    {
                        "raw": expected_bytes(arm).decode(),
                        "data": expected,
                        "meta": {"source_query": query(arm), "row_count": 3},
                    }
                ]
            ),
            "Influx source item JSON/meta/order drift",
        )


def cli_contract(side, arm, rc, console, files):
    red = side == "baseline" and arm == "timestamp"
    log = " ".join(console.decode().split())
    if red:
        need(
            type(rc) is int and rc == 1 and not files and ERROR in log and "Completed:" not in log,
            "wrong baseline Influx CLI timestamp failure/output",
        )
    else:
        need(
            type(rc) is int
            and rc == 0
            and files == {"checked.json": expected_bytes(arm)}
            and log.count("Completed: 3 records in, 3 out, 0 skipped") == 1
            and "Failed:" not in log,
            "wrong Influx CLI counters/physical bytes",
        )
    return {
        "cli_rc": rc,
        "physical_rows": 0 if red else 3,
        "files": {k: {"bytes": len(b), "sha256": digest(b)} for k, b in files.items()},
    }


def verify_case(folder, side, arm, expected_imports, sdk):
    need(folder.is_dir() and not folder.is_symlink(), "missing Influx raw case")
    names = {
        "fixture.csv",
        "pipeline.yaml",
        "direct.json",
        "requests.json",
        "cli-imports.json",
        "result.json",
        "cli.stdout",
        "cli.stderr",
        "probe.log",
        "out",
    }
    need({p.name for p in folder.iterdir()} == names, "wrong Influx raw case census")
    wire_receipt(arm, read(folder / "fixture.csv"), get(folder / "requests.json"))
    direct = get(folder / "direct.json")
    direct_contract(direct, side, arm, expected_imports, sdk)
    process = get(folder / "result.json")
    port = process["port"]
    need(
        type(port) is int
        and 0 < port < 65536
        and process["listener_closed"] is True
        and type(process["probe_pid"]) is int
        and process["probe_pid"] > 0
        and type(process["cli_pid"]) is int
        and process["cli_pid"] > 0
        and process["probe_pid"] != process["cli_pid"],
        "invalid Influx ordinary process/fixture receipt",
    )
    need(
        typed(get(folder / "pipeline.yaml")) == typed(config(folder, arm, port)),
        "wrong Influx synthetic CLI config",
    )
    # JSON text is a strict YAML subset; exact source/sink addresses are independently checked.
    need(
        get(folder / "cli-imports.json") == {"imports": expected_imports, "sdk": sdk},
        "actual Influx CLI imported wrong source or SDK",
    )
    out = folder / "out"
    need(out.is_dir() and not out.is_symlink(), "missing Influx output directory")
    files = {p.name: read(p) for p in out.iterdir()}
    log = read(folder / "cli.stdout") + read(folder / "cli.stderr")
    need(
        process["stdout_sha256"] == digest(read(folder / "cli.stdout"))
        and process["stderr_sha256"] == digest(read(folder / "cli.stderr")),
        "Influx console receipt drift",
    )
    result = cli_contract(side, arm, process["cli_rc"], log, files)
    return {
        **result,
        "source_items": len(direct["source_items"]),
        "sdk_rows": 3,
        "table_lengths": [2, 1],
        "normal_closes": 1,
        "probe_pid": process["probe_pid"],
        "cli_pid": process["cli_pid"],
    }


def verify_raw(ev, d, baseline, candidate, anchor):
    raw = ev / LABEL
    proven = provenance(d, baseline, candidate, anchor)
    pip = pip_receipt(ev, anchor)
    sdk = sdk_oracle(ev, pip)
    need(
        raw.is_dir()
        and not raw.is_symlink()
        and {p.name for p in raw.iterdir()}
        == {*SIDES, "focused.xml", "pytest.log", "focused-imports.json"},
        "wrong raw Influx qualifier root census",
    )
    focused = get(raw / "focused-imports.json")
    need(
        focused == {"imports": proven["runtime_sha256"]["candidate"], "sdk": sdk},
        "Influx focused import identity",
    )
    identities = junit(read(raw / "focused.xml"))
    cases = {}
    pids = []
    for side in SIDES:
        folder = raw / side
        need(
            folder.is_dir()
            and not folder.is_symlink()
            and {p.name for p in folder.iterdir()} == set(ARMS),
            "wrong Influx qualification arms",
        )
        for arm in ARMS:
            label = side + "-" + arm
            cases[label] = verify_case(folder / arm, side, arm, proven["runtime_sha256"][side], sdk)
            pids.extend((cases[label]["probe_pid"], cases[label]["cli_pid"]))
    need(len(pids) == len(set(pids)) == 8, "missing or reused Influx actual process receipts")
    paths = sorted(raw.rglob("*"))
    need(
        all(not p.is_symlink() and (p.is_dir() or p.is_file()) for p in paths),
        "aliased/special Influx evidence",
    )
    return {
        "status": "partial-ordinary-native-aware-timestamp-json-only",
        "packet": PACKET,
        "adapter": ADAPTER,
        "provenance": proven,
        "pip": pip,
        "focused_nodes": identities,
        "actual_cases": cases,
        "raw_sha256": {
            p.relative_to(raw).as_posix(): digest(read(p)) for p in paths if p.is_file()
        },
        "timing_or_speed_credit": None,
    }


def verify_influx_source_native_time(ev, d, baseline, candidate, anchor):
    observed = verify_raw(ev, d, baseline, candidate, anchor)
    need(get(ev / RECEIPT) == observed, "Influx completion raw/readback drift")
    return observed
