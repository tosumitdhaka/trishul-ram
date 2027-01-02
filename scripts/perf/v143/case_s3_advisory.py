"""A0617 partial advisory, ordinary synthetic S3 key/body and config qualification only.

Runs the approved focused suite once on the exact candidate. The pytest hook
only reads the successful tests' existing recorder and configuration; no extra
source reads, writes, retry/fault cases, network or timing experiments.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import socket
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need

ADAPTER = "S3-ADVISORY"
PACKET = "N-CLOUD.s3-sink"
STATUS = "partial-advisory-and-compatible-ordinary-inputs-only"
HERE = Path(__file__).resolve().parent
FOCUSED = "tests/unit/test_rest_s3_key_advisory.py"
CLASSNAME = "tests.unit.test_rest_s3_key_advisory"
HARNESS = ("case_s3_advisory.py", "test_s3_advisory_adapter.py")
PRODUCT = {
    "tram/pipeline/linter.py": "1c9a4bf295d2b102aa23e5df62c1994067d20adc",
    "docs/connectors.md": "288c718da579579e5367fb70626d16dde1eb5b83",
    FOCUSED: "e32a250683eae86553e3ac92b989efe8d48be6e1",
}
PREIMAGE = {
    "tram/pipeline/linter.py": "24eb87510ed47e423dc7c1a045389409f7334ef1",
    "docs/connectors.md": "919635347adac98c41968c841bfbdbae67d1e904",
}
# Bind actual source imports, and independently confirm child changes leave the
# ordinary read/serialization/write path byte-identical to its current base.
RUNTIME = (
    "tram/__init__.py",
    "tram/cli/main.py",
    "tram/connectors/rest/source.py",
    "tram/connectors/s3/sink.py",
    "tram/connectors/file_sink_common.py",
    "tram/models/pipeline.py",
    "tram/pipeline/loader.py",
    "tram/pipeline/executor.py",
    "tram/serializers/json_serializer.py",
    "tram/api/app.py",
    "tram/api/routers/pipelines.py",
)
S3_BLOB = "04a67bc2b1706b263034c03b873c740956dd9317"
RAW_FILES = {"junit.xml", "pytest.log", "ordinary-consumers.json"}
LEGACY = "{pipeline}_{timestamp}.bin"
LOCAL_COPY = "{pipeline}_{run_id}_{part}.bin"
OLD_KEY = "s3-smoke_20310203T040506.bin"
FIXED = "chosen.json"
UNIQUE = "records/{field.id}.json"
GROUP = "records/{field.group}.json"
HEXDIGEST = re.compile(r"[0-9a-f]{64}")
RUN_KEY = re.compile(r"s3-smoke_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}_1\.bin")
CLI = "test_cli_s3_key_and_body_contract_unchanged"
CLI_CASES = (
    ("template0-7-True-expected_ids0-False", LEGACY, 7, True, False, True),
    (LEGACY + "-7-True-expected_ids1-False", LEGACY, 7, True, False, False),
    (LOCAL_COPY + "-5-True-expected_ids2-False", LOCAL_COPY, 5, True, False, False),
    (FIXED + "-5-True-expected_ids3-False", FIXED, 5, True, False, False),
    (UNIQUE + "-5-True-expected_ids4-False", UNIQUE, 5, True, False, False),
    (GROUP + "-5-True-expected_ids5-True", GROUP, 5, True, True, False),
    (GROUP + "-5-True-expected_ids6-False", GROUP, 5, True, False, False),
    ("template7-5-False-expected_ids7-False", LEGACY, 5, False, False, True),
)
CLI_MATRIX = {
    f"{CLI}[{transport}-{expanded}-{suffix}]": (transport, expanded, *spec)
    for transport in ("recorded-client", "real-sdk")
    for expanded in (False, True)
    for suffix, *spec in CLI_CASES
}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def put(path, value):
    with path.open("xb") as out:
        out.write(encode(value) + b"\n")


def read(path):
    need(path.is_file() and not path.is_symlink(), f"missing/nonregular receipt: {path.name}")
    return path.read_bytes()


def expected_names():
    out = set(CLI_MATRIX)
    for expanded in (False, True):
        for template, warn in (
            ("template0", True), (LEGACY, True), (LOCAL_COPY, True), (FIXED, False),
            (UNIQUE, False), ("run/{run_id}.json", False),
        ):
            out.add(f"test_l017_public_validate_is_advisory[{expanded}-{template}-{warn}]")
            if template != "run/{run_id}.json":
                out.add(f"test_api_save_reopen_preserves_key_and_warning[{expanded}-{template}-{warn}]")
    for ident in (
        "nonpaged", "other-source", "non-json-input", "non-json-global", "non-json-sink",
        "multi-target", "two-s3-targets", "s3-dlq", "gcs", "azure",
    ):
        out.add(f"test_l017_stays_within_tested_scope[{ident}]")
    out.add("test_l017_effective_sink_serializer_and_singular_shorthand")
    for template in ("template0", LEGACY, FIXED):
        for flag in (True, False):
            out.add(f"test_s3_overwrite_flag_is_still_invalid[{template}-{flag}]")
    need(len(out) == 71 and len(CLI_MATRIX) == 32, "invalid frozen census")
    return out


def junit_census(blob):
    root = ET.fromstring(blob)
    suites = list(root.iter("testsuite"))
    need(
        len(suites) == 1 and all(
            suites[0].get(k) == n for k, n in (
                ("tests", "71"), ("failures", "0"), ("errors", "0"), ("skipped", "0"),
            )
        ), "wrong JUnit suite totals",
    )
    cases = list(root.iter("testcase"))
    names = [x.get("name") for x in cases]
    need(
        len(cases) == len(set(names)) == 71 and set(names) == expected_names()
        and all(x.get("classname") == CLASSNAME and not list(x) for x in cases),
        "incomplete, duplicate, skipped, failed or foreign focused tests",
    )
    return sorted(names)


def _hashes(root, files):
    return {name: digest(read(root / name)) for name in files}


def refs(root):
    need(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root, "wrong source root")
    need(not git(root, "status", "--porcelain", "--untracked-files=all"), "dirty source")
    return [git(root, "rev-parse", name) for name in ("HEAD", "HEAD^{tree}")]


# The same operator guide contains two independently reviewed, disjoint
# advisory paragraphs. Only an admitted cumulative Parquet advisory may
# carry this exact insertion; never loosen the S3 child's guide preimage.
PARQUET_SCOPE_ALIAS = "PARQUET-PART-ADVISORY"
PARQUET_SCOPE_PACKET = "CODEC-CONTRACT.parquet-serializer"
PARQUET_SCOPE = "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change"
GUIDE = "docs/connectors.md"
GUIDE_OLD_SHA = "cdd51e83bebf3fa26557d8e2d8d393c98852ad1323326880aa74fe9853f15632"
GUIDE_NEW_BLOB = "2b8fd9bc6997fdd9dae895df5321d66bee446216"
GUIDE_NEW_SHA = "7e080f1ea97cd0352664130309353ee71250bb8f5de7bd0827a6d1ea645c7272"
GUIDE_INSERT_OFFSET = 66329
GUIDE_ANCHOR = (
    b"Apache Parquet columnar format. Best for S3/GCS batch archival. "
    b"Requires `pip install tram[parquet]`."
)
GUIDE_INSERT = (
    b"\n\nWhen writing separate Parquet part files (for example, with a positive "
    b"`record_chunk_size` and unique part filenames), the row serializer infers each "
    b"part's schema from that part's records. A column that is all null in one part "
    b"but has typed values in a later part can produce incompatible schemas when "
    b"the files are read together as a dataset. Verify that the part schemas are "
    b"compatible with your dataset reader; a successful pipeline run does not guarantee this."
)


def guide_blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def shared_guide_scope(context):
    # Exact alias + exact frozen packet/scope; mere filenames or shared prose
    # cannot opt in to the alternate reviewed guide.
    active = context["active_adapters"]
    scopes = context.get("packet_scopes", {})
    need(isinstance(scopes, dict), "invalid Parquet guide scope")
    marked = PARQUET_SCOPE_ALIAS in active
    need(
        active.count(PARQUET_SCOPE_ALIAS) <= 1
        and PARQUET_SCOPE_PACKET not in active
        and not any(
            k != PARQUET_SCOPE_ALIAS
            and (k == PARQUET_SCOPE_PACKET
                 or (isinstance(v, dict) and v.get("packet") == PARQUET_SCOPE_PACKET))
            for k, v in scopes.items()
        )
        and marked == (PARQUET_SCOPE_ALIAS in scopes),
        "inconsistent Parquet advisory marker/scope",
    )
    if marked:
        need(
            context["mode"] == "parent"
            and context.get("registered_work") == []
            and scopes[PARQUET_SCOPE_ALIAS] == {
                "packet": PARQUET_SCOPE_PACKET, "scope": PARQUET_SCOPE,
            },
            "wrong Parquet advisory parent scope",
        )
    return marked


def verify_shared_guide(data, context):
    from local_empty_guide import project_local_guide

    data = project_local_guide(data, context)
    marked = shared_guide_scope(context)
    if marked:
        need(
            len(data) == 72888
            and guide_blob(data) == GUIDE_NEW_BLOB
            and digest(data) == GUIDE_NEW_SHA,
            "reviewed combined connector guide drift",
        )
        need(
            len(GUIDE_INSERT) == 467
            and digest(GUIDE_INSERT) == "7aa44d9ce1208d849df2ce522990c61e83d4cd81118abcfaaf089c21903025b9"
            and data.count(GUIDE_ANCHOR) == 1
            and data.count(GUIDE_INSERT) == 1
            and data.index(GUIDE_ANCHOR) + len(GUIDE_ANCHOR) == GUIDE_INSERT_OFFSET
            and data[GUIDE_INSERT_OFFSET:GUIDE_INSERT_OFFSET + len(GUIDE_INSERT)] == GUIDE_INSERT,
            "wrong exact anchored Parquet insertion",
        )
        projected = data[:GUIDE_INSERT_OFFSET] + data[GUIDE_INSERT_OFFSET + len(GUIDE_INSERT):]
    else:
        projected = data
    need(
        len(projected) == 72421
        and guide_blob(projected) == PRODUCT[GUIDE]
        and digest(projected) == GUIDE_OLD_SHA,
        "reviewed S3 connector guide drift",
    )


def checked_context(baseline, candidate, anchor, context):
    paths = {"baseline": baseline.resolve(), "candidate": candidate.resolve(), "anchor": anchor.resolve()}
    got = {k: refs(p) for k, p in paths.items()}
    need(got == {
        "baseline": [context["baseline"], context["baseline_tree"]],
        "candidate": [context["merge"], context["candidate_tree"]],
        "anchor": [PIN, TREE],
    }, "wrong source refs")
    need(context["mode"] in ("child", "parent") and ADAPTER in context["active_adapters"],
         "wrong adapter context")
    scope = context.get("packet_scopes", {}).get(ADAPTER, {})
    need(scope.get("packet") == PACKET and "partial" in scope.get("scope", "").lower()
         and "advisory" in scope.get("scope", "").lower(), "packet not explicitly partial advisory")
    if context["mode"] == "child":
        need(context["registered_work"] == [PACKET] and context["base"] == context["baseline"],
             "wrong child routing")
        for file, want in PREIMAGE.items():
            need(git(baseline, "hash-object", str(baseline / file)) == want, "prior scoped source drift")
        need(not (baseline / FOCUSED).exists(), "baseline already contains focused child test")
    else:
        need(got["baseline"] == got["anchor"], "wrong release baseline")
    # Independent revalidation of the exact cumulative recipe is mandatory
    # before recognizing its new guide bytes. No additional S3 runtime action.
    if shared_guide_scope(context):
        from recipes import select

        changed = git(candidate, "diff", "--name-only", "--no-renames", PIN, "HEAD").splitlines()
        need(
            select("parent", (), (), changed, candidate) == context["active_adapters"],
            "Parquet advisory cumulative recipe drift",
        )
    for file, want in PRODUCT.items():
        if file == GUIDE:
            verify_shared_guide(read(candidate / file), context)
        else:
            need(git(candidate, "hash-object", str(candidate / file)) == want,
                 "reviewed advisory product/test drift: " + file)
    runtime = {k: _hashes(p, RUNTIME) for k, p in paths.items()}
    if context["mode"] == "child":
        need(runtime["baseline"] == runtime["candidate"], "ordinary runtime unexpectedly changed")
    need(all(git(p, "hash-object", str(p / "tram/connectors/s3/sink.py")) == S3_BLOB
             for p in paths.values()), "reviewed S3 runtime changed")
    h = _hashes(candidate / "scripts/perf/v143", HARNESS)
    for file, sha in h.items():
        need(context["harness_files_sha256"].get(file) == sha, "adapter digest drift: " + file)
    return {
        "refs": got, "runtime_sha256": runtime,
        "product_sha256": _hashes(candidate, PRODUCT),
        "harness_sha256": h, "context_sha256": digest(encode(context)),
    }


def bytes_for(ids, repeated):
    return json.dumps(
        [{"group": "chosen", "id": n} if repeated else {"id": n} for n in ids],
        separators=(",", ":"),
    ).encode()


def expected_payloads(template, rows, paginate, repeated):
    if template == UNIQUE:
        units = [[i] for i in range(rows)]
    elif paginate:
        units = [list(range(i, min(rows, i + 2))) for i in range(0, rows, 2)]
    else:
        units = [list(range(rows))]
    return [bytes_for(ids, repeated).hex() for ids in units]


def check_sdk(versions):
    need(set(versions) == {"boto3", "botocore"}, "SDK provenance missing")
    for name, value in versions.items():
        parts = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value)
        need(parts is not None and int(parts[1]) == 1 and int(parts[2]) >= 35,
             "unsupported installed SDK: " + name)


def check_consumers(record, provenance):
    need(set(record) == {"imports", "sdk", "collected", "consumers"}, "incorrect receipt schema")
    need(record["imports"] == {
        k: provenance["runtime_sha256"]["candidate"][k] for k in RUNTIME
    } | {"tram/pipeline/linter.py": provenance["product_sha256"]["tram/pipeline/linter.py"]},
         "actual product import digest drift")
    check_sdk(record["sdk"])
    need(len(record["collected"]) == 71 and sorted(record["collected"]) == sorted(expected_names()),
         "collected test IDs differ from reviewed census")
    rows = record["consumers"]
    names = [r["name"] for r in rows]
    need(len(rows) == len(set(names)) == 32 and set(names) == set(CLI_MATRIX),
         "missing/duplicate ordinary physical consumer")
    cohorts = {}
    forms = {}
    stats = Counter()
    for r in rows:
        need(set(r) == {"name", "transport", "sdk", "config", "attempts", "survivors"},
             "unexpected consumer fields")
        transport, expanded, template, n, paginate, repeated, omitted = CLI_MATRIX[r["name"]]
        need(r["transport"] == transport and r["sdk"] == (
            record["sdk"]["boto3"] if transport == "real-sdk" else None
        ), "wrong recorder transport/SDK")
        cfg = r["config"]
        need(set(cfg) == {"raw_sha256", "normalized_sha256", "present", "key_template", "paginate",
                          "source", "endpoint", "bucket", "serializer_in", "serializer_out"}
             and all(HEXDIGEST.fullmatch(cfg[k]) for k in ("raw_sha256", "normalized_sha256"))
             and cfg["present"] is (expanded or not omitted)
             and cfg["key_template"] == template and cfg["paginate"] is paginate
             and cfg["source"] == "http://127.0.0.1:8/rows"
             and cfg["endpoint"] == "http://127.0.0.1:9" and cfg["bucket"] == "fixture"
             and cfg["serializer_in"] == cfg["serializer_out"] == "json",
             "normal config/identity drift")
        cohorts.setdefault((template, paginate), set()).add(cfg["normalized_sha256"])
        forms.setdefault((template, paginate, expanded, omitted), set()).add(cfg["raw_sha256"])
        attempts = r["attempts"]
        need(all(type(x) is list and len(x) == 2 for x in attempts), "invalid attempt record")
        expected = expected_payloads(template, n, paginate, repeated)
        need([x[1] for x in attempts] == expected, "ordinary exact payload/order drift")
        keys = [x[0] for x in attempts]
        if template == UNIQUE:
            want = [f"records/{i}.json" for i in range(n)]
        elif template == LOCAL_COPY:
            need(keys and RUN_KEY.fullmatch(keys[0]), "S3 Local-copy actual run key drift")
            want = [keys[0]] * len(expected)
        elif template == GROUP:
            want = [("records/chosen.json" if repeated else "records/unknown.json")] * len(expected)
        else:
            want = [OLD_KEY if template == LEGACY else FIXED] * len(expected)
        need(keys == want, "ordinary actual key drift")
        expected_latest = dict(zip(want, expected, strict=True))
        need(r["survivors"] == expected_latest, "independent survivor key/byte mismatch")
        stats[transport] += 1
    need(dict(stats) == {"recorded-client": 16, "real-sdk": 16}, "real SDK missing")
    need(all(len(hashes) == 1 for hashes in cohorts.values()), "raw/expanded model dump drift")
    need(all(len(hashes) == 1 for hashes in forms.values()), "same raw form differs between SDKs")
    # Raw explicit and expanded YAML can differ even when their key is present;
    # normalized identity above is the durable condition, not YAML equality.
    return {
        "focused": 71, "ordinary_consumer_cases": dict(stats),
        "normalized_config_cohorts": len(cohorts),
        "timing_or_speed_credit": None,
    }


def _module_digests(source):
    actual = {}
    for file in RUNTIME + ("tram/pipeline/linter.py",):
        module = file.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
        mod = importlib.import_module(module)
        path = Path(mod.__file__).resolve()
        need(path == source / file, "actual imported wrong source: " + module)
        actual[file] = digest(path.read_bytes())
    return actual


def _block_network(*args, **kwargs):
    raise AssertionError("ordinary advisory qualification is offline")


def _child(source, raw, work):
    import pytest
    import yaml

    # Tests also install these guards. No network is available to collection or
    # import/observation either, and every subprocess uses the test's own guard.
    socket.socket.connect = socket.socket.connect_ex = socket.getaddrinfo = _block_network
    import boto3
    import botocore

    sdk = {k: importlib.metadata.version(k) for k in ("boto3", "botocore")}
    check_sdk(sdk)
    for name, module in (("boto3", boto3), ("botocore", botocore)):
        need(module.__version__ == sdk[name] and Path(module.__file__).resolve() ==
             Path(importlib.metadata.distribution(name).locate_file(f"{name}/__init__.py")).resolve(),
             "non-installed SDK module")
    from tram.pipeline.loader import load_pipeline_from_yaml

    imports = _module_digests(source)
    collected = []
    consumers = []

    class Observer:
        def pytest_collection_finish(self, session):
            for item in session.items:
                need(Path(str(item.path)).resolve() == source / FOCUSED, "wrong collected file")
                collected.append(item.name)

        @pytest.hookimpl(tryfirst=True)
        def pytest_runtest_makereport(self, item, call):
            if call.when != "call" or call.excinfo is not None or item.name not in CLI_MATRIX:
                return
            transport = item.callspec.params["recorder"]
            need((sys.modules["boto3"] is boto3) is (transport == "real-sdk"), "wrong live SDK mode")
            recorder = item.funcargs["recorder"]
            file = item.funcargs["tmp_path"] / "pipeline.yml"
            data = read(file)
            raw_sink = yaml.safe_load(data)["pipeline"]["sinks"][0]
            cfg = load_pipeline_from_yaml(data.decode())
            sink = cfg.sinks[0]
            need(not sink.aws_access_key_id and not sink.aws_secret_access_key,
                 "unexpected credential-bearing fixture")
            output = sink.serializer_out or cfg.serializer_out
            consumers.append({
                "name": item.name, "transport": transport,
                "sdk": sdk["boto3"] if transport == "real-sdk" else None,
                "config": {
                    "raw_sha256": digest(data), "normalized_sha256": digest(encode(cfg.model_dump(mode="json"))),
                    "present": "key_template" in raw_sink, "key_template": sink.key_template,
                    "paginate": cfg.source.paginate, "source": cfg.source.url,
                    "endpoint": sink.endpoint_url, "bucket": sink.bucket,
                    "serializer_in": cfg.serializer_in.type,
                    "serializer_out": output.type if output else "json",
                },
                "attempts": [[k, v.hex()] for k, v in recorder.attempts],
                "survivors": {k: v.hex() for k, v in recorder.keys.items()},
            })

    exit_code = pytest.main([
        "-q", "-p", "no:cacheprovider", "-o", "addopts=", "-o", "log_cli=false",
        "-o", "junit_family=xunit2", "-o", "junit_logging=no",
        "--rootdir", str(source), "--basetemp", str(work / "pytest"),
        "--junitxml", str(raw / "junit.xml"), str(source / FOCUSED),
    ], plugins=[Observer()])
    need(int(exit_code) == 0, "approved ordinary S3 tests failed")
    need(imports == _module_digests(source), "product import drift")
    put(raw / "ordinary-consumers.json", {
        "imports": imports, "sdk": sdk, "collected": collected, "consumers": consumers,
    })


def _env(source, home):
    return {
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
        "HOME": str(home), "TMPDIR": str(home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC",
        "PYTHONPATH": str(source), "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "NO_PROXY": "*", "no_proxy": "*", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": str(home / "absent-config"),
        "AWS_SHARED_CREDENTIALS_FILE": str(home / "absent-credentials"),
    }


def verify_raw(raw, provenance):
    need(raw.is_dir() and not raw.is_symlink()
         and {p.name for p in raw.iterdir()} == RAW_FILES, "missing or extraneous raw evidence")
    names = junit_census(read(raw / "junit.xml"))
    summary = check_consumers(json.loads(read(raw / "ordinary-consumers.json")), provenance)
    return {
        "status": STATUS, "packet": PACKET, "adapter": ADAPTER,
        "provenance": provenance, "census_sha256": digest(encode(names)),
        "raw_sha256": _hashes(raw, RAW_FILES), "summary": summary,
    }


def verify_s3_advisory(evidence, context, baseline, candidate, anchor):
    provenance = checked_context(baseline, candidate, anchor, context)
    observed = verify_raw(evidence / "s3-advisory", provenance)
    need(json.loads(read(evidence / "s3-advisory-complete.json")) == observed,
         "S3 advisory completion receipt differs from independently checked raw evidence")
    return observed["summary"]


def run(baseline, candidate, anchor, evidence, workroot, context):
    candidate = candidate.resolve()
    need(HERE == candidate / "scripts/perf/v143", "wrong adapter import")
    before = checked_context(baseline, candidate, anchor, context)
    raw = evidence / "s3-advisory"
    raw.mkdir()
    work = workroot / "s3-advisory-work"
    work.mkdir()
    home = work / "home"
    home.mkdir()
    with (raw / "pytest.log").open("xb") as log:
        p = subprocess.run([
            sys.executable, "-B", "-s", str(HERE / "case_s3_advisory.py"), "--focused",
            str(candidate), str(raw), str(work),
        ], cwd=work, env=_env(candidate, home), stdout=log, stderr=subprocess.STDOUT, timeout=240)
    need(p.returncode == 0, "S3 ordinary focused test process failed; see pytest.log")
    need(before == checked_context(baseline, candidate, anchor, context), "source changed during qualification")
    report = verify_raw(raw, before)
    put(evidence / "s3-advisory-complete.json", report)
    verify_s3_advisory(evidence, context, baseline, candidate, anchor)


if __name__ == "__main__":
    need(len(sys.argv) == 5 and sys.argv[1] == "--focused", "ordinary focused child only")
    _child(*map(lambda p: Path(p).resolve(), sys.argv[2:]))
