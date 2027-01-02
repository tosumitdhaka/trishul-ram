"""Frozen tag and PR context contracts for the v1.14.3 harness."""

import hashlib
import json
import re
import subprocess
from pathlib import Path

R = "tosumitdhaka/trishul-ram"
PARENT = "perf/v1.14.3-integration"
MAINTENANCE_BRANCH = "qa/v1.14.3-drawer-readiness"
# This is a release-bounded QA-only route, not a frozen product/audit packet.
MOCKED_MAINTENANCE_BRANCH = "perf/v1.14.3-mocked-readiness-test-maintenance"
MOCKED_MAINTENANCE_WORK = ("QA-MOCKED-READINESS",)
MOCKED_FIXTURE = "tests/unit/test_stream_amqp_progress.py"
MOCKED_FIXTURE_OLD_BLOB = "300fbda39c08cf66a58dbea109e62744d82dfb5b"
MOCKED_FIXTURE_NEW_BLOB = "83d9b740d65b19bebf59e43ed319a516b63f9856"
MOCKED_FIXTURE_NEW_SHA = "3fcb6cd9fdba91e93fc86951f1d089384b71320822c4b04a986584ae67567323"
# This one corrective QA child must replay the exact existing cumulative recipe.
# Its event classification is deliberately distinct from parent or product work.
LOCAL_PROVENANCE_CORRECTION_BRANCH = "perf/v1.14.3-local-provenance-guard"
LOCAL_PROVENANCE_CORRECTION_KIND = "cumulative-correction"
LOCAL_PROVENANCE_BASE_TREE = "da86ffb5c440e084328d653f5ba4a843e74082ff"
LOCAL_PROVENANCE_CORRECTION_FILES = frozenset({
    ".github/workflows/perf-v143.yml",
    *("scripts/perf/v143/" + p for p in (
        "README.md", "ci.py", "guard.py", "recipes.py", "test_guard.py",
        "local_empty_stability_gate.py", "test_local_empty_stability_adapter.py",
    )),
})
LOCAL_PROVENANCE_BLOBS = {
    ".github/workflows/perf-v143.yml": ("af8e68fe165d12324312fb89f770db4399aa4b9e", "81124fae17eb5e2140f9a75fb829f16fa1886c43"),
    "scripts/perf/v143/local_empty_stability_gate.py": (
        "1442b0b1fd6fe44924e6342c9e46f3540f7ae291", "da6cad5dae35264a72eedb4a1b4636185da1074e"
    ),
    "scripts/perf/v143/test_local_empty_stability_adapter.py": (
        "a89cfa8199b030841d7d2515d2306085d278d379", "b85f1c2fd6c258d97da0acae68d1367fcd0ea68d"
    ),
}
# The actual first #181 head failed ordinary Ruff imports before tests. Only
# this one reviewed non-force lint followup may extend that precise lineage.
# The revised guard itself is covered by independent exact source review, not
# an impossible self-referential new-blob lock. Its old blob and regular mode
# are required, and both non-self corrected files have exact new-blob locks.
LOCAL_PROVENANCE_LINT_BASE = "b52fc60d389e2ea9b1621695948e422b65a95f49"
LOCAL_PROVENANCE_LINT_INITIAL_HEAD = "083aeee7d104cfa209da9fc8a84795d342748eb8"
LOCAL_PROVENANCE_LINT_INITIAL_TREE = "9acc073f9f5480c99a2ce71e704f4fc171b11cc4"
LOCAL_PROVENANCE_LINT_BLOBS = {
    "scripts/perf/v143/ci.py": ("541e6b0e6399ee0ed07a01277ebbb4ab94a26517", "d38078182c08ae20eabd4ec8fee92938c22d10a6"),
    "scripts/perf/v143/test_guard.py": ("bbdc4053356581de02cc10892b7b2d4e8ba4067a", "5a6f3881d4a44c6bde8b905c928a41da07d0c793"),
    "scripts/perf/v143/guard.py": ("2dd343e44a5f2deb71e95511801e4e25e4d3af29", None),
}
PIN = "3384d0b3c9ac890d4a7c0136e9a7944b115fb7e2"
TREE = "849492937dd803f6e5e68cd9fb0162ea07f542b2"
TAGOBJ = "d77c81a8f721d31cabf9a5cf8152ca7c52f0482b"
MAP = "1855bf513d023f6934830a1d55e6cc3b5ab15f4c25fed90955ac23b0afc74e05"
PLAN = "f4f4ac6e47733d99761664b93e0c7e1a727c32586c95444239117cfdc4dcdcca"
REG = {
    "perf/v1.14.3-harness": ("H",),
    "perf/v1.14.3-harness-census-order": ("H",),
    "perf/v1.14.3-local-id": ("N-LOCAL",),
    "perf/v1.14.3-shard-ack": ("SHARD-ACK",),
    "perf/v1.14.3-shard-id": ("SHARD-ID",),
    "perf/v1.14.3-auth": ("AUTH",),
    "perf/v1.14.3-window": ("WINDOW",),
    "perf/v1.14.3-slots-id": ("SLOTS",),
    "perf/v1.14.3-frontier": ("FRONTIER",),
    "perf/v1.14.3-s3-advisory": ("N-CLOUD.s3-sink",),
    "perf/v1.14.3-es-lifecycle": ("LIFE-SRC.elasticsearch-source",),
    "perf/v1.14.3-sort-policy": ("SORT-POLICY",),
    "perf/v1.14.3-parquet-part-advisory": ("CODEC-CONTRACT.parquet-serializer",),
    "perf/v1.14.3-ws-clean-eof": ("LIFE-SRC.websocket-source",),
    "perf/v1.14.3-influx-precision": ("PRECISION",),
    "perf/v1.14.3-influx-source-native-time": ("LIFE-SRC.influxdb-source",),
    "perf/v1.14.3-local-empty-stability": ("E09-FILES.local-source",),
    "perf/v1.14.3-protobuf-local-schema-identity": ("CODEC-CONTRACT.protobuf-serializer",),
}
HEX = re.compile(r"[0-9a-f]{40}")


