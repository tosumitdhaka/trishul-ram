"""Independent exact ordinary A0290 raw receipt and timing gate (no product execution)."""

from __future__ import annotations

import ast
import importlib.metadata
import json
import math
import re
import statistics
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

from guard import PIN, TREE, digest, git, need
from local_empty_guide import NEW_GUIDE_BLOB, NEW_GUIDE_SHA, OLD_GUIDE_BLOB, project_local_guide
from recipes import LOCAL_EMPTY_PACKET, LOCAL_EMPTY_SCOPE, LOCAL_EMPTY_STABILITY, extras

HERE = Path(__file__).resolve().parent
LABEL = "local-empty-stability"
RECEIPT = LABEL + "-complete.json"
PROVENANCE = LABEL + "-shared-provenance.json"
PIP_CHECK = LABEL + "-pip-check.log"
PLAN_NAME = "local_empty_stability_plan.json"
PLAN_SHA = "4fe7d6bf7642062bf996d51f0435a4b6e7326d013fc014fde0a108cbda968805"
PLAN = json.loads((HERE / PLAN_NAME).read_bytes())
SOURCE = "tram/connectors/local/source.py"
TEST = "tests/unit/test_local_empty_stability.py"
GUIDE = "docs/connectors.md"
OLD_SOURCE = "9c4b7516009f37503f0420261872f3c40af7662a"
NEW_SOURCE = "b8a17abf5cd3ca3e3208ca988fe36cc0c6b566bb"
TEST_BLOB = "6b12a69874e0879735b7e2504e7c3baa74dcf6c8"
SHARED_IMPORTS = (
    "tram.interfaces.base_source",
    "tram.connectors.config_utils",
    "tram.core.exceptions",
    "tram.registry.registry",
)
CONTROL_PROFILES = ("positive", "mixed", "default", "age-only")
PRIMARY_PROFILES = ("empty", "all-young")
PROFILES = tuple(PLAN["profiles"])
SEEDS = (42, 143, 1143)
# Source identity fixed by PIN/TREE, not by a mutable installed distribution.
PINNED_PYPROJECT_SHA = "caf18c3a1374c5a556b72d39a1b846776c96c8447423946f99100798840cfa81"
# pip reports the resolver's self-extra closure, not just the direct CLI extras.
# The exact pinned [dev] profile itself requests tram[metrics] and tram[snmp].
# This is an exact allowlist, not acceptance of arbitrary reported supersets.
RESOLVED_STANDARD_EXTRAS = {
    "msgpack_ser": ("msgpack_ser",),
    "msgpack_ser,dev,manager": ("dev", "manager", "metrics", "msgpack_ser", "snmp"),
    "msgpack_ser,dev,manager,parquet": (
        "dev", "manager", "metrics", "msgpack_ser", "parquet", "snmp"
    ),
}
# This exact pinned package has simple one-extra self-requirements only.
# Recognize self names case-insensitively before parsing the reviewed lowercase
# syntax, so a malformed/case-variant self edge cannot disappear from the graph.
DISTRIBUTION_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
EXTRA_TOKEN = r"[a-z0-9]+(?:[-_][a-z0-9]+)*"
SELF_PROJECT_REQUIREMENT = re.compile(rf"tram\[({EXTRA_TOKEN})\]")
SELF_REPORT_REQUIREMENT = re.compile(rf'tram\[({EXTRA_TOKEN})\]; extra == "({EXTRA_TOKEN})"')


def read(p):
    p = Path(p)
    need(p.is_file() and not p.is_symlink(), "missing/nonregular Local receipt: " + str(p))
    return p.read_bytes()


def load(p):
    return json.loads(read(p))


def put(p, obj):
    with Path(p).open("x") as out:
        json.dump(obj, out, indent=2, sort_keys=True, allow_nan=False)


