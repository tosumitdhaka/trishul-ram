"""A1082: untimed, ordinary local sort policy/metadata qualification."""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import yaml
from guard import PIN, TREE, digest, git, need

HERE = Path(__file__).resolve().parent
PACKET = "SORT-POLICY"
SORT = "tram/transforms/sort.py"
GUIDE = "docs/transforms.md"
FOCUSED = "tests/unit/test_sort_policy_contract.py"
REVIEWED = {
    SORT: "ad11576000d527d0a3ae91965b140ba1583452af",
    GUIDE: "20fb2bf41ae0f992760a8b3d88fd844356a874e0",
    FOCUSED: "f67f5e006b1a4b11f77dbddc81cac2bc94b37b45",
}
OLD_SORT = "c2beea565b00c7ce5d6e33397e556d9161cd816b"
OLD_GUIDE = "49434abc7e41f43bef5d434a9981fa1059887016"
OLD_TEXT = "None values always sort before non-None values regardless of direction."
NEW_TEXT = (
    "At each sort field, a missing field is treated the same as JSON null. "
    "These sort before non-null values in ascending order (the default) and after them in descending order. "
    "Fields are compared in the order listed, all in the same direction. "
    "Rows whose full sort keys compare equal retain their input order."
)
SCOPE = "A1082 compatibility clarification only; no sort algorithm, config, or P13 speed change"
RECEIPT = "sort-policy-complete.json"
SIDES = ("baseline", "candidate", "anchor")
RUNTIME = (
    SORT,
    "tram/cli/main.py",
    "tram/api/routers/health.py",
    "tram/api/config_schema.py",
    "tram/models/pipeline.py",
    "tram/pipeline/loader.py",
    "tram/pipeline/executor.py",
    "tram/serializers/json_serializer.py",
    "tram/connectors/local/source.py",
    "tram/connectors/local/sink.py",
)
EXISTING = (
    "tests/unit/test_transforms_v3.py::TestSortTransform",
    "tests/unit/test_executor_stateful_w11.py::TestGlobalBatchTransforms::test_global_deduplicate_limit_sort_aggregate_operate_on_full_batch",
)
EXISTING_TESTS = {
    ("tests.unit.test_transforms_v3.TestSortTransform", n)
    for n in (
        "test_sort_ascending",
        "test_sort_descending",
        "test_sort_multi_field",
        "test_sort_none_values",
        "test_empty_fields_raises",
    )
} | {
    (
        "tests.unit.test_executor_stateful_w11.TestGlobalBatchTransforms",
        "test_global_deduplicate_limit_sort_aggregate_operate_on_full_batch",
    )
}
FOCUSED_TESTS = {
    ("tests.unit.test_sort_policy_contract", n)
    for n in (
        "test_null_missing_and_ties[default-asc]",
        "test_null_missing_and_ties[desc]",
        "test_secondary_keys_and_full_key_ties[asc]",
        "test_secondary_keys_and_full_key_ties[desc]",
        "test_sort_does_not_mutate_ordinary_records",
        "test_incomparable_non_null_values_still_raise[asc]",
        "test_incomparable_non_null_values_still_raise[desc]",
        "test_public_plugin_metadata_matches_existing_order",
    )
}


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def read(path):
    need(path.is_file() and not path.is_symlink(), "missing or nonregular evidence: " + path.name)
    return path.read_bytes()


def write(path, value):
    with path.open("xb") as out:
        out.write(value)


def put(path, value):
    write(path, encode(value))


def typed(x):
    if type(x) is dict:
        return ("object", [(k, typed(v)) for k, v in x.items()])
    if type(x) is list:
        return ("array", [typed(v) for v in x])
    return (type(x).__name__, x)


def row(i, **keys):
    return {"id": i, **keys, "payload": {"label": "Mé-" + i, "keep": [1, True, None]}}


