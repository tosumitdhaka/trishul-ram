"""Run one frozen workload in a fresh process against an explicitly selected TRAM tree.

Add case_<lane>.py alongside this script. It must not import TRAM at module level.
Expose CASES (id, profiles, expected_baseline_failure) and
run(case_id, profile, seed, workdir) returning elapsed_seconds, oracle_ok,
observables (canonical deterministic outcome), failure_witness (null on pass,
exact nonempty object on rejection), and optionally metrics. A known baseline
defect is recorded per profile as {source_sha: <40hex>, failure_witness: {...}}
under expected_baseline_failure (or use source_shas for a list of individually
proven exact SHAs); otherwise use false. This runner NEVER grants
an exception: exit 0 only on a passing oracle, 1 on rejected output with a
receipt, 2 on usage/infrastructure failures. The comparison driver owns matching
any predeclared baseline-only witness. No elapsed-time gate is applied here.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import subprocess
import sys
from pathlib import Path


def registry() -> dict:
    entries = {}
    for file in sorted(Path(__file__).resolve().parent.glob("case_*.py")):
        if file.name == "case_runner.py":
            continue
        spec = importlib.util.spec_from_file_location(file.stem, file)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load case module {file}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for item in module.CASES:
            if item["id"] in entries or not item["profiles"]:
                raise ValueError(f"invalid or duplicate case: {item!r}")
            entries[item["id"]] = (item, module.run)
    if not entries:
        raise ValueError("no candidate cases")
    return entries


def provenance(source_root: Path) -> dict:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(source_root), *args], text=True).strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != source_root:
        raise ValueError("--source-root must be the actual checkout root")
    if git("status", "--porcelain", "--untracked-files=all", "--", "tram"):
        raise ValueError("dirty TRAM sources do not identify the claimed checkout")
    sys.path.insert(0, str(source_root))
    import tram

    imported = Path(tram.__file__).resolve()
    if imported != (source_root / "tram" / "__init__.py").resolve():
        raise ValueError("TRAM was imported outside the requested source tree")
    return {
        "source_root": str(source_root),
        "source_sha": git("rev-parse", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
        "import_path": str(imported),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--list-cases", action="store_true")
    p.add_argument("--case")
    p.add_argument("--profile")
    p.add_argument("--seed", type=int)
    for name in ("source-root", "workdir", "output"):
        p.add_argument("--" + name, type=Path)
    a = p.parse_args()
    entries = registry()
    if a.list_cases:
        print(json.dumps([v[0] for v in entries.values()], sort_keys=True))
        return 0
    if not a.case or a.case not in entries:
        p.error("unknown or missing --case")
    item, run = entries[a.case]
    if a.seed is None or a.profile not in item["profiles"]:
        p.error("a supported profile and integer seed are required")
    if not all(x and x.is_absolute() for x in (a.source_root, a.workdir, a.output)):
        p.error("source-root, workdir and output must be absolute paths")
    workdir = a.workdir.resolve()
    output = a.output.resolve()
    source = a.source_root.resolve()
    if (
        not workdir.is_dir()
        or any(workdir.iterdir())
        or a.output.is_symlink()
        or output.exists()
        or output.is_relative_to(workdir)
        or output.is_relative_to(source)
        or workdir.is_relative_to(source)
    ):
        p.error("use a fresh empty workdir and new separate receipt outside the source tree")
    prov = provenance(source)
    result = run(a.case, a.profile, a.seed, workdir)
    ok = result["oracle_ok"]
    witness = result["failure_witness"]
    elapsed = result["elapsed_seconds"]
    if (
        type(ok) is not bool
        or not isinstance(result["observables"], dict)
        or type(elapsed) not in (float, int)
        or not math.isfinite(elapsed)
        or elapsed <= 0
        or (ok and witness is not None)
        or (not ok and (not isinstance(witness, dict) or not witness))
    ):
        raise ValueError("invalid case adapter result")
    receipt = {**result, "case": a.case, "profile": a.profile, "seed": a.seed, "provenance": prov}
    if sys.platform.startswith("linux"):
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        # Includes Python startup and validation. Does not include children or represent PSS.
        receipt["process_resources"] = {
            "scope": "whole-runner-process-only",
            "peak_rss_kib": usage.ru_maxrss,
            "user_cpu_seconds": usage.ru_utime,
            "system_cpu_seconds": usage.ru_stime,
        }
    encoded = json.dumps(receipt, sort_keys=True, allow_nan=False)
    with output.open("x", encoding="utf-8") as f:
        f.write(encoded + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"case infrastructure failure: {exc}", file=sys.stderr)
        sys.exit(2)
