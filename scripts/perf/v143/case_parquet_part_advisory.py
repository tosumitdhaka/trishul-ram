"""A0766 ordinary Parquet part advisory, exact physical readback, no timing credit."""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from guard import PIN, TREE, digest, git, need

HERE = Path(__file__).resolve().parent
ADAPTER = "PARQUET-PART-ADVISORY"
PACKET = "CODEC-CONTRACT.parquet-serializer"
SCOPE = "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change"
RECEIPT = "parquet-part-complete.json"
GUIDE = "docs/connectors.md"
FOCUSED = "tests/unit/test_parquet_part_contract.py"
OLD_GUIDE = "288c718da579579e5367fb70626d16dde1eb5b83"
NEW_GUIDE = "2b8fd9bc6997fdd9dae895df5321d66bee446216"
TEST_BLOB = "ab55e14f5180624cbcd64772aeb0cf2be5bd1990"
SERIALIZER_BLOB = "d5961cda618f7b002fbf5e3abde2266f8985dcd3"
SIDES = ("baseline", "candidate", "anchor")
RUNTIME = (
    "tram/cli/main.py",
    "tram/models/pipeline.py",
    "tram/pipeline/loader.py",
    "tram/pipeline/executor.py",
    "tram/serializers/parquet_serializer.py",
    "tram/connectors/local/source.py",
    "tram/connectors/local/sink.py",
    "tram/transforms/deduplicate.py",
)
MATRIX = {
    "mixed-eager": ([None, 7], 0),
    "mixed-window": ([None, 7], 1),
    "typed-window": ([3, 7], 1),
}
TEST_NAMES = {
    "test_ordinary_parquet_part_schema[mixed-eager]",
    "test_ordinary_parquet_part_schema[late-value-parts]",
    "test_ordinary_parquet_part_schema[typed-parts]",
}


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def read(path):
    need(path.is_file() and not path.is_symlink(), "missing/nonregular receipt: " + str(path))
    return path.read_bytes()


def write(path, data):
    with path.open("xb") as f:
        f.write(data)


def put(path, obj):
    write(path, encode(obj))


def snapshot(source):
    need(Path(git(source, "rev-parse", "--show-toplevel")).resolve() == source, "wrong source root")
    need(not git(source, "status", "--porcelain", "--untracked-files=all"), "dirty source")
    return [git(source, "rev-parse", k) for k in ("HEAD", "HEAD^{tree}")]


def hashes(root, files):
    return {f: digest(read(root / f)) for f in files}