def matrix():
    a = [
        row("a", key=3),
        row("b", key=None),
        row("c", key=1),
        row("d"),
        row("e", key=1),
        row("f", key=3),
    ]
    b = [
        row("a", group="ops", rank=None),
        row("b", group="dev", rank=2),
        row("c", group=None, rank=1),
        row("d", rank=2),
        row("e", group="ops", rank=2),
        row("f", group="dev", rank=2),
        row("g", group="ops"),
        row("h", group="dev", rank=1),
        row("i", rank=1),
    ]
    n = [
        row("a", key=1),
        row("b", key=1.0),
        row("c", key=True),
        row("d", key=0.5),
        row("e", key=False),
        row("f", key=0),
        row("g", key=None),
        row("h"),
    ]
    s = [row("a", key="alpha"), row("b", key="alpha"), row("c", key="zulu")]
    u = [row("a", key="same"), row("b", key="same"), row("c", key="same")]
    e = [row("a", key=7), row("b", key="red"), row("c", key=None)]
    # Hand-specified goldens: never use sorted or the program under test as the oracle.
    return {
        "one-default": (a, ["key"], None, "bdceaf"),
        "one-desc": (a, ["key"], True, "afcebd"),
        "multi-asc": (b, ["group", "rank"], False, "cidhbfage"),
        "multi-desc": (b, ["group", "rank"], True, "eagbfhdci"),
        "numeric-asc": (n, ["key"], False, "ghefdabc"),
        "numeric-desc": (n, ["key"], True, "abcdefgh"),
        "presorted-asc": (s, ["key"], False, "abc"),
        "presorted-desc": (s, ["key"], True, "cab"),
        "uniform-asc": (u, ["key"], False, "abc"),
        "uniform-desc": (u, ["key"], True, "abc"),
        "incomparable": (e, ["key"], True, None),
    }


def pipeline(fields, reverse):
    transform = {"type": "sort", "fields": fields}
    if reverse is not None:
        transform["reverse"] = reverse
    return {
        "version": "1",
        "pipeline": {
            "name": "sort-contract",
            "enabled": False,
            "schedule": {"type": "manual"},
            "source": {"type": "local", "path": "input", "file_pattern": "*.json"},
            "serializer_in": {"type": "json"},
            "transforms": [transform],
            "serializer_out": {"type": "json"},
            "sinks": [
                {
                    "type": "local",
                    "path": "output",
                    "filename_template": "sorted_{part}.json",
                    "file_mode": "single",
                }
            ],
            "on_error": "abort",
        },
    }


def ast_without_class_doc(data):
    tree = ast.parse(data)
    cls = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == "SortTransform")
    need(ast.get_docstring(cls) is not None, "sort class documentation missing")
    cls.body.pop(0)
    return ast.dump(tree, include_attributes=False)


def module_hashes(source):
    actual = {}
    for f in RUNTIME:
        mod = importlib.import_module(f.removesuffix(".py").replace("/", "."))
        path = Path(mod.__file__).resolve()
        need(path == source / f, "wrong imported source: " + f)
        actual[f] = digest(read(path))
    return actual


def snapshot(source):
    need(Path(git(source, "rev-parse", "--show-toplevel")).resolve() == source, "wrong source root")
    need(not git(source, "status", "--porcelain", "--untracked-files=all"), "dirty source")
    return [git(source, "rev-parse", key) for key in ("HEAD", "HEAD^{tree}")]