def enc(obj, *, sort=False):
    return json.dumps(
        obj, sort_keys=sort, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def positive_int(v):
    return type(v) is int and v > 0


def snapshot(path):
    need(Path(git(path, "rev-parse", "--show-toplevel")).resolve() == path, "wrong Local root")
    need(not git(path, "status", "--porcelain", "--untracked-files=all"), "dirty Local source")
    return [git(path, "rev-parse", "HEAD"), git(path, "rev-parse", "HEAD^{tree}")]


def blobs(root, path, blob):
    need(git(root, "hash-object", str(root / path)) == blob, "Local approved blob drift: " + path)


def source_error_ast(source):
    tree = ast.parse(read(source / "tram/core/exceptions.py"))
    nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SourceError"]
    need(len(nodes) == 1, "ordinary SourceError definition drift")
    return ast.dump(nodes[0], include_attributes=False)


def checked_context(d, baseline, candidate, anchor):
    refs = {
        "baseline": snapshot(baseline),
        "candidate": snapshot(candidate),
        "anchor": snapshot(anchor),
    }
    need(
        refs
        == {
            "baseline": [d["baseline"], d["baseline_tree"]],
            "candidate": [d["merge"], d["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "wrong exact Local source/tree",
    )
    need(
        d["mode"] in ("child", "parent")
        and d["active_adapters"].count(LOCAL_EMPTY_STABILITY) == 1
        and d.get("packet_scopes", {}).get(LOCAL_EMPTY_STABILITY)
        == {"packet": LOCAL_EMPTY_PACKET, "scope": LOCAL_EMPTY_SCOPE},
        "wrong exact A0290 scope",
    )
    if d["mode"] == "child":
        need(
            d["registered_work"] == [LOCAL_EMPTY_PACKET]
            and d["base"] == d["baseline"]
            and d["active_adapters"] == [LOCAL_EMPTY_STABILITY],
            "unscoped Local child",
        )
        blobs(baseline, GUIDE, OLD_GUIDE_BLOB)
    else:
        need(
            d["registered_work"] == [] and refs["baseline"] == refs["anchor"],
            "wrong cumulative baseline",
        )
        project_local_guide(read(candidate / GUIDE), d)
    for source in (baseline, anchor):
        blobs(source, SOURCE, OLD_SOURCE)
        need(not (source / TEST).exists(), "unexpected previous focused test")
    blobs(candidate, SOURCE, NEW_SOURCE)
    blobs(candidate, TEST, TEST_BLOB)
    blobs(candidate, GUIDE, NEW_GUIDE_BLOB)
    need(digest(read(candidate / GUIDE)) == NEW_GUIDE_SHA, "wrong full Local guide SHA")
    # The aliased direct-source timing shares exact common Local dependencies.
    # The tag exceptions module has unrelated additions in the cumulative tree:
    # the only Local exception class is independently matched, not assumed.
    for name in SHARED_IMPORTS:
        p = name.replace(".", "/") + ".py"
        if name == "tram.core.exceptions":
            need(source_error_ast(baseline) == source_error_ast(candidate), "SourceError drift")
        else:
            need(read(baseline / p) == read(candidate / p), "shared direct dependency drift: " + p)
    need(digest(read(HERE / PLAN_NAME)) == PLAN_SHA, "unapproved Local frozen plan")
    own = {}
    for p in (
        PLAN_NAME,
        "case_local_empty_stability.py",
        "local_empty_stability_gate.py",
        "local_empty_stability_probe.py",
        "test_local_empty_stability_adapter.py",
        "local_empty_guide.py",
    ):
        own[p] = digest(read(candidate / "scripts/perf/v143" / p))
        need(d["harness_files_sha256"].get(p) == own[p], "Local harness digest drift: " + p)
    return {
        "refs": refs,
        "harness": own,
        "context": digest(enc(d, sort=True)),
        "source": {
            side: digest(read(root / SOURCE))
            for side, root in (("baseline", baseline), ("candidate", candidate))
        },
        "test": digest(read(candidate / TEST)),
        "guide": digest(read(candidate / GUIDE)),
    }


def self_requirement(requirement):
    name = DISTRIBUTION_NAME.match(requirement)
    return name is not None and name.group(1).lower() == "tram"


def shared_self_graph(pyproject_bytes, declared):
    """Exact self-extra graph, including inactive declarations, from bound tag bytes."""
    project = tomllib.loads(pyproject_bytes.decode())["project"]
    need(
        not any(self_requirement(r) for r in project["dependencies"]),
        "Local pinned unconditional self dependency drift",
    )
    expected = []
    for group, dependencies in project["optional-dependencies"].items():
        for requirement in dependencies:
            if not self_requirement(requirement):
                continue
            match = SELF_PROJECT_REQUIREMENT.fullmatch(requirement)
            need(match is not None and re.fullmatch(EXTRA_TOKEN, group) is not None,
                 "Local pinned self-extra declaration shape drift")
            expected.append((group.replace("-", "_"), match.group(1).replace("-", "_")))
    need(len(expected) == len(set(expected)) == 32, "Local pinned self-extra graph census drift")
    need(type(declared) is list and all(type(r) is str for r in declared),
         "Local shared tag self-extra declaration drift")
    observed = []
    for requirement in declared:
        if self_requirement(requirement):
            match = SELF_REPORT_REQUIREMENT.fullmatch(requirement)
            need(match is not None, "Local shared tag self-extra declaration drift")
            child, group = match.groups()
            observed.append((group.replace("-", "_"), child.replace("-", "_")))
    need(sorted(observed) == sorted(expected), "Local shared tag self-extra declaration drift")
    return expected


def validate_shared_install(d, report_bytes, context_bytes, core_bytes, pkg, pyproject_bytes):
    """Data-only validation of the unchanged pinned standard install report."""
    need(d.get("release_pin") == PIN and d.get("release_tree") == TREE, "Local shared tag/tree drift")
    active = d["active_adapters"]
    direct = d.get("dependency_extras")
    need(
        active.count(LOCAL_EMPTY_STABILITY) == 1
        and direct == extras(active)
        and direct in RESOLVED_STANDARD_EXTRAS,
        "Local shared direct dependency profile drift",
    )
    need(digest(pyproject_bytes) == PINNED_PYPROJECT_SHA, "Local shared tag package source drift")
    need(json.loads(context_bytes) == d, "Local shared context drift")
    reports = json.loads(core_bytes)["reports"]
    need(
        reports.get("pip.json") == digest(report_bytes)
        and reports.get("context.json") == digest(context_bytes),
        "Local original standard install/context receipt drift",
    )
    report = json.loads(report_bytes)
    tram = [x for x in report["install"] if x["metadata"]["name"].lower() == "tram"]
    need(len(tram) == 1, "missing genuine shared Tram install")
    x = tram[0]
    url = urlsplit(x["download_info"]["url"])
    need(
        url.scheme == "file"
        and not (url.netloc or url.query or url.fragment)
        and unquote(url.path) == str(pkg)
        and x["download_info"].get("dir_info") == {}
        and x["metadata"]["version"] == "1.14.2"
        and x["requested"] is True
        and x.get("is_direct") is True
        and x.get("is_yanked") is False,
        "shared tag dependency install/source drift",
    )
    graph = shared_self_graph(pyproject_bytes, x["metadata"]["requires_dist"])
    closure = set(direct.split(","))
    while True:
        expanded = closure | {child for group, child in graph if group in closure}
        if expanded == closure:
            break
        closure = expanded
    need(tuple(sorted(closure)) == RESOLVED_STANDARD_EXTRAS[direct],
         "Local pinned self-extra closure drift")
    reported = x.get("requested_extras")
    need(
        type(reported) is list and all(type(v) is str for v in reported),
        "missing shared resolved dependency extras",
    )
    resolved = tuple(sorted(v.replace("-", "_") for v in reported))
    need(resolved == RESOLVED_STANDARD_EXTRAS[direct], "shared resolved dependency profile drift")
    return list(resolved)


def shared_environment(ev, d):
    """Bind original actual standard dependency report; never synthesize a new pip install."""
    tmp = ev.parent
    need(Path(sys.prefix).resolve() == tmp / "venv", "Local proof not in shared ordinary venv")
    pkg = tmp / "pkg"
    need(pkg.is_dir() and not pkg.is_symlink(), "wrong Local shared tag package directory")
    report_bytes = read(ev / "pip.json")
    context_bytes = read(ev / "context.json")
    core_bytes = read(ev / "standard-core-complete.json")
    pyproject_bytes = read(pkg / "pyproject.toml")
    resolved = validate_shared_install(d, report_bytes, context_bytes, core_bytes, pkg, pyproject_bytes)
    need(
        importlib.metadata.version("tram") == "1.14.2", "unexpected actual shared installed version"
    )
    check = read(ev / PIP_CHECK)
    need(b"No broken requirements found." in check, "shared pip check missing successful receipt")
    installed = {
        q.metadata["Name"].lower().replace("_", "-"): q.version
        for q in importlib.metadata.distributions()
        if q.metadata.get("Name")
    }
    entries = {
        group: len(importlib.metadata.entry_points(group=group))
        for group in ("tram.sources", "tram.sinks", "tram.serializers", "tram.transforms")
    }
    need(not any(entries.values()), "unexpected installed external entry points")
    return {
        "tag": PIN,
        "shared_extras": d["dependency_extras"],
        "resolved_tram_extras": resolved,
        "ordinary_pip_sha256": digest(report_bytes),
        "ordinary_check_sha256": digest(check),
        "standard_context_sha256": digest(context_bytes),
        "standard_core_sha256": digest(core_bytes),
        "tag_pyproject_sha256": digest(pyproject_bytes),
        "venv": str(Path(sys.prefix).resolve()),
        "python": sys.version,
        "packages": installed,
        "entry_points": entries,
        "mode": "existing pinned standard environment; no new dependency install",
    }


def fdir(raw, seed, profile):
    return raw / "fixtures" / f"{seed}-{profile}"


def expected_fixtures(raw):
    expected, manifest = {}, {}
    paths = set()
    for seed in SEEDS:
        for profile in PROFILES:
            cfg = PLAN["profiles"][profile]
            folder = fdir(raw, seed, profile)
            mf = folder.with_suffix(".manifest.json")
            paths.add(mf.relative_to(raw).as_posix())
            actual = load(mf)
            total = cfg["old"] + cfg["young"]
            names = [
                f"part-{i:04d}.json" + (".done" if cfg["suffix"] else "") for i in range(total)
            ]
            need(
                folder.is_dir()
                and not folder.is_symlink()
                and sorted(p.name for p in folder.iterdir()) == names,
                "Local fixture inventory drift",
            )
            need(len(actual) == total, "Local fixture manifest census")
            selected = []
            for i, n in enumerate(names):
                p = folder / n
                paths.add(p.relative_to(raw).as_posix())
                record = {
                    "id": i,
                    "label": f"local-{seed}-{i}",
                    "value": i + 0.125,
                    "flag": bool(i % 2),
                }
                b = enc([record])
                need(read(p) == b, "Local original fixture bytes differ from oracle")
                old = i < cfg["old"]
                row = {
                    "name": n,
                    "id": i,
                    "old": old,
                    "mtime_ns": p.stat().st_mtime_ns,
                    "sha256": digest(b),
                    "bytes": len(b),
                }
                need(actual[i] == row, "Local fixture mtime/manifest drift")
                if cfg["age"] and not old:
                    continue
                fn = n[:-5] if cfg["suffix"] else n
                selected.append(
                    {
                        "meta": {"source_filename": fn, "source_path": str(p)},
                        "sha256": digest(b),
                        "bytes": len(b),
                        "id": i,
                    }
                )
            expected[seed, profile] = selected
            manifest[str(mf.relative_to(raw))] = digest(read(mf))
    return expected, manifest, paths


def expected_trace(arm, profile, seconds, expected):
    cfg = PLAN["profiles"][profile]
    total = cfg["old"] + cfg["young"]
    selected = len(expected)
    first = {"initial_stat": total + 1, "glob_calls": 1}
    if total:
        first.update(glob_results=total, initial_is_file=total)
    if (seconds or cfg["age"]) and total:
        first["before_stat"] = total
    wait = bool(seconds and (arm == "A" or selected))
    if seconds and selected:
        first["after_stat"] = selected
    return first, [total], [seconds] if wait else []


def verify_trace(r, arm, profile, seconds, expected, fixture):
    counts, sort, sleep = expected_trace(arm, profile, seconds, expected)
    need(
        r["arm"] == arm
        and r["profile"] == profile
        and r["configured_seconds"] == seconds
        and r["structural_only"] == (seconds == 30),
        "Local trace scope drift",
    )
    need(r["counts"] == counts and r["sort_input"] == sort, "Local stat or sort count drift")
    need(r["ordered"] == expected, "Local trace typed output/meta drift")
    need(r["initial_names"] == [fixture], "Local original inventory order drift")
    need([x["requested"] for x in r["sleep"]] == sleep, "Local stability wait changed")
    for item in r["sleep"]:
        need(set(item) == {"requested", "elapsed_ms"}, "Local sleep receipt shape")
        if seconds == 30:
            need(item["elapsed_ms"] is None, "structural 30s must not claim elapsed time")
        else:
            elapsed = item["elapsed_ms"]
            need(
                type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 990,
                "positive actual stability wait not observed",
            )


def metrics(pp, key):
    ratios = [x["B"][key] / x["A"][key] for x in pp]
    ds = [(x["B"][key] - x["A"][key]) / 1e6 for x in pp]
    return {
        "ratio": statistics.median(ratios),
        "delta_ms": statistics.median(ds),
        "median_absolute_delta_ms": statistics.median(abs(x) for x in ds),
        "wins": sum(x < 1 for x in ratios),
        "pairs": len(pp),
        "ratio_range": [min(ratios), max(ratios)],
        "A_median_ms": statistics.median(x["A"][key] / 1e6 for x in pp),
        "B_median_ms": statistics.median(x["B"][key] / 1e6 for x in pp),
    }


def material(ab, aa):
    return (
        ab["ratio"] > 1.05
        and ab["delta_ms"] > 0.5
        and ab["delta_ms"] > aa["median_absolute_delta_ms"]
    )


def verify_timings(pairs, arms, expected):
    need(len(pairs) == 252 and len(arms) == 504, "Local frozen timing census")

    def keys(r):
        return (r["seed"], r["profile"], r["rep"], r["mode"], r["position"])

    indexed = {keys(r): r for r in arms}
    need(len(indexed) == 504, "duplicate Local timing receipt")
    groups = defaultdict(list)
    for r in pairs:
        seed, profile, rep, mode = (r[k] for k in ("seed", "profile", "rep", "mode"))
        need(
            seed in SEEDS
            and profile in PROFILES
            and type(rep) is int
            and 0 <= rep < 7
            and mode in ("ab", "aa"),
            "Local timing scope",
        )
        order = "AB" if (rep + seed + (mode == "aa")) % 2 else "BA"
        need(r["order"] == order, "Local frozen pair order drift")
        groups[seed, profile, mode].append(r)
        rows = expected[seed, profile]
        for pos, label in enumerate(order):
            t = r[label]
            need(
                set(t)
                == {
                    "profile",
                    "seed",
                    "rep",
                    "mode",
                    "arm",
                    "position",
                    "wall_ns",
                    "cpu_ns",
                    "files",
                    "result_sha256",
                }
                and t == indexed.get((seed, profile, rep, mode, pos))
                and t["arm"] == label
                and t["position"] == pos
                and t["files"] == len(rows)
                and t["result_sha256"] == digest(enc(rows))
                and positive_int(t["wall_ns"])
                and positive_int(t["cpu_ns"]),
                "Local raw timing/physical receipt drift",
            )
    need(
        len(groups) == 36
        and all(sorted(x["rep"] for x in g) == list(range(7)) for g in groups.values()),
        "missing/duplicate Local timing pair",
    )
    expected_census = [
        (seed, p, rep, mode)
        for seed in SEEDS
        for p in PROFILES
        for rep in range(7)
        for mode in (("ab", "aa") if (seed + rep) % 2 else ("aa", "ab"))
    ]
    need(
        [(r["seed"], r["profile"], r["rep"], r["mode"]) for r in pairs] == expected_census,
        "Local frozen trial sequence drift",
    )
    summary = {}
    adverse = []
    gates = {}
    for profile in PROFILES:
        ss = {"pooled": {}, "per_seed": {}}
        for mode in ("ab", "aa"):
            pool = [p for seed in SEEDS for p in groups[seed, profile, mode]]
            ss["pooled"][mode] = {k: metrics(pool, k) for k in ("wall_ns", "cpu_ns")}
        for seed in SEEDS:
            ss["per_seed"][str(seed)] = {
                mode: {k: metrics(groups[seed, profile, mode], k) for k in ("wall_ns", "cpu_ns")}
                for mode in ("ab", "aa")
            }
        if profile in PRIMARY_PROFILES:
            a = ss["pooled"]["ab"]["wall_ns"]
            aa = ss["pooled"]["aa"]["wall_ns"]
            good = sum(v["ab"]["wall_ns"]["wins"] >= 6 for v in ss["per_seed"].values())
            gates[profile] = {
                "pass": -a["delta_ms"] >= 800
                and good >= 2
                and -a["delta_ms"] > aa["median_absolute_delta_ms"],
                "winning_seeds": good,
                "reduction_ms": -a["delta_ms"],
            }
        else:
            pooled = {}
            seeds_bad = {}
            for k in ("wall_ns", "cpu_ns"):
                pooled[k] = material(ss["pooled"]["ab"][k], ss["pooled"]["aa"][k])
                seeds_bad[k] = []
                for seed, m in ss["per_seed"].items():
                    a = m["ab"][k]
                    aa = m["aa"][k]
                    if a["ratio"] > 1.05 and a["delta_ms"] > 0.5:
                        outside = material(a, aa)
                        adverse.append(
                            {
                                "profile": profile,
                                "seed": seed,
                                "metric": k,
                                "AB": a,
                                "AA": aa,
                                "outside_AA": outside,
                            }
                        )
                        if outside:
                            seeds_bad[k].append(seed)
            gates[profile] = {
                "pass": not any(pooled.values()) and all(len(x) < 2 for x in seeds_bad.values()),
                "pooled_material": pooled,
                "per_seed_material": seeds_bad,
            }
        summary[profile] = ss
    need(all(g["pass"] for g in gates.values()), "Local frozen primary/control timing gate failed")
    return {
        "gates": gates,
        "metrics": summary,
        "individual_controls": adverse,
        "pairs": 252,
        "arms": 504,
    }


def verify_cli(raw, baseline, candidate, expected):
    outpaths = set()
    cli = raw / "evidence" / "cli"
    results = load(raw / "evidence" / "cli-receipts.json")
    need(len(results) == 12, "Local actual CLI census")
    same = defaultdict(set)
    rows = 0
    for i, profile in enumerate(PROFILES):
        order = ("baseline", "candidate") if i % 2 == 0 else ("candidate", "baseline")
        for side in order:
            r = results[2 * i + order.index(side)]
            root = baseline if side == "baseline" else candidate
            d = cli / f"{side}-{profile}"
            need(
                r == load(d / "receipt.json")
                and r["ref"] == side
                and r["profile"] == profile
                and positive_int(r["wall_ns"]),
                "Local actual CLI receipt order/drift",
            )
            identity = load(d / "imports.json")
            need(
                identity == {"path": str(root / SOURCE), "sha256": digest(read(root / SOURCE))},
                "wrong actual Local CLI import",
            )
            outpaths.update(
                (d / n).relative_to(raw).as_posix()
                for n in ("receipt.json", "pipeline.yaml", "imports.json", "console.log")
            )
            cfg = PLAN["profiles"][profile]
            p = load(d / "pipeline.yaml")["pipeline"]
            src = {"type": "local", "path": str(fdir(raw, 42, profile)), "file_pattern": "*"}
            if cfg["suffix"]:
                src["file_done_suffix"] = ".done"
            if cfg["seconds"]:
                src["file_stability_seconds"] = cfg["seconds"]
            if cfg["age"]:
                src["file_min_age_seconds"] = cfg["age"]
            rows_expected = expected[42, profile]
            need(
                p
                == {
                    "name": "local-empty-stability-qualification",
                    "enabled": False,
                    "schedule": {"type": "manual"},
                    "source": src,
                    "serializer_in": {"type": "json"},
                    "serializer_out": {"type": "json"},
                    "transforms": [
                        {
                            "type": "inject_meta",
                            "fields": {
                                "source_filename": "file_name",
                                "source_path": "source_path",
                            },
                        }
                    ],
                    "sinks": [
                        {
                            "type": "local",
                            "path": str(d / "out"),
                            "filename_template": "{source_stem}.json",
                            "file_mode": "single",
                        }
                    ],
                    "on_error": "abort",
                },
                "Local CLI configuration drift",
            )
            need(
                len(r["outputs"]) == r["physical_rows"] == len(rows_expected),
                "Local actual physical census",
            )
            names = []
            proof = []
            for receipt, e in zip(r["outputs"], rows_expected, strict=True):
                fn = Path(e["meta"]["source_filename"]).stem + ".json"
                path = d / "out" / fn
                b = read(path)
                outpaths.add(path.relative_to(raw).as_posix())
                names.append(fn)
                obj = json.loads(read(Path(e["meta"]["source_path"])))[0]
                obj["file_name"] = e["meta"]["source_filename"]
                obj["source_path"] = e["meta"]["source_path"]
                need(
                    enc(json.loads(b)) == enc([obj])
                    and receipt
                    == {"file": fn, "id": e["id"], "sha256": digest(b), "bytes": len(b)},
                    "Local actual physical typed output/receipt drift",
                )
                proof.append((fn, digest(b)))
            need(
                sorted(x.name for x in (d / "out").iterdir()) == sorted(names),
                "unexpected Local physical outputs",
            )
            need(
                f"{len(rows_expected)} records in, {len(rows_expected)} out, 0 skipped".encode()
                in read(d / "console.log"),
                "missing actual Local CLI completion",
            )
            same[profile].add(tuple(proof))
            rows += len(rows_expected)
    need(
        all(len(x) == 1 for x in same.values()) and rows == 32,
        "Local cross-ref physical parity drift",
    )
    outpaths.add("evidence/cli-receipts.json")
    return rows, outpaths


def verify_raw(ev, d, baseline, candidate, anchor):
    ctx = checked_context(d, baseline, candidate, anchor)
    shared = shared_environment(ev, d)
    need(load(ev / PROVENANCE) == shared, "stale Local shared-standard provenance")
    raw = ev / LABEL
    expected, fixture_manifests, paths = expected_fixtures(raw)
    rows, cli_paths = verify_cli(raw, baseline, candidate, expected)
    paths |= cli_paths
    identity = load(raw / "evidence" / "direct-identity.json")
    paths.add("evidence/direct-identity.json")
    log = read(raw / "probe.log").decode()
    need(
        all(f"complete {seed} {profile}" in log for seed in SEEDS for profile in PROFILES),
        "incomplete actual Local probe log",
    )
    paths.add("probe.log")
    need(
        identity
        == {
            "baseline": {"path": str(baseline / SOURCE), "sha256": digest(read(baseline / SOURCE))},
            "candidate": {
                "path": str(candidate / SOURCE),
                "sha256": digest(read(candidate / SOURCE)),
            },
            "common_imports": {
                n: {
                    "path": str(candidate / (n.replace(".", "/") + ".py")),
                    "sha256": digest(read(candidate / (n.replace(".", "/") + ".py"))),
                }
                for n in SHARED_IMPORTS
            },
        },
        "Local direct import/source drift",
    )
    for arm in ("A", "B"):
        for profile in PROFILES:
            cfg = PLAN["profiles"][profile]
            for seconds in [1, 30] if profile in PRIMARY_PROFILES else [cfg["seconds"]]:
                name = f"evidence/trace/{arm}-{profile}-{seconds}.json"
                paths.add(name)
                fixture = [
                    x["name"] for x in load(fdir(raw, 42, profile).with_suffix(".manifest.json"))
                ]
                verify_trace(
                    load(raw / name), arm, profile, seconds, expected[42, profile], fixture
                )
    arm_file = raw / "evidence/direct/arms.jsonl"
    pair_file = raw / "evidence/direct/pairs.jsonl"
    paths.update((arm_file.relative_to(raw).as_posix(), pair_file.relative_to(raw).as_posix()))
    arm = [json.loads(x) for x in read(arm_file).splitlines()]
    pp = [json.loads(x) for x in read(pair_file).splitlines()]
    timing = verify_timings(pp, arm, expected)
    allpaths = list(raw.rglob("*"))
    need(
        all(not p.is_symlink() and (p.is_file() or p.is_dir()) for p in allpaths),
        "nonregular Local raw evidence",
    )
    actual = {p.relative_to(raw).as_posix() for p in allpaths if p.is_file()}
    need(actual == paths, "unexpected or incomplete Local raw file census")
    return {
        "scope": LOCAL_EMPTY_SCOPE,
        "context": ctx,
        "shared": shared,
        "fixture_manifests": fixture_manifests,
        "cli_arms": 12,
        "cli_rows": rows,
        "traces": 16,
        "timing": timing,
        "raw_sha256": {p: digest(read(raw / p)) for p in sorted(paths)},
    }


def verify_local_empty_stability(ev, d, baseline, candidate, anchor):
    raw = verify_raw(ev, d, baseline, candidate, anchor)
    need(
        load(ev / RECEIPT) == raw, "Local qualification receipt disagrees with independent raw gate"
    )
    return {
        "scope": LOCAL_EMPTY_SCOPE,
        "receipt_sha256": digest(read(ev / RECEIPT)),
        "local_timing_gates": raw["timing"]["gates"],
        "cli_rows": raw["cli_rows"],
    }
