"""Explicit scoped recipe admission; no fallback to an arbitrary glob."""

import json
import os
from pathlib import Path

from guard import (
    LOCAL_PROVENANCE_CORRECTION_FILES,
    LOCAL_PROVENANCE_CORRECTION_KIND,
    MOCKED_FIXTURE,
    MOCKED_FIXTURE_NEW_SHA,
    MOCKED_MAINTENANCE_WORK,
    PIN,
    TREE,
    checkout,
    classify,
    digest,
    git,
    need,
    pin,
)

H_FILES = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in ("ci.py", "compare.py", "entry.py", "guard.py", "test_guard.py", "README.md")
        ),
    }
)
DRAWER_FIXTURE = "tests/browser/checks/a11y.mjs"
DRAWER_MAINTENANCE_FILES = frozenset(
    {
        DRAWER_FIXTURE,
        *(
            "scripts/perf/v143/" + p
            for p in ("guard.py", "recipes.py", "test_guard.py", "README.md")
        ),
    }
)
MOCKED_MAINTENANCE_FILES = frozenset(
    {
        MOCKED_FIXTURE,
        *(
            "scripts/perf/v143/" + p
            for p in ("guard.py", "recipes.py", "test_guard.py", "README.md")
        ),
    }
)


# Release-bounded final-parent wiring only; not H_FILES or a product recipe.
FINAL_SMOKE_PATH = ".github/workflows/ram-kind-smoke.yml"
FINAL_SMOKE_OLD_BLOB = "8ff24df974e5affa99eb7489b4c4f890bcf375bc"
FINAL_SMOKE_NEW_BLOB = "565a21d26ec253511f7573035d698172757f092d"
FINAL_SMOKE_NEW_SHA = "fc16506939ff09bd284e11fc6294b0a77e86638651072ae5470e43f4464bb27d"

# One ordinary test fixture correction, not a version path or product packet.
FINAL_COUNTER_TEST_PATH = "tests/unit/test_counter_delta.py"
FINAL_COUNTER_TEST_OLD_BLOB = "f1f9ff774623e4bd1014cf8b832c7ef075bc3c42"
FINAL_COUNTER_TEST_NEW_BLOB = "df1b219ce0e65d62b6b71e01a6ac77be858b6da9"
FINAL_COUNTER_TEST_NEW_SHA = "7e0ffa3341c897ba2a9ec3bd744d84194a068721485d478c3cb6231833034993"


# Precisely the candidate-only release metadata and deployed test version
# adjustment. The pinned installed benchmark source and dependency graph stay
# v1.14.2. Every old blob is identical at PIN and the reviewed main base.
FINAL_VERSION_FILES = {
    "helm/Chart.yaml": (
        "840c7af72c2750dc7156b6904fd8d5e1a12b7463",
        "cc0a40297043aed9421245d2e65da07d225afecf",
        "81b3140d2c5ceb0c9d6f1fa1eedae59e28dca64a9178f2056e92e000310c851a",
    ),
    "helm/values-template.yaml": (
        "2adbcf2177a0376b08b996c1d6a29370674ef57b",
        "530715edf1fff84adddae91cd5e58005a7ae7937",
        "07f3408e35e77a7972f4a0d74974221b0ea5cc58cdf1a2ae818dd58395e56d33",
    ),
    "pyproject.toml": (
        "0c3b4cc6d73665983dde92941c1110cc7e850c51",
        "9c283200a7a9e60628f5d964e18c089ac34da950",
        "95cca785b870b983d279faae685ad5216593ff50d5d7fdc2ea4d6742baa40748",
    ),
    "tests/browser/deployed-kind-pipelines.py": (
        "5824387f954330625f498663fe29cf6f46858ca2",
        "91d4c650f01bd3ecedbc11dd21e86eb77b12a290",
        "471eb967a1d5714e54f86dedd1b78badbf2920290907a4b78dccf9a9334889f8",
    ),
    "tests/browser/fixtures/meta.json": (
        "b9cf8427c726781de2ebb247d3c5e09697cf4251",
        "b056f5e8879af9c5337292bbcbf41eee156e859b",
        "609b0ba2e0949c4961edbcd42afbe9dd9317947fc425f4113db5f80d33fff60d",
    ),
    "tram/ui-next/package-lock.json": (
        "9cc97c6956c7a1124d4813b2cb3dc58d0cca93cf",
        "c01fd639fdf5a403fe43ddde5b5157cebb38aac4",
        "90131d61c323130496e454d70f083ef6ef7c40dbef8661b23c8d9e5f9c16a3a0",
    ),
    "tram/ui-next/package.json": (
        "05e9cd74ed95b0b0f5fe2e714a4a50ac5f9d6ab7",
        "154e10aff06fb2c5862dff2c4cd02c89662be426",
        "dd8e58feea7b9eb235b0aae249937c84351e97e40f6eaa6f0843857662b62600",
    ),
    "tram/ui/package-lock.json": (
        "244dce292bbed9867d8acd87b1b93d8ee499ec65",
        "a019727cca67902a3ae7175967640fb3af18672e",
        "f6f89d3f0f802c0a56163d8db06a19c2a687995aad269066e422fbf7058bb789",
    ),
    "tram/ui/package.json": (
        "fb954785815705108a165ad49359bfbba55a8f97",
        "b8f2b9c08e56232d5fceb4566777727df0282454",
        "3ec85732203311fc55565ba5d0a54705e2797103d908c3aa6dd29bcddca9da7b",
    ),
}