def checked_context(baseline, candidate, anchor, context):
    paths = dict(zip(SIDES, map(Path.resolve, (baseline, candidate, anchor)), strict=True))
    refs = {s: snapshot(p) for s, p in paths.items()}
    need(
        refs
        == {
            "baseline": [context["baseline"], context["baseline_tree"]],
            "candidate": [context["merge"], context["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "wrong source/tree refs",
    )
    need(
        context["mode"] in ("child", "parent") and ADAPTER in context["active_adapters"],
        "wrong advisory context",
    )
    need(
        context.get("packet_scopes", {}).get(ADAPTER) == {"packet": PACKET, "scope": SCOPE},
        "wrong advisory scope",
    )
    if context["mode"] == "child":
        need(
            context["registered_work"] == [PACKET] and context["base"] == context["baseline"],
            "wrong child scope/base",
        )
        need(git(baseline, "rev-parse", "HEAD:" + GUIDE) == OLD_GUIDE, "wrong guide preimage")
        need(
            git(baseline, "rev-parse", "HEAD:tram") == git(candidate, "rev-parse", "HEAD:tram"),
            "unexpected child runtime edit",
        )
    else:
        need(refs["baseline"] == refs["anchor"], "wrong cumulative baseline")
    from local_empty_guide import guide_blob, local_guide_scope, project_local_guide

    if local_guide_scope(context):
        from recipes import select

        changed = git(candidate, "diff", "--name-only", "--no-renames", PIN, "HEAD").splitlines()
        need(
            select("parent", (), (), changed, candidate) == context["active_adapters"],
            "Local empty stability cumulative recipe drift",
        )
    full_guide = read(candidate / GUIDE)
    projected_guide = project_local_guide(full_guide, context)
    need(
        guide_blob(projected_guide) == NEW_GUIDE
        and digest(projected_guide) == "7e080f1ea97cd0352664130309353ee71250bb8f5de7bd0827a6d1ea645c7272"
        and git(candidate, "hash-object", str(candidate / FOCUSED)) == TEST_BLOB,
        "reviewed guide or test drift",
    )
    for side in ("baseline", "anchor"):
        need(not (paths[side] / FOCUSED).exists(), "unexpected old focused test")
    for source in paths.values():
        need(
            git(source, "hash-object", str(source / RUNTIME[4])) == SERIALIZER_BLOB,
            "reviewed Parquet runtime drift",
        )
    own = digest(read(candidate / "scripts/perf/v143/case_parquet_part_advisory.py"))
    need(
        own == context["harness_files_sha256"].get("case_parquet_part_advisory.py"),
        "adapter source drift",
    )
    return {
        "refs": refs,
        "runtime": {s: hashes(p, RUNTIME) for s, p in paths.items()},
        "product_sha256": hashes(candidate, (GUIDE, FOCUSED)),
        "adapter_sha256": own,
        "context_sha256": digest(encode(context)),
    }


def arrow():
    v = importlib.metadata.version("pyarrow")
    need(
        v == pa.__version__ and re.fullmatch(r"(2[0-6])\.\d+\.\d+", v),
        "missing or out of range PyArrow",
    )
    need(pa.Codec.is_available("snappy"), "missing actual Snappy codec")
    return {"pyarrow": v}


def module_identity(source):
    actual = {}
    for f in RUNTIME:
        module = importlib.import_module(f.removesuffix(".py").replace("/", "."))
        path = Path(module.__file__).resolve()
        need(path == source / f, "wrong loaded source: " + f)
        actual[f] = digest(read(path))
    return {"imports": actual, "sdk": arrow()}


def rows(values):
    return [{"id": i, "late": v} for i, v in enumerate(values)]


def exact_rows(table, expected):
    need(
        table.schema.names == ["id", "late"] and table.schema.field("id").type == pa.int64(),
        "unexpected physical columns/id type",
    )
    got = table.to_pylist()
    need(
        got == expected
        and all(
            type(r["id"]) is int and (r["late"] is None or type(r["late"]) is int) for r in got
        ),
        "incorrect typed physical output",
    )
    return got


def pipeline(k):
    p = {
        "name": "parquet-part-advisory",
        "enabled": False,
        "schedule": {"type": "manual"},
        "source": {
            "type": "local",
            "path": "input",
            "file_pattern": "*.parquet",
            "skip_processed": False,
        },
        "serializer_in": {"type": "parquet"},
        "transforms": [{"type": "deduplicate", "fields": ["id"], "keep": "first"}],
        "serializer_out": {"type": "parquet"},
        "sinks": [
            {
                "type": "local",
                "path": "output",
                "filename_template": "rows_{part}.parquet",
                "file_mode": "single",
            }
        ],
        "on_error": "abort",
    }
    if k:
        p["record_chunk_size"] = k
    return {"version": "1", "pipeline": p}


def part_names(k):
    return ["rows_00001.parquet", "rows_00002.parquet"] if k else ["rows_00001.parquet"]


def consumer(source, parts, values, k):
    expected = rows(values)
    t = pq.read_table(pa.BufferReader(source))
    exact_rows(t, expected)
    need(t.schema.field("late").type == pa.int64(), "wrong explicit input schema")
    filenames = part_names(k)
    need(list(parts) == filenames, "wrong ordered file census")
    receipts = []
    for ix, (fn, b) in enumerate(parts.items()):
        expected_part = [expected[ix]] if k else expected
        table = pq.read_table(pa.BufferReader(b))
        actual = exact_rows(table, expected_part)
        late = pa.null() if all(r["late"] is None for r in expected_part) else pa.int64()
        need(table.schema.field("late").type == late, "wrong inferred part schema")
        meta = pq.ParquetFile(pa.BufferReader(b)).metadata
        need(
            all(
                meta.row_group(g).column(c).compression == "SNAPPY"
                for g in range(meta.num_row_groups)
                for c in range(meta.num_columns)
            ),
            "wrong physical compression",
        )
        receipts.append(
            {
                "file": fn,
                "records": actual,
                "schema": str(table.schema),
                "sha256": digest(b),
                "bytes": len(b),
            }
        )
    with tempfile.TemporaryDirectory(prefix="ordinary-parquet-parts-") as directory:
        for name, data in parts.items():
            (Path(directory) / name).write_bytes(data)
        try:
            t = pq.read_table(directory)
        except pa.ArrowNotImplementedError as exc:
            need(
                k == 1
                and values == [None, 7]
                and "Unsupported cast from int64 to null" in str(exc),
                "unrelated directory reader error",
            )
            outcome = {
                "outcome": "recognized-part-schema-incompatibility",
                "exception": type(exc).__name__,
                "message": str(exc),
                "compatibility_docs_rereview": False,
            }
        else:
            exact_rows(t, expected)
            need(t.schema.field("late").type == pa.int64(), "wrong successful dataset schema")
            outcome = {
                "outcome": "exact-typed-success",
                "schema": str(t.schema),
                "compatibility_docs_rereview": bool(k and values == [None, 7]),
            }
    return {"input_schema": "id:int64,late:int64", "parts": receipts, "directory": outcome}


def junit(data):
    root = ET.fromstring(data)
    suites = list(root.iter("testsuite"))
    tests = list(root.iter("testcase"))
    need(
        len(suites) == 1
        and all(
            suites[0].get(k) == v
            for k, v in (("tests", "3"), ("skipped", "0"), ("errors", "0"), ("failures", "0"))
        ),
        "wrong focused totals",
    )
    need(
        len(tests) == 3
        and set(x.get("name") for x in tests) == TEST_NAMES
        and all(
            x.get("classname") == "tests.unit.test_parquet_part_contract" and not list(x)
            for x in tests
        ),
        "wrong/missing/skipped focused test identity",
    )
    return sorted(TEST_NAMES)


def path(ev, side, part):
    return ev / f"parquet-part-{side}-{part}"


def raw_names():
    names = {
        path(Path(), "candidate", suffix).name
        for suffix in ("pytest.xml", "pytest.log", "pytest-imports.json")
    }
    for side in SIDES:
        for case, (_, k) in MATRIX.items():
            names.update(
                path(Path(), side, case + "-" + p).name
                for p in (
                    "input.parquet",
                    "config.yaml",
                    "stdout.log",
                    "stderr.log",
                    "process.json",
                    *part_names(k),
                )
            )
    return names


def verify_raw(ev, provenance):
    names = {
        p.name for p in ev.iterdir() if p.name.startswith("parquet-part-") and p.name != RECEIPT
    }
    need(names == raw_names(), "missing or extra raw evidence")
    result = {}
    for side in SIDES:
        result[side] = {}
        expected_identity = {"imports": provenance["runtime"][side], "sdk": arrow()}
        for name, (values, k) in MATRIX.items():

            def raw(suffix):
                return read(path(ev, side, name + "-" + suffix))

            need(yaml.safe_load(raw("config.yaml")) == pipeline(k), "wrong actual config")
            receipt = json.loads(raw("process.json"))
            need(
                receipt == {**expected_identity, "exit": 0, "files": part_names(k)},
                "wrong CLI receipt",
            )
            need(
                b"2 records in, 2 out, 0 skipped" in raw("stdout.log") + raw("stderr.log"),
                "wrong actual result counters",
            )
            result[side][name] = consumer(
                raw("input.parquet"), {fn: raw(fn) for fn in part_names(k)}, values, k
            )
    need(
        json.loads(read(path(ev, "candidate", "pytest-imports.json")))
        == {"imports": provenance["runtime"]["candidate"], "sdk": arrow()},
        "wrong focused source",
    )
    tests = junit(read(path(ev, "candidate", "pytest.xml")))
    # Binary bytes may vary with metadata; physical typed/schema equivalence
    # was checked against an independent expected-record oracle for every ref.
    return {
        "status": "partial-advisory-only",
        "scope": SCOPE,
        "packet": PACKET,
        "provenance": provenance,
        "actual_cases_per_ref": len(MATRIX),
        "sdk": arrow(),
        "focused": tests,
        "physical": result,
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
        "NO_COLOR": "1",
    }


def producer(mode, source, receipt, args):
    put(receipt, module_identity(source))
    if mode == "cli":
        from tram.cli.main import app

        sys.argv = ["tram", "run", args[0]]
        app()
    elif mode == "pytest":
        import pytest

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
                str(source / FOCUSED),
            ]
        )
        need(int(code) == 0, "focused actual PyArrow tests failed")
    else:
        raise ValueError("unknown producer mode")


def run(baseline, candidate, anchor, evidence, workroot, context):
    provenance = checked_context(baseline, candidate, anchor, context)
    need(HERE == candidate.resolve() / "scripts/perf/v143", "wrong adapter source")
    work = workroot / "parquet-part-work"
    work.mkdir()
    for side, source in zip(SIDES, (baseline, candidate, anchor), strict=True):
        source = source.resolve()
        root = work / side
        home = root / "home"
        home.mkdir(parents=True)

        def invoke(mode, cwd, out, *args):
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-s",
                    str(HERE / "case_parquet_part_advisory.py"),
                    mode,
                    str(source),
                    str(out),
                    *args,
                ],
                cwd=cwd,
                env=env_for(source, home),
                capture_output=True,
                timeout=120,
            )

        if side == "candidate":
            z = invoke(
                "pytest",
                root,
                path(evidence, side, "pytest-imports.json"),
                str(path(evidence, side, "pytest.xml")),
            )
            write(path(evidence, side, "pytest.log"), z.stdout + z.stderr)
            need(z.returncode == 0, "focused tests failed")
        for name, (values, k) in MATRIX.items():
            case = root / name
            (case / "input").mkdir(parents=True)
            infile = case / "input/source.parquet"
            pq.write_table(
                pa.Table.from_pylist(
                    rows(values), schema=pa.schema([("id", pa.int64()), ("late", pa.int64())])
                ),
                infile,
            )
            payload = read(infile)
            config = yaml.safe_dump(pipeline(k), sort_keys=False).encode()
            write(case / "pipeline.yaml", config)
            z = invoke("cli", case, case / "imports.json", "pipeline.yaml")
            for part, data in (
                ("input.parquet", payload),
                ("config.yaml", config),
                ("stdout.log", z.stdout),
                ("stderr.log", z.stderr),
            ):
                write(path(evidence, side, name + "-" + part), data)
            need(
                read(infile) == payload and read(case / "pipeline.yaml") == config,
                "input/config drift",
            )
            files = sorted((case / "output").iterdir())
            receipt = {
                **json.loads(read(case / "imports.json")),
                "exit": z.returncode,
                "files": [f.name for f in files],
            }
            put(path(evidence, side, name + "-process.json"), receipt)
            need(
                z.returncode == 0 and receipt["files"] == part_names(k), "actual CLI output failed"
            )
            for f in files:
                write(path(evidence, side, name + "-" + f.name), read(f))
    need(
        provenance == checked_context(baseline, candidate, anchor, context),
        "source drift during gate",
    )
    report = verify_raw(evidence, provenance)
    put(evidence / RECEIPT, report)
    need(
        json.loads(read(evidence / RECEIPT)) == verify_raw(evidence, provenance),
        "independent raw gate readback drift",
    )


if __name__ == "__main__":
    producer(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4:])
