"""Independent ordinary WS clean-close evidence reader. No SDK import."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

import yaml
from guard import PIN, TREE, digest, git, need
from recipes import WS_CLEAN_EOF, WS_CLEAN_EOF_PACKET, WS_CLEAN_EOF_SCOPE

PACKET = WS_CLEAN_EOF_PACKET
ADAPTER = WS_CLEAN_EOF
FOCUSED = "tests/unit/test_websocket_normal_close.py"
EXISTING = "tests/unit/test_websocket_connectors.py"
SOURCE = "tram/connectors/websocket/source.py"
OLD = "6ad57fdd095132bfdcbbc66c9f2649b369f4adb3"
REVIEWED = {
    SOURCE: "9ca55afa7f125067947b6a58ff2c37b17ef85ee7",
    FOCUSED: "b0cbe4bcec734b57801cf67557fa1ccd8e0e5377",
}
RUNTIME = (
    SOURCE,
    "tram/connectors/bridge.py",
    "tram/core/config.py",
    "tram/connectors/local/source.py",
    "tram/connectors/local/sink.py",
    "tram/connectors/file_sink_common.py",
    "tram/serializers/json_serializer.py",
    "tram/pipeline/executor.py",
    "tram/pipeline/loader.py",
    "tram/models/pipeline.py",
    "tram/cli/main.py",
)
HARNESS = (
    "case_ws_clean_eof.py",
    "ws_clean_eof_probe.py",
    "ws_clean_eof_gate.py",
    "test_ws_clean_eof_adapter.py",
)
SIDES = ("baseline", "candidate", "anchor")
SDK_VERSION = "14.2"
RECEIPT = "ws-clean-eof-complete.json"
CASES = {
    "baseline": {"ws-three": (3, "ws", True), "local-three": (3, "local", False)},
    "candidate": {
        "ws-empty": (0, "ws", False),
        "ws-three": (3, "ws", False),
        "ws-eight": (8, "ws", False),
        "local-three": (3, "local", False),
    },
    "anchor": {"ws-three": (3, "ws", True), "local-three": (3, "local", False)},
}
NODES = {
    ("tests.unit.test_websocket_normal_close", n)
    for n in (
        "test_non_reconnecting_normal_close_completes[empty]",
        "test_non_reconnecting_normal_close_completes[three]",
        "test_non_reconnecting_normal_close_completes[finite-paced]",
        "test_finite_local_pipeline_control",
    )
} | {
    ("tests.unit.test_websocket_connectors", n)
    for n in (
        "test_websocket_source_missing_dep",
        "test_websocket_source_config_defaults",
        "test_websocket_source_config_custom",
        "test_websocket_sink_missing_dep",
        "test_websocket_sink_config_defaults",
        "test_websocket_sink_write_calls_asyncio_run",
    )
}


def encode(x):
    return json.dumps(x, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def read(path):
    need(path.is_file() and not path.is_symlink(), "missing/nonregular WS evidence: " + str(path))
    return path.read_bytes()


def put(path, x):
    with path.open("xb") as out:
        out.write(encode(x))


def typed(x):
    if type(x) is dict:
        return ("dict", [(key, typed(v)) for key, v in x.items()])
    if type(x) is list:
        return ("list", [typed(v) for v in x])
    return (type(x).__name__, x)


def rows(n):
    return [{"id": i, "reading": 18 + i + int(i >= 2), "sensor": "sample"} for i in range(n)]


def names(n, transport):
    return [
        f"item.{i + 1:05d}.json" if transport == "ws" else f"item.{i}.00001.json" for i in range(n)
    ]


def config(case, transport, port):
    source = (
        {"type": "websocket", "url": f"ws://127.0.0.1:{port}/samples", "reconnect": False}
        if transport == "ws"
        else {"type": "local", "path": str(case / "input"), "file_pattern": "*.json"}
    )
    return {
        "version": "1",
        "pipeline": {
            "name": "finite-rows",
            "enabled": False,
            "schedule": {"type": "manual"},
            "source": source,
            "serializer_in": {"type": "json"},
            "serializer_out": {"type": "json"},
            "thread_workers": 1,
            "rate_limit_rps": 5,
            "sinks": [
                {
                    "type": "local",
                    "path": str(case / "out"),
                    "file_mode": "single",
                    "filename_template": "item.{part}.json"
                    if transport == "ws"
                    else "item.{source_stem}.{part}.json",
                }
            ],
            "on_error": "abort",
        },
    }


def source_refs(root):
    need(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root, "wrong WS source root")
    need(not git(root, "status", "--porcelain", "--untracked-files=all"), "dirty WS source")
    return [git(root, "rev-parse", k) for k in ("HEAD", "HEAD^{tree}")]


def checked_context(baseline, candidate, anchor, d):
    paths = dict(zip(SIDES, (p.resolve() for p in (baseline, candidate, anchor)), strict=True))
    refs = {side: source_refs(root) for side, root in paths.items()}
    need(
        refs
        == {
            "baseline": [d["baseline"], d["baseline_tree"]],
            "candidate": [d["merge"], d["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "wrong WS ref/tree",
    )
    need(
        d["mode"] in {"child", "parent"}
        and ADAPTER in d["active_adapters"]
        and d.get("packet_scopes", {}).get(ADAPTER)
        == {"packet": PACKET, "scope": WS_CLEAN_EOF_SCOPE},
        "wrong WS scope",
    )
    if d["mode"] == "child":
        need(d["registered_work"] == [PACKET] and d["base"] == d["baseline"], "wrong WS child")
    else:
        need(refs["baseline"] == refs["anchor"], "wrong WS release baseline")
    for file, blob in REVIEWED.items():
        need(
            git(candidate, "hash-object", str(candidate / file)) == blob,
            "reviewed WS source/test drift",
        )
    for side in ("baseline", "anchor"):
        root = paths[side]
        need(
            git(root, "hash-object", str(root / SOURCE)) == OLD and not (root / FOCUSED).exists(),
            "old WS source/test preimage changed",
        )
    runtime = {side: {f: digest(read(root / f)) for f in RUNTIME} for side, root in paths.items()}
    if d["mode"] == "child":
        need(
            all(runtime["baseline"][f] == runtime["candidate"][f] for f in RUNTIME if f != SOURCE),
            "unrelated immediate WS runtime changed",
        )
    existing = {side: digest(read(root / EXISTING)) for side, root in paths.items()}
    need(len(set(existing.values())) == 1, "existing WS focused tests drift")
    h = {f: digest(read(candidate / "scripts/perf/v143" / f)) for f in HARNESS}
    need(
        all(d["harness_files_sha256"].get(f) == v for f, v in h.items()), "WS adapter digest drift"
    )
    return {
        "refs": refs,
        "runtime_sha256": runtime,
        "existing_tests_sha256": existing,
        "product_sha256": {f: digest(read(candidate / f)) for f in REVIEWED},
        "harness_sha256": h,
        "context_sha256": digest(json.dumps(d, sort_keys=True).encode()),
    }


def pip_receipt(ev, anchor):
    data = json.loads(read(ev / "ws-pip.json"))
    need(
        data.get("version") == "1"
        and data.get("environment", {}).get("python_version") == "3.13"
        and bool(data.get("pip_version"))
        and type(data.get("install")) is list,
        "wrong genuine WS pip report",
    )
    entries = [
        x
        for x in data["install"]
        if x.get("metadata", {}).get("name", "").lower() in {"tram", "websockets"}
    ]
    need(
        len(entries) == 2
        and {x["metadata"]["name"].lower() for x in entries} == {"tram", "websockets"},
        "missing/duplicate WS pinned package installation",
    )
    tram, ws = sorted(entries, key=lambda x: x["metadata"]["name"].lower())
    need(
        tram["metadata"]["version"] == "1.14.2"
        and tram.get("requested") is True
        and tram.get("is_direct") is True
        and {"dev", "websocket"} <= set(tram.get("requested_extras", [])),
        "wrong pinned TRAM dependency profile",
    )
    uri = urlparse(tram["download_info"]["url"])
    pkg = Path(unquote(uri.path)).resolve()
    need(
        uri.scheme == "file"
        and not uri.netloc
        and pkg.parent == ev.parent.resolve()
        and pkg.is_dir(),
        "wrong pinned source package archive",
    )
    for f in (*RUNTIME, "pyproject.toml"):
        need(read(pkg / f) == read(anchor / f), "pinned installation source differs: " + f)
    ws_hash = (
        ws.get("download_info", {}).get("archive_info", {}).get("hashes", {}).get("sha256", "")
    )
    need(
        ws["metadata"]["version"] == SDK_VERSION
        and ws.get("requested") is True
        and ws.get("is_yanked") is False
        and bool(re.fullmatch("[0-9a-f]{64}", ws_hash)),
        "wrong installed WS SDK report",
    )
    need(
        read(ev / "ws-pip-check.log").strip() == b"No broken requirements found.",
        "missing successful WS pip check",
    )
    return {
        "python": data["environment"]["python_full_version"],
        "ws_version": SDK_VERSION,
        "pip_sha256": digest(read(ev / "ws-pip.json")),
        "check_sha256": digest(read(ev / "ws-pip-check.log")),
    }


def sdk_oracle(value, ev, pip):
    venv = ev.parent.resolve() / "ws-venv"
    mod = venv / "lib/python3.13/site-packages/websockets/__init__.py"
    # No importing the optional SDK into the standard or other qualifier venv.
    want = {
        "version": SDK_VERSION,
        "python": pip["python"],
        "prefix": str(venv),
        "executable": str(venv / "bin/python"),
        "module": str(mod.resolve()),
        "distribution_module": str(mod.resolve()),
        "module_sha256": digest(read(mod)),
    }
    need(value == want, "wrong WS SDK path/version/import receipt")
    return want


def junit_census(data):
    doc = ET.fromstring(data)
    suites = list(doc.iter("testsuite"))
    need(
        len(suites) == 1
        and all(
            suites[0].get(k) == v
            for k, v in (("tests", "10"), ("errors", "0"), ("failures", "0"), ("skipped", "0"))
        ),
        "focused WS test counts/skips drift",
    )
    cases = list(doc.iter("testcase"))
    found = [(x.get("classname"), x.get("name")) for x in cases]
    need(
        len(found) == len(set(found)) == 10
        and set(found) == NODES
        and all(not list(x) for x in cases),
        "wrong focused WS node census",
    )
    return sorted([list(x) for x in found])


def physical(case, n, transport):
    path = case / "out"
    want = names(n, transport)
    need(
        path.is_dir() and not path.is_symlink() and sorted(p.name for p in path.iterdir()) == want,
        "wrong physical WS file census",
    )
    seen = []
    for row, name in zip(rows(n), want, strict=True):
        data = read(path / name)
        need(
            typed(json.loads(data)) == typed([row]) and data == encode([row]),
            "wrong physical WS typed row/order/bytes",
        )
        seen.append({"name": name, "sha256": digest(data), "bytes": len(data)})
    return seen


def check_case(case, side, name, imports, ev, pip):
    n, transport, old = CASES[side][name]
    result = json.loads(read(case / "result.json"))
    cli = json.loads(read(case / "cli-imports.json"))
    need(
        cli.get("imports") == imports
        and set(cli) == {"imports", "sdk", "bridge_limits"}
        and cli["bridge_limits"] == [2, 16777216],
        "wrong actual WS CLI source imports",
    )
    sdk_oracle(cli["sdk"], ev, pip)
    sdk_oracle(result["sdk"], ev, pip)
    need(read(case / "input.json") == encode(rows(n)), "wrong WS raw input")
    events = result["events"]
    need(
        type(events) is list
        and all(type(x["ns"]) is int and x["ns"] >= 0 for x in events)
        and [x["ns"] for x in events] == sorted(x["ns"] for x in events),
        "WS event clock/order drift",
    )
    port = None
    if transport == "ws":
        kinds = ["listener", "accepted", *(["sent"] * n), "closed", "observation", "reaped"]
        need([x["kind"] for x in events] == kinds, "WS handshake/send/cleanup event census drift")
        port = events[0]["port"]
        need(
            events[0]["host"] == "127.0.0.1"
            and type(port) is int
            and 0 < port < 65536
            and events[1]["host"] == "127.0.0.1",
            "wrong WS loopback endpoint",
        )
        for sent, row in zip(events[2 : 2 + n], rows(n), strict=True):
            need(
                sent["id"] == row["id"]
                and sent["sha256"] == digest(encode(row))
                and sent["bytes"] == len(encode(row)),
                "wrong WS sent ordinary frame",
            )
        closed = events[2 + n]
        need(
            closed["code"] == closed["sent"] == closed["received"] == 1000
            and closed["reason"] == "fixture complete",
            "wrong normal close handshake",
        )
        deadline = 4 if old else 5
        elapsed = events[-2]["ns"] - closed["ns"]
        need(
            result["deadline_seconds"] == deadline and events[-2]["deadline_seconds"] == deadline,
            "wrong bounded WS observation",
        )
        need(
            (4_000_000_000 <= elapsed <= 8_000_000_000) if old else 0 <= elapsed < 5_000_000_000,
            "wrong WS deadline/natural observation",
        )
        need(
            result["connections"] == 1 and result["listener_closed"] is True,
            "WS listener cleanup drift",
        )
    else:
        need(
            [x["kind"] for x in events] == ["local-start", "observation", "reaped"]
            and result["connections"] == 0
            and result["listener_closed"] is None
            and result["deadline_seconds"] == 15
            and 0 <= events[-2]["ns"] - events[0]["ns"] < 15_000_000_000,
            "wrong Local control observation",
        )
        inp = case / "input"
        need(
            inp.is_dir()
            and not inp.is_symlink()
            and sorted(p.name for p in inp.iterdir()) == [f"{i}.json" for i in range(n)],
            "wrong Local input census",
        )
        need(
            all(read(inp / f"{r['id']}.json") == encode(r) for r in rows(n)),
            "wrong Local raw inputs",
        )
    need(
        typed(yaml.safe_load(read(case / "pipeline.yaml"))) == typed(config(case, transport, port)),
        "wrong WS/Local raw config/endpoint",
    )
    files = physical(case, n, transport)
    need(
        result["before_cleanup"] == files == result["after_cleanup"],
        "physical WS output receipt mismatch",
    )
    need(
        result["post_close_timeout"] is old
        and result["natural_rc"] == (None if old else 0)
        and events[-2]["natural_rc"] == result["natural_rc"]
        and result["cleanup_signal"] == ("terminate" if old else None)
        and result["reaped_rc"] == (-15 if old else 0)
        and events[-1]["reaped_rc"] == result["reaped_rc"]
        and events[-1]["cleanup_signal"] == result["cleanup_signal"],
        "false WS natural exit/owned cleanup receipt",
    )
    log = read(case / "console.log")
    if old:
        need(
            b"Completed:" not in log and b"Failed:" not in log and b"Batch run failed" not in log,
            "old bounded live case had terminal result",
        )
    else:
        need(
            log.count(f"Completed: {n} records in, {n} out, 0 skipped".encode()) == 1
            and b"Failed:" not in log
            and b"Batch run failed" not in log,
            "wrong terminal WS counters",
        )
    return {"rows": n, "files": files, "natural_rc": result["natural_rc"], "bounded_old_live": old}


def verify_raw(ev, provenance, anchor):
    raw = ev / "ws-clean-eof"
    need(raw.is_dir() and not raw.is_symlink(), "missing raw WS qualification")
    pip = pip_receipt(ev, anchor)
    need(
        {x.name for x in raw.iterdir()}
        == {*SIDES, "pytest.xml", "pytest.log", "pytest-imports.json"},
        "wrong raw WS root census",
    )
    nodes = junit_census(read(raw / "pytest.xml"))
    focused = json.loads(read(raw / "pytest-imports.json"))
    need(
        set(focused) == {"imports", "sdk", "bridge_limits"}
        and focused["bridge_limits"] == [2, 16777216]
        and focused["imports"] == provenance["runtime_sha256"]["candidate"],
        "focused WS actual import mismatch",
    )
    sdk_oracle(focused["sdk"], ev, pip)
    result = {}
    for side, cases in CASES.items():
        folder = raw / side
        need(
            folder.is_dir()
            and not folder.is_symlink()
            and {p.name for p in folder.iterdir()} == set(cases),
            "wrong raw WS case census",
        )
        result[side] = {}
        for name, (_, transport, _) in cases.items():
            case = folder / name
            expected = {
                "input.json",
                "pipeline.yaml",
                "out",
                "cli-imports.json",
                "result.json",
                "console.log",
                "probe.log",
            }
            if transport == "local":
                expected.add("input")
            need(
                case.is_dir()
                and not case.is_symlink()
                and {p.name for p in case.iterdir()} == expected,
                "wrong raw WS case files",
            )
            result[side][name] = check_case(
                case, side, name, provenance["runtime_sha256"][side], ev, pip
            )
    for name in ("ws-three", "local-three"):
        need(
            result["baseline"][name]["files"]
            == result["candidate"][name]["files"]
            == result["anchor"][name]["files"],
            "WS equal-work physical bytes drift",
        )
    paths = sorted(raw.rglob("*"))
    need(
        all(not p.is_symlink() and (p.is_file() or p.is_dir()) for p in paths),
        "aliased WS raw evidence",
    )
    return {
        "status": "partial-normal-code1000-nonreconnecting-only",
        "packet": PACKET,
        "adapter": ADAPTER,
        "provenance": provenance,
        "pip": pip,
        "focused_nodes": nodes,
        "actual_cases": result,
        "raw_sha256": {
            p.relative_to(raw).as_posix(): digest(read(p)) for p in paths if p.is_file()
        },
        "timing_or_speed_credit": None,
    }