def verify_final_parent_smoke(root, event, env, record):
    need(
        event["number"] == 161
        and classify(event, env) == ("parent", (), record["base"], record["head"])
        and record["mode"] == "parent"
        and "event_mode" not in record
        and record["baseline"] == PIN
        and record["merge"] == env["sha"]
        and git(root, "rev-parse", "HEAD") == record["merge"]
        and git(root, "show", "-s", "--format=%P", record["merge"]).split()
        == [record["base"], record["head"]],
        "final smoke requires actual PR161 normal parent context",
    )
    entries = {}
    for role, rev, blob in (
        ("release", PIN, FINAL_SMOKE_OLD_BLOB),
        ("base", record["base"], FINAL_SMOKE_OLD_BLOB),
        ("head", record["head"], FINAL_SMOKE_NEW_BLOB),
        ("merge", record["merge"], FINAL_SMOKE_NEW_BLOB),
    ):
        need(
            git(root, "ls-tree", rev, "--", FINAL_SMOKE_PATH)
            == f"100644 blob {blob}\t{FINAL_SMOKE_PATH}",
            f"wrong reviewed final smoke {role} blob or mode",
        )
        entries[role] = {"commit": rev, "mode": "100644", "blob": blob}
    path = Path(root) / FINAL_SMOKE_PATH
    need(
        not path.is_symlink()
        and path.is_file()
        and path.resolve().is_relative_to(Path(root).resolve())
        and not git(root, "status", "--porcelain", "--untracked-files=all", "--", FINAL_SMOKE_PATH)
        and digest(path.read_bytes()) == FINAL_SMOKE_NEW_SHA,
        "dirty or nonregular reviewed final smoke working file",
    )
    return {"path": FINAL_SMOKE_PATH, "entries": entries, "working_sha256": FINAL_SMOKE_NEW_SHA}


def verify_final_parent_version(root, record):
    """Only called after the exact normal-parent smoke context is verified."""
    files = {}
    for path, (old_blob, new_blob, new_sha) in FINAL_VERSION_FILES.items():
        entries = {}
        for role, rev, blob in (
            ("release", PIN, old_blob),
            ("base", record["base"], old_blob),
            ("head", record["head"], new_blob),
            ("merge", record["merge"], new_blob),
        ):
            need(
                git(root, "ls-tree", rev, "--", path) == f"100644 blob {blob}\t{path}",
                f"wrong reviewed candidate version {role} blob or mode: {path}",
            )
            entries[role] = {"commit": rev, "mode": "100644", "blob": blob}
        working = Path(root) / path
        need(
            working.is_file()
            and not working.is_symlink()
            and working.resolve().is_relative_to(Path(root).resolve())
            and not git(root, "status", "--porcelain", "--untracked-files=all", "--", path)
            and digest(working.read_bytes()) == new_sha,
            "dirty or nonregular reviewed candidate version working file: " + path,
        )
        files[path] = {"entries": entries, "working_sha256": new_sha}
    return {"candidate": "1.14.3", "benchmark_baseline": "1.14.2", "files": files}


def verify_final_counter_test(root, record):
    """Only called after the exact final normal-parent smoke context is verified."""
    entries = {}
    for role, rev, blob in (
        ("release", PIN, FINAL_COUNTER_TEST_OLD_BLOB),
        ("base", record["base"], FINAL_COUNTER_TEST_OLD_BLOB),
        ("head", record["head"], FINAL_COUNTER_TEST_NEW_BLOB),
        ("merge", record["merge"], FINAL_COUNTER_TEST_NEW_BLOB),
    ):
        need(
            git(root, "ls-tree", rev, "--", FINAL_COUNTER_TEST_PATH)
            == f"100644 blob {blob}\t{FINAL_COUNTER_TEST_PATH}",
            f"wrong reviewed counter timing test {role} blob or mode",
        )
        entries[role] = {"commit": rev, "mode": "100644", "blob": blob}
    working = Path(root) / FINAL_COUNTER_TEST_PATH
    need(
        working.is_file()
        and not working.is_symlink()
        and working.resolve().is_relative_to(Path(root).resolve())
        and not git(root, "status", "--porcelain", "--untracked-files=all", "--", FINAL_COUNTER_TEST_PATH)
        and digest(working.read_bytes()) == FINAL_COUNTER_TEST_NEW_SHA,
        "dirty or nonregular reviewed counter timing test working file",
    )
    return {"path": FINAL_COUNTER_TEST_PATH, "entries": entries, "working_sha256": FINAL_COUNTER_TEST_NEW_SHA}


def verify_mocked_readiness_fixture(root):
    p = Path(root) / MOCKED_FIXTURE
    need(
        not p.is_symlink() and p.is_file() and p.resolve().is_relative_to(Path(root).resolve()),
        "missing or nonregular mocked readiness fixture",
    )
    need(
        digest(p.read_bytes()) == MOCKED_FIXTURE_NEW_SHA,
        "wrong reviewed mocked readiness fixture bytes",
    )


