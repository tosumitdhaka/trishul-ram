"""Explicit scoped recipe admission; no fallback to an arbitrary glob."""

from pathlib import Path

from guard import need

H_FILES = frozenset(
    {
        ".github/workflows/perf-v143.yml",
        *(
            "scripts/perf/v143/" + p
            for p in ("ci.py", "compare.py", "entry.py", "guard.py", "test_guard.py", "README.md")
        ),
    }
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
ADAPTERS = {
    "N-LOCAL": {
        "required": LOCAL_PRODUCT,
        "files": LOCAL_HARNESS,
        "module": "case_nlocal",
        "receipt": "nlocal-complete.json",
        "extras": "msgpack_ser,dev,manager",
    },
    "SHARD-ACK": {
        "required": SHARD_PRODUCT,
        "files": SHARD_HARNESS,
        "module": "case_shard_ack",
        "receipt": "shard-complete.json",
        "extras": "msgpack_ser,dev,manager,parquet",
    },
}
# Module must have an independently reviewed concrete consumer oracle; a known
# branch name by itself does not confer an adapter or predecessor approval.


def select(kind, packets, changed, release_changes, root):
    changed = set(changed)
    release_changes = set(release_changes)
    if kind == "child":
        need(bool(changed), "empty child diff")
        need(len(packets) == 1, "unscoped child")
        packet = packets[0]
        if packet == "H":
            need(changed <= H_FILES, "H child includes unowned paths")
            return []
        need(
            packet in ADAPTERS,
            "reserved product packet lacks a reviewed case adapter; not benchmarked",
        )
        recipe = ADAPTERS[packet]
        need(recipe["required"] <= changed, "incomplete product recipe diff")
        need(
            changed <= recipe["required"] | recipe["files"] | H_FILES,
            "child includes unowned paths",
        )
        active = [packet]
    else:
        active = []
        # Discover only explicit product changes. Require every named file if
        # any of that packet's paths changed (unplanned partial is not green).
        for packet, recipe in ADAPTERS.items():
            if release_changes & recipe["required"]:
                need(recipe["required"] <= release_changes, "partial parent recipe: " + packet)
                active.append(packet)
        approved = set(H_FILES)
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
        need(
            all((Path(root) / p).is_file() for p in recipe["files"] | recipe["required"]),
            "missing mandatory recipe file: " + packet,
        )
    return active


def extras(active):
    # Each selected adapter has a fixed reviewed profile. Only explicitly
    # allowed unions may be installed; the workflow repeats this allowlist.
    order = ("msgpack_ser", "dev", "manager", "parquet")
    profiles = {"msgpack_ser", "msgpack_ser,dev,manager", "msgpack_ser,dev,manager,parquet"}
    need(all(p in ADAPTERS for p in active), "unknown adapter dependency profile")
    selected = {"msgpack_ser"}
    for p in active:
        profile = ADAPTERS[p]["extras"]
        need(profile in profiles, "unregistered adapter dependency profile")
        selected.update(profile.split(","))
    union = ",".join(n for n in order if n in selected)
    need(
        union in profiles and set(union.split(",")) == selected,
        "unregistered adapter dependency union",
    )
    return union