def checked_context(baseline, candidate, anchor, context):
    paths = dict(zip(SIDES, map(Path.resolve, (baseline, candidate, anchor)), strict=True))
    refs = {side: snapshot(source) for side, source in paths.items()}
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
        context["mode"] in ("child", "parent") and PACKET in context["active_adapters"],
        "wrong sort adapter context",
    )
    need(
        context.get("packet_scopes", {}).get(PACKET) == {"packet": PACKET, "scope": SCOPE},
        "wrong sort policy scope",
    )
    if context["mode"] == "child":
        need(
            context["registered_work"] == [PACKET] and context["base"] == context["baseline"],
            "wrong child route",
        )
        need(
            git(baseline, "hash-object", str(baseline / GUIDE)) == OLD_GUIDE,
            "unexpected immediate child guide preimage",
        )
    else:
        need(refs["baseline"] == refs["anchor"], "wrong cumulative baseline")
    for f, blob in REVIEWED.items():
        need(
            git(candidate, "hash-object", str(candidate / f)) == blob,
            "reviewed product drift: " + f,
        )
    for side in ("baseline", "anchor"):
        source = paths[side]
        need(
            git(source, "hash-object", str(source / SORT)) == OLD_SORT
            and not (source / FOCUSED).exists(),
            "old sort or regression-test preimage drift",
        )
    asts = {
        side: digest(ast_without_class_doc(read(source / SORT)).encode())
        for side, source in paths.items()
    }
    need(len(set(asts.values())) == 1, "executable sort AST changed")
    runtime = {
        side: {f: digest(read(source / f)) for f in RUNTIME} for side, source in paths.items()
    }
    if context["mode"] == "child":
        need(
            all(runtime["baseline"][f] == runtime["candidate"][f] for f in RUNTIME if f != SORT),
            "unexpected ordinary runtime change",
        )
    # Both focused old tests must retain the checked baseline/anchor identities.
    tests = {
        side: {f: digest(read(source / f)) for f in (p.split("::")[0] for p in EXISTING)}
        for side, source in paths.items()
    }
    need(tests["baseline"] == tests["candidate"] == tests["anchor"], "old focused test drift")
    own = digest(read(candidate / "scripts/perf/v143/case_sort_policy.py"))
    need(own == context["harness_files_sha256"].get("case_sort_policy.py"), "adapter hash drift")
    return {
        "refs": refs,
        "runtime_sha256": runtime,
        "executable_ast_sha256": asts,
        "existing_tests_sha256": tests,
        "product_sha256": {f: digest(read(candidate / f)) for f in REVIEWED},
        "adapter_sha256": own,
        "context_sha256": digest(encode(context)),
    }


def expect_rows(payload, rows, ids):
    lookup = {r["id"]: r for r in rows}
    need(len(ids) == len(lookup) == len(rows) and set(ids) == set(lookup), "broken golden census")
    result = json.loads(payload)
    need(typed(result) == typed([lookup[k] for k in ids]), "typed physical rows/order drift")
    return len(result)


def junit_census(data, candidate):
    expected = EXISTING_TESTS | (FOCUSED_TESTS if candidate else set())
    root = ET.fromstring(data)
    suites = list(root.iter("testsuite"))
    need(
        len(suites) == 1
        and all(
            suites[0].get(k) == v
            for k, v in (
                ("tests", str(len(expected))),
                ("errors", "0"),
                ("failures", "0"),
                ("skipped", "0"),
            )
        ),
        "wrong focused suite totals",
    )
    cases = list(root.iter("testcase"))
    names = [(x.get("classname"), x.get("name")) for x in cases]
    need(
        len(names) == len(set(names)) == len(expected)
        and set(names) == expected
        and all(not list(c) for c in cases),
        "wrong focused identities or non-passing tests",
    )
    return sorted([list(n) for n in names])


def check_metadata(record, candidate, imports):
    need(
        set(record) == {"status", "detail", "imports"}
        and record["status"] == 200
        and record["imports"] == imports,
        "wrong actual route receipt",
    )
    d = record["detail"]
    need(
        d["name"] == "sort"
        and d["class_name"] == "SortTransform"
        and d["required_fields"] == ["fields"]
        and d["common_optional_fields"] == ["reverse"]
        and [(f["name"], f["default"]) for f in d["fields"]]
        == [("fields", None), ("reverse", False)],
        "sort config metadata drift",
    )
    description = d["description"]
    expected = NEW_TEXT if candidate else OLD_TEXT
    unexpected = OLD_TEXT if candidate else NEW_TEXT
    need(
        description.endswith(expected) and unexpected not in description,
        "wrong public order wording",
    )
    return {**d, "description": description.removesuffix(expected)}


def path_for(ev, side, part):
    return ev / f"sort-policy-{side}-{part}"