LOCAL_PRODUCT = frozenset(
    {
        "tram/models/pipeline.py",
        "tram/pipeline/linter.py",
        "docs/connectors.md",
        "tests/unit/test_rest_local_part_identity.py",
    }
)
LOCAL_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/case_nlocal.py",
        "scripts/perf/v143/nlocal_worker.py",
    }
)
SHARD_PRODUCT = frozenset(
    {
        "tram/pipeline/executor.py",
        "tram/pipeline/process_sharding.py",
        "tests/unit/test_perf_c02_csv_sharding.py",
        "tests/unit/test_g02_explicit_local_filter.py",
    }
)
SHARD_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/case_shard_ack.py",
        "scripts/perf/v143/shard_deployed.py",
        "scripts/perf/v143/shard_probe.py",
    }
)
AUTH_PRODUCT = frozenset(
    {
        "tests/unit/test_run_history_scoped_page.py",
        "tram/api/routers/runs.py",
        "tram/api/run_history_view.py",
        "tram/pipeline/manager.py",
    }
)
AUTH_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/auth_gate.py",
        "scripts/perf/v143/auth_trial.py",
        "scripts/perf/v143/case_auth.py",
        "scripts/perf/v143/test_case_auth.py",
    }
)
WINDOW_PRODUCT = frozenset(
    {
        "docs/transforms.md",
        "tests/unit/test_window_aggregate_structured.py",
        "tram/api/config_schema.py",
        "tram/api/routers/pipelines.py",
        "tram/core/exceptions.py",
        "tram/models/pipeline.py",
        "tram/persistence/db.py",
        "tram/pipeline/controller.py",
        "tram/pipeline/executor.py",
        "tram/pipeline/state_store.py",
        "tram/transforms/window_aggregate.py",
    }
)
WINDOW_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/window_gate.py",
        "scripts/perf/v143/case_window.py",
        "scripts/perf/v143/test_window_adapter.py",
        "scripts/perf/v143/window_probe.py",
    }
)
SLOTS_ID_PRODUCT = frozenset(
    {
        "tram/pipeline/controller.py",
        "tram/api/routers/_stream_views.py",
        "tram/api/routers/health.py",
        "tram/api/routers/pipelines.py",
        "tests/unit/test_count1_placement.py",
        "tests/unit/test_pipelines_router_placement.py",
        "tests/unit/test_slot_identity.py",
    }
)
SLOTS_ID_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/slots_gate.py",
        "scripts/perf/v143/case_slots_id.py",
        "scripts/perf/v143/slots_probe.py",
        "scripts/perf/v143/test_slots_adapter.py",
    }
)
FRONTIER_PRODUCT = frozenset(
    {
        "tram/connectors/kafka/source.py",
        "tests/unit/test_kafka_frontier_autocommit.py",
    }
)
FRONTIER_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/case_frontier.py",
        "scripts/perf/v143/frontier_gate.py",
        "scripts/perf/v143/frontier_probe.py",
        "scripts/perf/v143/test_frontier_adapter.py",
    }
)
S3_ADVISORY = "S3-ADVISORY"
S3_ADVISORY_PRODUCT = frozenset(
    {
        "tram/pipeline/linter.py",
        "docs/connectors.md",
        "tests/unit/test_rest_s3_key_advisory.py",
    }
)
S3_ADVISORY_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/case_s3_advisory.py",
        "scripts/perf/v143/test_s3_advisory_adapter.py",
    }
)
ES_LIFECYCLE = "LIFE-SRC.elasticsearch-source"
ES_LIFECYCLE_PRODUCT = frozenset(
    {
        "tram/connectors/elasticsearch/source.py",
        "tests/unit/test_elasticsearch_source_lifecycle.py",
    }
)
ES_LIFECYCLE_HARNESS = frozenset(
    {
        "scripts/perf/v143/recipes.py",
        "scripts/perf/v143/case_es_lifecycle.py",
        "scripts/perf/v143/es_lifecycle_gate.py",
        "scripts/perf/v143/es_lifecycle_probe.py",
        "scripts/perf/v143/test_es_lifecycle_adapter.py",
    }
)
SORT_POLICY = "SORT-POLICY"
SORT_POLICY_PRODUCT = frozenset(
    {
        "tram/transforms/sort.py",
        "docs/transforms.md",
        "tests/unit/test_sort_policy_contract.py",
    }
)
SORT_POLICY_HARNESS = frozenset(
    {
        "scripts/perf/v143/" + p
        for p in ("recipes.py", "guard.py", "test_guard.py", "README.md", "case_sort_policy.py")
    }
)
PARQUET_PART_ADVISORY = "PARQUET-PART-ADVISORY"
PARQUET_PART_PRODUCT = frozenset(
    {
        "docs/connectors.md",
        "tests/unit/test_parquet_part_contract.py",
    }
)
PARQUET_PART_HARNESS = frozenset(
    {
        "scripts/perf/v143/" + p
        for p in (
            "recipes.py",
            "guard.py",
            "test_guard.py",
            "README.md",
            "case_parquet_part_advisory.py",
            "case_s3_advisory.py",
        )
    }
)
WS_CLEAN_EOF = "WS-CLEAN-EOF"
WS_CLEAN_EOF_PACKET = "LIFE-SRC.websocket-source"
WS_CLEAN_EOF_SCOPE = "partial A0441 normal code1000, reconnect:false, finite Local output only"
WS_CLEAN_EOF_PRODUCT = frozenset(
    {
        "tram/connectors/websocket/source.py",
        "tests/unit/test_websocket_normal_close.py",
    }
)
WS_CLEAN_EOF_HARNESS = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in (
                "ci.py",
                "guard.py",
                "recipes.py",
                "test_guard.py",
                "README.md",
                "case_ws_clean_eof.py",
                "ws_clean_eof_probe.py",
                "ws_clean_eof_gate.py",
                "test_ws_clean_eof_adapter.py",
            )
        ),
    }
)
INFLUX_PRECISION = "INFLUX-PRECISION"
INFLUX_PRODUCT = frozenset(
    {
        "tram/connectors/influxdb/sink.py",
        "tests/unit/test_influxdb_connectors.py",
        "tests/integration/test_influxdb_precision.py",
    }
)
INFLUX_HARNESS = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in (
                "guard.py",
                "recipes.py",
                "ci.py",
                "test_guard.py",
                "README.md",
                "case_influx_precision.py",
                "influx_precision_gate.py",
                "influx_precision_probe.py",
                "test_influx_precision_adapter.py",
            )
        ),
    }
)
INFLUX_SOURCE_NATIVE_TIME = "INFLUX-SOURCE-NATIVE-TIME"
INFLUX_SOURCE_PACKET = "LIFE-SRC.influxdb-source"
INFLUX_SOURCE_SCOPE = "partial A0267 ordinary native aware timestamp JSON only; not cleanup or E13"
INFLUX_SOURCE_PRODUCT = frozenset(
    {
        "tram/connectors/influxdb/source.py",
        "tests/unit/test_influxdb_source_native_timestamps.py",
    }
)
# Separately reviewed CI-test maintenance, not an A0267 runtime/optimization finding.
INFLUX_SOURCE_TEST_MAINTENANCE = frozenset({"tests/unit/test_executor.py"})
INFLUX_SOURCE_HARNESS = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in (
                "guard.py",
                "recipes.py",
                "ci.py",
                "test_guard.py",
                "README.md",
                "case_influx_source_native_time.py",
                "influx_source_native_time_gate.py",
                "influx_source_native_time_probe.py",
                "test_influx_source_native_time_adapter.py",
            )
        ),
    }
)
LOCAL_EMPTY_STABILITY = "LOCAL-EMPTY-STABILITY"
LOCAL_EMPTY_PACKET = "E09-FILES.local-source"
LOCAL_EMPTY_SCOPE = "partial A0290 empty initial observation stability only; not A0291, E09, LIFE or SHARD"
LOCAL_EMPTY_PRODUCT = frozenset({
    "tram/connectors/local/source.py",
    "tests/unit/test_local_empty_stability.py",
    "docs/connectors.md",
})
LOCAL_EMPTY_HARNESS = frozenset({
    ".github/workflows/perf-v143.yml",
    *("scripts/perf/v143/" + p for p in (
        "guard.py", "recipes.py", "ci.py", "test_guard.py", "README.md",
        "case_local_empty_stability.py", "local_empty_stability_gate.py",
        "local_empty_stability_probe.py", "test_local_empty_stability_adapter.py",
        "local_empty_guide.py", "case_s3_advisory.py", "case_parquet_part_advisory.py",
        "local_empty_stability_plan.json",
    )),
})