def need(v, msg):
    if not v:
        raise ValueError(msg)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def digest(b):
    return hashlib.sha256(b).hexdigest()


def raw(path):
    return Path(path).read_bytes()


def pin(repo):
    tag = "refs/tags/v1.14.2"
    need(git(repo, "cat-file", "-t", tag) == "tag", "not annotated")
    need(git(repo, "rev-parse", tag) == TAGOBJ, "tag changed")
    need(git(repo, "rev-parse", tag + "^{commit}") == PIN, "tag commit mismatch")
    need(git(repo, "rev-parse", PIN + "^{tree}") == TREE, "tag tree mismatch")


def plan_contract(repo, sha):
    folder = "docs/plans/v1.14.3-audit/"
    docs = {}
    for name, want in (("plan.md", PLAN), ("audit-map.json", MAP)):
        b = subprocess.check_output(["git", "-C", str(repo), "show", sha + ":" + folder + name])
        need(digest(b) == want, "approved plan/map differs at " + sha + ": " + name)
        docs[name] = want
        if name == "audit-map.json":
            packets = json.loads(b)["potential_execution_packets"]
            need(
                len(packets) == 189 and all(set(v) <= set(packets) for v in REG.values()),
                "registry differs from approved graph",
            )
    return docs


def classify(event, env):
    need(env["event"] == "pull_request" and env["repo"] == R, "event/repo")
    need(event["action"] in ["opened", "reopened", "synchronize", "ready_for_review"], "action")
    n = event["number"]
    need(type(n) is int and n > 0, "number")
    need(env["ref"] == f"refs/pull/{n}/merge", "not PR merge ref")
    p = event["pull_request"]
    base = p["base"]
    head = p["head"]
    need(
        all(node["repo"]["full_name"] == R and HEX.fullmatch(node["sha"]) for node in (base, head)),
        "fork or SHA",
    )
    need(HEX.fullmatch(env["sha"]) is not None, "merge SHA")
    if base["ref"] == "main" and head["ref"] == PARENT:
        return "parent", (), base["sha"], head["sha"]
    need(base["ref"] == PARENT, "branch not registered")
    if head["ref"] == MAINTENANCE_BRANCH:
        return "child", (), base["sha"], head["sha"]
    if head["ref"] == MOCKED_MAINTENANCE_BRANCH:
        return "child", MOCKED_MAINTENANCE_WORK, base["sha"], head["sha"]
    if head["ref"] == LOCAL_PROVENANCE_CORRECTION_BRANCH:
        return LOCAL_PROVENANCE_CORRECTION_KIND, (), base["sha"], head["sha"]
    need(head["ref"] in REG, "branch not registered")
    return "child", REG[head["ref"]], base["sha"], head["sha"]