def raw_names():
    names = set()
    for side in SIDES:
        for name, (_, _, _, ids) in matrix().items():
            parts = ["input.json", "config.yaml", "stdout.log", "stderr.log", "process.json"]
            if ids is not None:
                parts.append("output.json")
            names.update(f"sort-policy-{side}-{name}-{part}" for part in parts)
        names.update(
            f"sort-policy-{side}-{part}"
            for part in (
                "metadata.json",
                "metadata.log",
                "pytest.xml",
                "pytest.log",
                "pytest-imports.json",
            )
        )
    return names


def verify_raw(ev, provenance):
    names = raw_names()
    observed = {
        p.name for p in ev.iterdir() if p.name.startswith("sort-policy-") and p.name != RECEIPT
    }
    need(observed == names, "missing or extra sort evidence files")
    consumers = {}
    descriptors = {}
    tests = {}
    for side in SIDES:
        imp = provenance["runtime_sha256"][side]
        descriptors[side] = check_metadata(
            json.loads(read(path_for(ev, side, "metadata.json"))), side == "candidate", imp
        )
        tests[side] = junit_census(read(path_for(ev, side, "pytest.xml")), side == "candidate")
        need(
            json.loads(read(path_for(ev, side, "pytest-imports.json"))) == imp,
            "wrong focused test import identity",
        )
        side_order = {}
        for name, (rows, fields, reverse, ids) in matrix().items():

            def case(part):
                return read(path_for(ev, side, f"{name}-{part}"))

            need(case("input.json") == encode(rows), "raw input identity drift")
            need(
                typed(yaml.safe_load(case("config.yaml"))) == typed(pipeline(fields, reverse)),
                "raw pipeline config drift",
            )
            proc = json.loads(case("process.json"))
            expected_files = ["sorted_00001.json"] if ids is not None else []
            need(
                proc
                == {"imports": imp, "exit": 0 if ids is not None else 1, "files": expected_files},
                "wrong actual CLI process receipt",
            )
            log = case("stdout.log") + case("stderr.log")
            if ids is None:
                need(b"sort: incomparable values" in log, "ordinary incomparable error missing")
                side_order[name] = {"exit": 1, "files": 0}
            else:
                payload = case("output.json")
                count = expect_rows(payload, rows, ids)
                side_order[name] = {
                    "ids": ids,
                    "rows": count,
                    "bytes": len(payload),
                    "sha256": digest(payload),
                }
            consumers[side] = side_order
    need(
        descriptors["baseline"] == descriptors["anchor"] == descriptors["candidate"],
        "unrelated public sort metadata drift",
    )
    need(
        consumers["baseline"] == consumers["candidate"] == consumers["anchor"],
        "physical output parity failed",
    )
    # Raw byte identity, in addition to independently reconstructed typed ordering.
    for name, (_, _, _, ids) in matrix().items():
        if ids is not None:
            need(
                len({read(path_for(ev, s, f"{name}-output.json")) for s in SIDES}) == 1,
                "byte parity failed",
            )
    return {
        "status": "ordinary-compatibility-documentation-only",
        "scope": SCOPE,
        "packet": PACKET,
        "provenance": provenance,
        "actual_cli_cases_per_ref": len(matrix()),
        "focused": tests,
        "consumer": consumers,
        "raw_sha256": {n: digest(read(ev / n)) for n in sorted(names)},
        "timing_or_speed_credit": None,
    }


def env_for(source, home):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "PYTHONPATH": str(source),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "NO_COLOR": "1",
    }