PROTOBUF_LOCAL_IDENTITY = "PROTOBUF-LOCAL-IDENTITY"
PROTOBUF_LOCAL_PACKET = "CODEC-CONTRACT.protobuf-serializer"
PROTOBUF_LOCAL_SCOPE = (
    "partial A0801 ordinary local selected self-contained proto3 identity only; not full CODEC"
)
PROTOBUF_LOCAL_PRODUCT = frozenset(
    {
        "tram/serializers/protobuf_serializer.py",
        "tests/unit/test_protobuf_serializer.py",
        "tests/unit/test_protobuf_local_schema_identity.py",
    }
)
PROTOBUF_LOCAL_HARNESS = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in (
                "guard.py",
                "recipes.py",
                "ci.py",
                "test_guard.py",
                "README.md",
                "case_protobuf_local_identity.py",
                "protobuf_local_identity_gate.py",
                "protobuf_local_identity_probe.py",
                "test_protobuf_local_identity_adapter.py",
            )
        ),
    }
)
QUALIFICATIONS = {
    S3_ADVISORY: "dev,manager,s3",
    ES_LIFECYCLE: "dev,elasticsearch",
    WS_CLEAN_EOF: "dev,websocket",
    INFLUX_PRECISION: "dev,influxdb",
    INFLUX_SOURCE_NATIVE_TIME: "dev,influxdb",
    LOCAL_EMPTY_STABILITY: "shared-standard",
    PROTOBUF_LOCAL_IDENTITY: "dev,protobuf_ser",
}
DEDICATED = {"auth-postgres": "AUTH", "frontier-linux": "FRONTIER"}
ADAPTERS = {
    "N-LOCAL": {
        "required": LOCAL_PRODUCT,
        "activation": LOCAL_PRODUCT - {"tram/models/pipeline.py", "docs/connectors.md"},
        "job": "standard",
        "files": LOCAL_HARNESS,
        "module": "case_nlocal",
        "receipt": "nlocal-complete.json",
        "extras": "msgpack_ser,dev,manager",
    },
    "SHARD-ACK": {
        "required": SHARD_PRODUCT,
        "activation": SHARD_PRODUCT - {"tram/pipeline/executor.py"},
        "job": "standard",
        "files": SHARD_HARNESS,
        "module": "case_shard_ack",
        "receipt": "shard-complete.json",
        "extras": "msgpack_ser,dev,manager,parquet",
    },
    "AUTH": {
        "required": AUTH_PRODUCT,
        "activation": AUTH_PRODUCT,
        "files": AUTH_HARNESS,
        "job": "auth-postgres",
        "module": "case_auth",
        "receipt": "auth-report.json",
        "extras": "dev,manager",
    },
    "WINDOW": {
        "required": WINDOW_PRODUCT,
        "activation": frozenset(
            {
                "tram/transforms/window_aggregate.py",
                "tests/unit/test_window_aggregate_structured.py",
            }
        ),
        "files": WINDOW_HARNESS,
        "job": "standard",
        "module": "case_window",
        "receipt": "window-complete.json",
        "extras": "msgpack_ser,dev,manager",
    },
    "SLOTS-ID": {
        "packet": "SLOTS",
        "scope": "partial A0101 placement identity/read view only; not SLOTS-FENCE or OUTCOME",
        "required": SLOTS_ID_PRODUCT,
        "activation": frozenset(
            {"tests/unit/test_slot_identity.py", "tram/api/routers/_stream_views.py"}
        ),
        "files": SLOTS_ID_HARNESS,
        "job": "standard",
        "module": "case_slots_id",
        "receipt": "slots-id-complete.json",
        "extras": "msgpack_ser,dev,manager",
    },
    "FRONTIER": {
        "packet": "FRONTIER",
        "scope": "A0278 bounded auto-commit frontier only; not A0279 lag or manual-direct retention",
        "required": FRONTIER_PRODUCT,
        "activation": FRONTIER_PRODUCT,
        "job": "frontier-linux",
        "files": FRONTIER_HARNESS,
        "module": "case_frontier",
        "receipt": "frontier-complete.json",
        "extras": "dev,manager,kafka,metrics",
    },
    S3_ADVISORY: {
        "packet": "N-CLOUD.s3-sink",
        "scope": "partial A0617 L017 advisory lint/docs only; not runtime naming or provider delivery",
        "required": S3_ADVISORY_PRODUCT,
        "activation": frozenset({"tests/unit/test_rest_s3_key_advisory.py"}),
        "job": "standard",
        "files": S3_ADVISORY_HARNESS,
        "module": "case_s3_advisory",
        "receipt": "s3-advisory-complete.json",
        "extras": "dev,manager,s3",
    },
    ES_LIFECYCLE: {
        "packet": ES_LIFECYCLE,
        "scope": "A0219 supported normal ES source lifecycle cleanup only; offline synthetic ordinary inputs",
        "required": ES_LIFECYCLE_PRODUCT,
        "activation": ES_LIFECYCLE_PRODUCT,
        "job": "standard",
        "files": ES_LIFECYCLE_HARNESS,
        "module": "case_es_lifecycle",
        "receipt": "es-lifecycle-complete.json",
        "extras": "dev,elasticsearch",
    },
    SORT_POLICY: {
        "packet": SORT_POLICY,
        "scope": "A1082 compatibility clarification only; no sort algorithm, config, or P13 speed change",
        "required": SORT_POLICY_PRODUCT,
        "activation": frozenset({"tests/unit/test_sort_policy_contract.py"}),
        "job": "standard",
        "files": SORT_POLICY_HARNESS,
        "module": "case_sort_policy",
        "receipt": "sort-policy-complete.json",
        "extras": "msgpack_ser,dev,manager",
    },
    PARQUET_PART_ADVISORY: {
        "packet": "CODEC-CONTRACT.parquet-serializer",
        "scope": "partial A0766 Parquet per-part schema advisory only; no E06 or runtime change",
        "required": PARQUET_PART_PRODUCT,
        "activation": frozenset({"tests/unit/test_parquet_part_contract.py"}),
        "job": "standard",
        "files": PARQUET_PART_HARNESS,
        "module": "case_parquet_part_advisory",
        "receipt": "parquet-part-complete.json",
        "extras": "msgpack_ser,dev,manager,parquet",
    },
    WS_CLEAN_EOF: {
        "packet": WS_CLEAN_EOF_PACKET,
        "scope": WS_CLEAN_EOF_SCOPE,
        "required": WS_CLEAN_EOF_PRODUCT,
        "activation": frozenset({"tests/unit/test_websocket_normal_close.py"}),
        "job": "standard",
        "files": WS_CLEAN_EOF_HARNESS,
        "module": "case_ws_clean_eof",
        "receipt": "ws-clean-eof-complete.json",
        "extras": "dev,websocket",
    },
    INFLUX_PRECISION: {
        "packet": "PRECISION",
        "scope": "partial A0523 supported InfluxDB SDK precision only; no E13, OUTCOME or CODEC",
        "required": INFLUX_PRODUCT,
        "activation": frozenset({"tests/integration/test_influxdb_precision.py"}),
        "job": "standard",
        "files": INFLUX_HARNESS,
        "module": "case_influx_precision",
        "receipt": "influx-precision-complete.json",
        "extras": "dev,influxdb",
    },
    INFLUX_SOURCE_NATIVE_TIME: {
        "packet": INFLUX_SOURCE_PACKET,
        "scope": INFLUX_SOURCE_SCOPE,
        "required": INFLUX_SOURCE_PRODUCT | INFLUX_SOURCE_TEST_MAINTENANCE,
        "activation": frozenset({"tests/unit/test_influxdb_source_native_timestamps.py"}),
        "job": "standard",
        "files": INFLUX_SOURCE_HARNESS,
        "module": "case_influx_source_native_time",
        "receipt": "influx-source-native-time-complete.json",
        "extras": "dev,influxdb",
    },
    LOCAL_EMPTY_STABILITY: {
        "packet": LOCAL_EMPTY_PACKET, "scope": LOCAL_EMPTY_SCOPE,
        "required": LOCAL_EMPTY_PRODUCT,
        "activation": frozenset({"tests/unit/test_local_empty_stability.py"}),
        "job": "standard", "files": LOCAL_EMPTY_HARNESS,
        "module": "case_local_empty_stability",
        "receipt": "local-empty-stability-complete.json",
        "extras": "shared-standard",
    },
    PROTOBUF_LOCAL_IDENTITY: {
        "packet": PROTOBUF_LOCAL_PACKET,
        "scope": PROTOBUF_LOCAL_SCOPE,
        "required": PROTOBUF_LOCAL_PRODUCT,
        "activation": frozenset({"tests/unit/test_protobuf_local_schema_identity.py"}),
        "job": "standard",
        "files": PROTOBUF_LOCAL_HARNESS,
        "module": "case_protobuf_local_identity",
        "receipt": "protobuf-local-identity-complete.json",
        "extras": "dev,protobuf_ser",
    },
}
# Module must have an independently reviewed concrete consumer oracle; a known
# branch name by itself does not confer an adapter or predecessor approval.