def checkout(repo, classification, merge, release=PIN):
    kind, ids, b, h = classification
    need(git(repo, "rev-parse", "HEAD") == merge, "checkout drift")
    need(
        git(repo, "show", "-s", "--format=%P", merge).split() == [b, h],
        "merge parents differ from event",
    )
    need(
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", release, b]
        ).returncode
        == 0,
        "base lacks pinned release",
    )
    if ids == MOCKED_MAINTENANCE_WORK:
        need(kind == "child", "wrong mocked readiness maintenance context")
        # Only this reviewed regular-mode fixture transformation may be admitted.
        for rev, blob, role in (
            (b, MOCKED_FIXTURE_OLD_BLOB, "base"),
            (h, MOCKED_FIXTURE_NEW_BLOB, "head"),
            (merge, MOCKED_FIXTURE_NEW_BLOB, "merged"),
        ):
            need(
                git(repo, "ls-tree", rev, "--", MOCKED_FIXTURE)
                == f"100644 blob {blob}\t{MOCKED_FIXTURE}",
                f"wrong reviewed mocked readiness {role} fixture",
            )
    correction = kind == LOCAL_PROVENANCE_CORRECTION_KIND
    lint_followup = False
    if correction:
        need(ids == (), "mixed Local provenance correction registration")
        need(git(repo, "rev-parse", b + "^{tree}") == LOCAL_PROVENANCE_BASE_TREE,
             "wrong reviewed Local provenance correction base tree")
        head_parents = git(repo, "show", "-s", "--format=%P", h).split()
        if head_parents != [b]:
            need(head_parents == [LOCAL_PROVENANCE_LINT_INITIAL_HEAD],
                 "Local provenance correction head must have exact base as sole parent or the exact reviewed lint followup")
            need(b == LOCAL_PROVENANCE_LINT_BASE, "wrong reviewed Local provenance lint followup base")
            intermediate = LOCAL_PROVENANCE_LINT_INITIAL_HEAD
            need(git(repo, "show", "-s", "--format=%P", intermediate).split() == [b],
                 "wrong Local provenance lint initial sole parent")
            need(git(repo, "rev-parse", intermediate + "^{tree}") == LOCAL_PROVENANCE_LINT_INITIAL_TREE,
                 "wrong Local provenance lint initial tree")
            incremental = git(repo, "diff", "--name-status", "--no-renames", intermediate, h).splitlines()
            need(len(incremental) == len(LOCAL_PROVENANCE_LINT_BLOBS)
                 and set(incremental) == {f"M\t{p}" for p in LOCAL_PROVENANCE_LINT_BLOBS},
                 "Local provenance lint followup diff must be exact")
            for path, (old_blob, new_blob) in sorted(LOCAL_PROVENANCE_LINT_BLOBS.items()):
                need(git(repo, "ls-tree", intermediate, "--", path) == f"100644 blob {old_blob}\t{path}",
                     "wrong reviewed Local provenance lint intermediate blob")
                entry = git(repo, "ls-tree", h, "--", path)
                need(re.fullmatch(r"100644 blob [0-9a-f]{40}\t" + re.escape(path), entry) is not None,
                     "nonregular Local provenance lint followup file")
                if new_blob is not None:
                    need(entry == f"100644 blob {new_blob}\t{path}",
                         "wrong reviewed Local provenance lint followup blob")
            lint_followup = True
        need(git(repo, "rev-parse", h + "^{tree}") == git(repo, "rev-parse", merge + "^{tree}"),
             "Local provenance correction merged tree differs from head")
        changed = git(repo, "diff", "--name-only", "--no-renames", b, merge).splitlines()
        need(set(changed) == LOCAL_PROVENANCE_CORRECTION_FILES,
             "Local provenance correction diff must be exact")
        for path in sorted(LOCAL_PROVENANCE_CORRECTION_FILES):
            for rev, role in ((b, "base"), (h, "head"), (merge, "merged")):
                entry = git(repo, "ls-tree", rev, "--", path)
                need(re.fullmatch(r"100644 blob [0-9a-f]{40}\t" + re.escape(path), entry) is not None,
                     "nonregular Local provenance correction " + role + " file")
                if path in LOCAL_PROVENANCE_BLOBS:
                    expected = LOCAL_PROVENANCE_BLOBS[path][0 if role == "base" else 1]
                    need(entry == f"100644 blob {expected}\t{path}",
                         "wrong reviewed Local provenance correction " + role + " blob")
    mb = git(repo, "merge-base", b, h)
    bb = release if kind == "parent" or correction else b
    record = {
        # `mode` is the comparison/oracle mode. A corrective child performs
        # the same release-pinned cumulative comparison, not a product child.
        "mode": "parent" if correction else kind,
        "packets": list(ids),
        "base": b,
        "head": h,
        "merge_base": mb,
        "merge": merge,
        "candidate_tree": git(repo, "rev-parse", merge + "^{tree}"),
        "baseline": bb,
        "baseline_tree": git(repo, "rev-parse", bb + "^{tree}"),
    }
    if correction:
        record.update(
            event_mode=LOCAL_PROVENANCE_CORRECTION_KIND,
            event_base_ref=PARENT,
            event_head_ref=LOCAL_PROVENANCE_CORRECTION_BRANCH,
            corrective_base_tree=LOCAL_PROVENANCE_BASE_TREE,
            comparison_mode="pinned-release-cumulative",
        )
        if lint_followup:
            record.update(
                corrective_followup="lint-only-181",
                corrective_intermediate=LOCAL_PROVENANCE_LINT_INITIAL_HEAD,
                corrective_intermediate_tree=LOCAL_PROVENANCE_LINT_INITIAL_TREE,
            )
    return record


def canon(rows):
    return json.dumps(
        rows, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