def producer(mode, source, output, args):
    imports = module_hashes(source)
    if mode == "cli":
        from tram.cli.main import app

        put(output, imports)
        sys.argv = ["tram", "run", args[0]]
        app()
    elif mode == "metadata":
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from tram.api.routers import health

        app = FastAPI()
        app.include_router(health.router)
        with TestClient(app) as c:
            reply = c.get("/api/plugins")
        need(reply.status_code == 200, "public metadata request failed")
        detail = next(x for x in reply.json()["details"]["transforms"] if x["name"] == "sort")
        put(output, {"status": reply.status_code, "detail": detail, "imports": imports})
    elif mode == "pytest":
        import pytest

        put(output, imports)
        targets = list(EXISTING)
        if args[1] == "candidate":
            targets.append(FOCUSED)
        code = pytest.main(
            [
                "-q",
                "-p",
                "no:cacheprovider",
                "-o",
                "addopts=",
                "-o",
                "log_cli=false",
                "-o",
                "junit_family=xunit2",
                "-o",
                "junit_logging=no",
                "--rootdir",
                str(source),
                "--junitxml",
                args[0],
                "--basetemp",
                str(Path.cwd() / "pytest"),
                *(str(source / t) for t in targets),
            ]
        )
        need(int(code) == 0, "focused sort tests failed")
    else:
        raise ValueError("unknown sort producer")


def run(baseline, candidate, anchor, evidence, workroot, context):
    need(HERE == candidate.resolve() / "scripts/perf/v143", "wrong adapter import")
    provenance = checked_context(baseline, candidate, anchor, context)
    work = workroot / "sort-policy-work"
    work.mkdir()
    for side, source in zip(SIDES, (baseline, candidate, anchor), strict=True):
        source = source.resolve()
        root = work / side
        root.mkdir()
        home = root / "home"
        home.mkdir()
        env = env_for(source, home)
        prefix = [sys.executable, "-B", "-s", str(HERE / "case_sort_policy.py")]

        def invoke(mode, cwd, output, *args):
            return subprocess.run(
                [*prefix, mode, str(source), str(output), *args],
                cwd=cwd,
                env=env,
                capture_output=True,
                timeout=120,
            )

        meta = invoke("metadata", root, path_for(evidence, side, "metadata.json"))
        write(path_for(evidence, side, "metadata.log"), meta.stdout + meta.stderr)
        need(meta.returncode == 0, "actual route failed")
        t = invoke(
            "pytest",
            root,
            path_for(evidence, side, "pytest-imports.json"),
            str(path_for(evidence, side, "pytest.xml")),
            side,
        )
        write(path_for(evidence, side, "pytest.log"), t.stdout + t.stderr)
        need(t.returncode == 0, "actual focused tests failed")
        for name, (rows, fields, reverse, ids) in matrix().items():
            case = root / name
            (case / "input").mkdir(parents=True)
            payload = encode(rows)
            config = yaml.safe_dump(pipeline(fields, reverse), sort_keys=False).encode()
            write(case / "input/source.json", payload)
            write(case / "pipeline.yaml", config)
            z = invoke("cli", case, case / "imports.json", "pipeline.yaml")
            files = sorted((case / "output").glob("*"))
            need(all(f.is_file() and not f.is_symlink() for f in files), "unexpected output file")
            need(
                read(case / "input/source.json") == payload
                and read(case / "pipeline.yaml") == config,
                "input/config changed during actual CLI",
            )
            for part, data in (
                ("input.json", payload),
                ("config.yaml", config),
                ("stdout.log", z.stdout),
                ("stderr.log", z.stderr),
            ):
                write(path_for(evidence, side, f"{name}-{part}"), data)
            process = {
                "imports": json.loads(read(case / "imports.json")),
                "exit": z.returncode,
                "files": [p.name for p in files],
            }
            put(path_for(evidence, side, f"{name}-process.json"), process)
            if ids is not None:
                need(len(files) == 1, "actual file survivor count drift")
                write(path_for(evidence, side, f"{name}-output.json"), read(files[0]))
            else:
                need(not files, "unexpected output after ordinary incomparable error")
    need(
        provenance == checked_context(baseline, candidate, anchor, context),
        "source changed during gate",
    )
    result = verify_raw(evidence, provenance)
    put(evidence / RECEIPT, result)
    need(
        json.loads(read(evidence / RECEIPT)) == verify_raw(evidence, provenance),
        "sort receipt independent readback drift",
    )


if __name__ == "__main__":
    need(len(sys.argv) >= 4, "missing sort probe context")
    producer(sys.argv[1], Path(sys.argv[2]).resolve(), Path(sys.argv[3]).resolve(), sys.argv[4:])