# Exactly the previously selected cumulative recipe at the reviewed base tree;
# do not add a packet, silently omit a lane or widen this corrective child.
LOCAL_PROVENANCE_CUMULATIVE_ADAPTERS = (
    "N-LOCAL", "SHARD-ACK", "AUTH", "WINDOW", "SLOTS-ID", "FRONTIER",
    "S3-ADVISORY", "LIFE-SRC.elasticsearch-source", "SORT-POLICY", "PARQUET-PART-ADVISORY",
    "WS-CLEAN-EOF", "INFLUX-PRECISION", "INFLUX-SOURCE-NATIVE-TIME", "LOCAL-EMPTY-STABILITY",
)


def select(kind, packets, changed, release_changes, root, *, event_context=None):
    need(kind in {"child", "parent", LOCAL_PROVENANCE_CORRECTION_KIND}, "unknown selector kind")
    changed = set(changed)
    release_changes = set(release_changes)
    correction = kind == LOCAL_PROVENANCE_CORRECTION_KIND
    version_paths = set(FINAL_VERSION_FILES)
    version_delta = changed & version_paths
    if version_delta:
        need(
            kind == "parent" and packets == ()
            and version_delta == version_paths and version_paths <= release_changes
            and FINAL_SMOKE_PATH in changed and FINAL_SMOKE_PATH in release_changes,
            "candidate version requires exact normal-parent metadata and smoke path set",
        )
    counter_delta = FINAL_COUNTER_TEST_PATH in changed or FINAL_COUNTER_TEST_PATH in release_changes
    if counter_delta:
        need(
            kind == "parent" and packets == ()
            and FINAL_COUNTER_TEST_PATH in changed and FINAL_COUNTER_TEST_PATH in release_changes
            and FINAL_SMOKE_PATH in changed and FINAL_SMOKE_PATH in release_changes,
            "counter timing test requires exact normal-parent smoke context and changed path",
        )
    if FINAL_SMOKE_PATH in changed or (correction and FINAL_SMOKE_PATH in release_changes):
        need(
            kind == "parent" and FINAL_SMOKE_PATH in release_changes,
            "final smoke is normal-parent-only wiring",
        )
    if correction:
        need(packets == (), "mixed Local provenance correction registration")
        need(changed == LOCAL_PROVENANCE_CORRECTION_FILES,
             "Local provenance correction diff must be exact")
        need(LOCAL_PROVENANCE_CORRECTION_FILES <= release_changes
             and MOCKED_MAINTENANCE_FILES <= release_changes,
             "incomplete reviewed cumulative Local provenance correction baseline")
        paths = [Path(root) / p for p in LOCAL_PROVENANCE_CORRECTION_FILES]
        need(all(not p.is_symlink() and p.is_file()
                 and p.resolve().is_relative_to(Path(root).resolve()) for p in paths),
             "missing or nonregular Local provenance correction file")
        # Existing cumulative parent admission and every required recipe still run.
        kind = "parent"
    if kind == "child":
        need(bool(changed), "empty child diff")
        if packets == ():
            # Only the named drawer maintenance branch is classified this way.
            need(changed == DRAWER_MAINTENANCE_FILES, "drawer maintenance diff must be exact")
            paths = [Path(root) / p for p in DRAWER_MAINTENANCE_FILES]
            need(
                all(not p.is_symlink() and p.is_file() for p in paths),
                "missing or nonregular drawer maintenance file",
            )
            return []
        if packets == MOCKED_MAINTENANCE_WORK:
            need(
                changed == MOCKED_MAINTENANCE_FILES,
                "mocked readiness maintenance diff must be exact",
            )
            paths = [Path(root) / p for p in MOCKED_MAINTENANCE_FILES]
            need(
                all(
                    not p.is_symlink()
                    and p.is_file()
                    and p.resolve().is_relative_to(Path(root).resolve())
                    for p in paths
                ),
                "missing or nonregular mocked readiness maintenance file",
            )
            verify_mocked_readiness_fixture(root)
            return []
        need(len(packets) == 1, "unscoped child")
        packet = packets[0]
        if packet == "H":
            need(changed <= H_FILES, "H child includes unowned paths")
            return []
        # Adapter IDs may be narrower than the actual frozen packet name.
        # One explicitly registered recipe per packet until further admission.
        matches = [key for key, spec in ADAPTERS.items() if spec.get("packet", key) == packet]
        need(
            len(matches) == 1,
            "reserved product packet lacks a reviewed case adapter or is ambiguous; not benchmarked",
        )
        adapter = matches[0]
        recipe = ADAPTERS[adapter]
        need(recipe["required"] <= changed, "incomplete product recipe diff")
        need(
            changed <= recipe["required"] | recipe["files"] | H_FILES,
            "child includes unowned paths",
        )
        if adapter == SORT_POLICY:
            need(
                changed == SORT_POLICY_PRODUCT | SORT_POLICY_HARNESS,
                "sort policy child diff must be exact",
            )
        if adapter == PARQUET_PART_ADVISORY:
            need(
                changed == PARQUET_PART_PRODUCT | PARQUET_PART_HARNESS,
                "Parquet part advisory child diff must be exact",
            )
        if adapter == WS_CLEAN_EOF:
            need(
                changed == WS_CLEAN_EOF_PRODUCT | WS_CLEAN_EOF_HARNESS,
                "WS clean EOF child diff must be exact",
            )
        if adapter == INFLUX_PRECISION:
            need(changed == INFLUX_PRODUCT | INFLUX_HARNESS, "Precision child diff must be exact")
        if adapter == INFLUX_SOURCE_NATIVE_TIME:
            need(
                changed
                == INFLUX_SOURCE_PRODUCT | INFLUX_SOURCE_TEST_MAINTENANCE | INFLUX_SOURCE_HARNESS,
                "Influx source native time child diff must be exact",
            )
        if adapter == LOCAL_EMPTY_STABILITY:
            need(changed == LOCAL_EMPTY_PRODUCT | LOCAL_EMPTY_HARNESS,
                 "Local empty stability child diff must be exact")
        if adapter == PROTOBUF_LOCAL_IDENTITY:
            need(
                changed == PROTOBUF_LOCAL_PRODUCT | PROTOBUF_LOCAL_HARNESS,
                "Protobuf local identity recipe diff must be exact",
            )
        active = [adapter]
    else:
        if MOCKED_FIXTURE in release_changes:
            need(
                packets == () and MOCKED_MAINTENANCE_FILES <= release_changes,
                "incomplete or unscoped cumulative mocked readiness maintenance",
            )
            verify_mocked_readiness_fixture(root)
        active = []
        # Exclusive activation markers determine which packet is present.
        # Shared executor/model paths are not by themselves a second packet.
        # Every changed owned path must still have an active owner.
        for packet, recipe in ADAPTERS.items():
            need(
                recipe["activation"] and recipe["activation"] <= recipe["required"],
                "invalid recipe activation",
            )
            if release_changes & recipe["activation"]:
                need(recipe["required"] <= release_changes, "partial parent recipe: " + packet)
                active.append(packet)
        owned_product = set().union(*(r["required"] for r in ADAPTERS.values()))
        active_product = set().union(*(ADAPTERS[p]["required"] for p in active))
        orphan = (release_changes & owned_product) - active_product
        need(not orphan, "partial parent recipe without active owner: " + str(sorted(orphan)))
        approved = set(H_FILES) | {DRAWER_FIXTURE}
        if FINAL_SMOKE_PATH in release_changes:
            need(
                not correction
                and packets == ()
                and FINAL_SMOKE_PATH in changed
                and event_context is not None,
                "final smoke requires actual normal parent event and changed path",
            )
            event, env, record = event_context
            # Retain the actual path census and bind the one additional path to
            # the existing context receipt; all other paths still need owners.
            record["reviewed_final_smoke"] = verify_final_parent_smoke(root, event, env, record)
            approved.add(FINAL_SMOKE_PATH)
            if version_delta:
                record["reviewed_final_version"] = verify_final_parent_version(root, record)
                approved.update(version_paths)
            if counter_delta:
                record["reviewed_final_counter_test"] = verify_final_counter_test(root, record)
                approved.add(FINAL_COUNTER_TEST_PATH)
        if MOCKED_FIXTURE in release_changes:
            approved.add(MOCKED_FIXTURE)
        for packet in active:
            approved.update(ADAPTERS[packet]["required"] | ADAPTERS[packet]["files"])
        unaccounted = {
            p
            for p in release_changes - approved
            if not (p.startswith("docs/") or p in {"README.md", "CHANGELOG.md"})
        }
        need(
            not unaccounted,
            "product/infrastructure changes require explicit reviewed recipes: "
            + str(sorted(unaccounted)),
        )
    for packet in active:
        recipe = ADAPTERS[packet]
        if packet == SORT_POLICY:
            if kind == "parent":
                need(
                    SORT_POLICY_PRODUCT | SORT_POLICY_HARNESS <= release_changes,
                    "partial parent sort policy recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular sort policy recipe file",
            )
        if packet == PARQUET_PART_ADVISORY:
            if kind == "parent":
                need(
                    PARQUET_PART_PRODUCT | PARQUET_PART_HARNESS <= release_changes,
                    "partial parent Parquet part advisory recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular Parquet part advisory recipe file",
            )
        if packet == WS_CLEAN_EOF:
            if kind == "parent":
                need(
                    WS_CLEAN_EOF_PRODUCT | WS_CLEAN_EOF_HARNESS <= release_changes,
                    "partial parent WS clean EOF recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular WS clean EOF recipe file",
            )
        if packet == INFLUX_PRECISION:
            if kind == "parent":
                need(
                    INFLUX_PRODUCT | INFLUX_HARNESS <= release_changes,
                    "partial parent Precision recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular Precision recipe file",
            )
        if packet == INFLUX_SOURCE_NATIVE_TIME:
            if kind == "parent":
                need(
                    INFLUX_SOURCE_PRODUCT | INFLUX_SOURCE_TEST_MAINTENANCE | INFLUX_SOURCE_HARNESS
                    <= release_changes,
                    "partial parent Influx source native time recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular Influx source native time recipe file",
            )
        if packet == LOCAL_EMPTY_STABILITY:
            if kind == "parent":
                need(LOCAL_EMPTY_PRODUCT | LOCAL_EMPTY_HARNESS <= release_changes,
                     "partial parent Local empty stability recipe")
            need(all(not (Path(root) / p).is_symlink()
                     for p in recipe["required"] | recipe["files"]),
                 "nonregular Local empty stability recipe file")
        if packet == PROTOBUF_LOCAL_IDENTITY:
            if kind == "parent":
                need(
                    PROTOBUF_LOCAL_PRODUCT | PROTOBUF_LOCAL_HARNESS <= release_changes,
                    "partial parent Protobuf local identity recipe",
                )
            need(
                all(
                    not (Path(root) / p).is_symlink() for p in recipe["required"] | recipe["files"]
                ),
                "nonregular Protobuf local identity recipe file",
            )
        need(
            all((Path(root) / p).is_file() for p in recipe["files"] | recipe["required"]),
            "missing mandatory recipe file: " + packet,
        )
    if correction:
        need(tuple(active) == LOCAL_PROVENANCE_CUMULATIVE_ADAPTERS,
             "wrong reviewed Local provenance correction cumulative census")
        need(extras(active) == "msgpack_ser,dev,manager,parquet",
             "wrong reviewed Local provenance correction cumulative dependency profile")
    return active


def revalidate_parent_selection(candidate, prepared):
    """Recompute the cumulative admission; never accept a prepared receipt alone."""
    release_changes = git(candidate, "diff", "--name-only", "--no-renames", PIN, "HEAD").splitlines()
    receipt_names = ("reviewed_final_smoke", "reviewed_final_version", "reviewed_final_counter_test")
    final_paths = {FINAL_SMOKE_PATH, *FINAL_VERSION_FILES, FINAL_COUNTER_TEST_PATH}
    if not (set(release_changes) & final_paths):
        need(not any(name in prepared for name in receipt_names), "unexpected final receipt without source delta")
        # Historical cumulative and corrective guide readbacks had no final
        # wiring/version paths; keep their original parent comparison.
        return select("parent", (), (), release_changes, candidate)

    variables = {
        "event": "GITHUB_EVENT_NAME",
        "repo": "GITHUB_REPOSITORY",
        "ref": "GITHUB_REF",
        "sha": "GITHUB_SHA",
    }
    need(
        all(os.environ.get(k) for k in (*variables.values(), "GITHUB_EVENT_PATH",
                                       "GITHUB_WORKSPACE", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")),
        "missing actual final parent event environment",
    )
    root = Path(candidate).resolve()
    need(
        root == Path(os.environ["GITHUB_WORKSPACE"]).resolve()
        and root == Path(git(root, "rev-parse", "--show-toplevel")).resolve()
        and not git(root, "status", "--porcelain", "--untracked-files=all"),
        "final parent readback requires clean actual workspace",
    )
    event_path = Path(os.environ["GITHUB_EVENT_PATH"])
    need(event_path.is_file() and not event_path.is_symlink(), "missing actual final parent event file")
    event = json.loads(event_path.read_text())
    env = {key: os.environ[name] for key, name in variables.items()}
    cl = classify(event, env)
    need(
        cl[:2] == ("parent", ()) and event["number"] == 161
        and prepared.get("mode") == "parent" and "event_mode" not in prepared
        and prepared.get("pr") == event["number"]
        and prepared.get("run") == os.environ["GITHUB_RUN_ID"]
        and prepared.get("attempt") == os.environ["GITHUB_RUN_ATTEMPT"]
        and prepared.get("workflow") == ".github/workflows/perf-v143.yml"
        and prepared.get("registered_work") == []
        and prepared.get("release_pin") == PIN and prepared.get("release_tree") == TREE,
        "final parent readback prepared event/run/role drift",
    )
    pin(root)
    record = checkout(root, cl, env["sha"], PIN)
    need(
        all(key in prepared and prepared[key] == value for key, value in record.items()),
        "final parent readback prepared source refs/tree drift",
    )
    changed = git(root, "diff", "--name-only", "--no-renames", record["base"], record["merge"]).splitlines()
    need(prepared.get("changed_paths") == changed, "final parent readback prepared path census drift")
    fresh = dict(record)
    active = select(cl[0], cl[1], changed, release_changes, root, event_context=(event, env, fresh))
    for name in receipt_names:
        need(
            (name in fresh) == (name in prepared)
            and (name not in fresh or fresh[name] == prepared[name]),
            "final parent readback prepared receipt drift: " + name,
        )
    need(active == prepared.get("active_adapters"), "final parent readback prepared adapter census drift")
    return active


def route(active, job):
    need(job in {"standard", *DEDICATED}, "unknown runner lane")
    need(
        len(active) == len(set(active)) and all(p in ADAPTERS for p in active),
        "unknown adapter or duplicate",
    )
    return [p for p in active if ADAPTERS[p]["job"] == job]


def qualification_extras(active, packet):
    need(packet in QUALIFICATIONS, "unknown ordinary qualification")
    if packet not in route(active, "standard"):
        return None
    profile = ADAPTERS[packet]["extras"]
    need(
        profile == QUALIFICATIONS[packet], "unregistered ordinary qualification dependency profile"
    )
    return profile


def s3_advisory_extras(active):
    return qualification_extras(active, S3_ADVISORY)


def es_lifecycle_extras(active):
    return qualification_extras(active, ES_LIFECYCLE)


def ws_clean_eof_extras(active):
    return qualification_extras(active, WS_CLEAN_EOF)


def influx_precision_extras(active):
    return qualification_extras(active, INFLUX_PRECISION)


def influx_source_native_time_extras(active):
    return qualification_extras(active, INFLUX_SOURCE_NATIVE_TIME)


def local_empty_stability_extras(active):
    return qualification_extras(active, LOCAL_EMPTY_STABILITY)


def protobuf_local_identity_extras(active):
    return qualification_extras(active, PROTOBUF_LOCAL_IDENTITY)


def extras(active, job="standard"):
    selected_packets = route(active, job)
    if job == "frontier-linux":
        need(
            selected_packets == ["FRONTIER"]
            and ADAPTERS["FRONTIER"]["extras"] == "dev,manager,kafka,metrics",
            "FRONTIER dedicated job is not selected",
        )
        return "dev,manager,kafka,metrics"
    if job == "auth-postgres":
        need(
            selected_packets == ["AUTH"] and ADAPTERS["AUTH"]["extras"] == "dev,manager",
            "AUTH service job is not selected",
        )
        return "dev,manager"
    # Each selected adapter has a fixed reviewed profile. Only explicitly
    # allowed unions may be installed; the workflow repeats this allowlist.
    order = ("msgpack_ser", "dev", "manager", "parquet")
    profiles = {"msgpack_ser", "msgpack_ser,dev,manager", "msgpack_ser,dev,manager,parquet"}
    need(all(p in ADAPTERS for p in active), "unknown adapter dependency profile")
    selected = {"msgpack_ser"}
    for p in selected_packets:
        if p in QUALIFICATIONS:
            # Late same-runner substep after the old measured standard dependencies have finished.
            # Local empty stability reuses the exact shared standard env.
            need(qualification_extras(active, p) is not None, "unregistered qualification substep")
            continue
        profile = ADAPTERS[p]["extras"]
        need(profile in profiles, "unregistered adapter dependency profile")
        selected.update(profile.split(","))
    union = ",".join(n for n in order if n in selected)
    need(
        union in profiles and set(union.split(",")) == selected,
        "unregistered adapter dependency union",
    )
    return union
