"""Compare two versioned TRAM benchmark snapshots and emit a Markdown delta report.

Usage:
    python3 scripts/perf/microbench/compare_versions.py \
        --baseline scripts/perf/microbench/results/v1.9.0 \
        --current  scripts/perf/microbench/results/v1.9.1 \
        --out      /tmp/bench-delta.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _load_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _fmt_delta(old: float, new: float) -> str:
    if old <= 0:
        return "n/a"
    ratio = new / old
    pct = (ratio - 1.0) * 100.0
    sign = "+" if pct >= 0 else ""
    return f"{ratio:.2f}x ({sign}{pct:.1f}%)"


def render_report(baseline_dir: Path, current_dir: Path) -> str:
    b_name = baseline_dir.name
    c_name = current_dir.name
    lines: list[str] = [f"## TRAM Benchmark Delta: `{b_name}` -> `{c_name}`", ""]

    # 1. E2E Pipelines
    b_e2e = _load_json(baseline_dir / "e2e_50k.json")
    c_e2e = _load_json(current_dir / "e2e_50k.json")
    if b_e2e and c_e2e:
        b_map = {r["name"]: r for r in b_e2e.get("results", [])}
        lines.append("### End-to-End Pipelines (50k CDRs)")
        lines.append("")
        lines.append(f"| Pipeline | `{b_name}` rec/s | `{c_name}` rec/s | `{c_name}` median | Delta |")
        lines.append("|---|---:|---:|---:|---:|")
        for r in c_e2e.get("results", []):
            prev = b_map.get(r["name"])
            if not prev:
                continue
            lines.append(
                f"| `{r['name']}` | {prev['records_s']:,} | **{r['records_s']:,}** "
                f"| {r['median_s']:.3f} s | **{_fmt_delta(prev['records_s'], r['records_s'])}** |"
            )
        lines.append("")

    # 2. Serializers
    b_ser = _load_json(baseline_dir / "serializers.json")
    c_ser = _load_json(current_dir / "serializers.json")
    if b_ser and c_ser:
        b_map = {r["name"]: r for r in b_ser.get("results", [])}
        lines.append("### Serializers (10k CDRs)")
        lines.append("")
        lines.append(f"| Serializer | `{b_name}` parse | `{c_name}` parse | Parse Δ | `{b_name}` ser | `{c_name}` ser | Ser Δ |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for r in c_ser.get("results", []):
            prev = b_map.get(r["name"])
            if not prev:
                continue
            bp = prev["parse"]["records_s"]
            cp = r["parse"]["records_s"]
            if r.get("serialize") and prev.get("serialize"):
                bs = prev["serialize"]["records_s"]
                cs = r["serialize"]["records_s"]
                s_cols = f"{bs:,} | **{cs:,}** | {_fmt_delta(bs, cs)}"
            else:
                s_cols = "n/a | n/a | —"
            lines.append(
                f"| `{r['name']}` | {bp:,} | **{cp:,}** | {_fmt_delta(bp, cp)} | {s_cols} |"
            )
        lines.append("")

    # 3. Transforms (sorted by biggest speedup/change)
    b_tr = _load_json(baseline_dir / "transforms.json")
    c_tr = _load_json(current_dir / "transforms.json")
    if b_tr and c_tr:
        b_map = {r["name"]: r for r in b_tr.get("results", [])}
        rows = []
        for r in c_tr.get("results", []):
            prev = b_map.get(r["name"])
            if not prev or prev["records_s"] <= 0:
                continue
            ratio = r["records_s"] / prev["records_s"]
            rows.append((ratio, r["name"], prev["records_s"], r["records_s"], r["us_per_input_record"]))
        rows.sort(key=lambda item: -item[0])
        lines.append("### Transforms (10k CDRs)")
        lines.append("")
        lines.append(f"| Transform | `{b_name}` rec/s | `{c_name}` rec/s | `{c_name}` µs/rec | Delta |")
        lines.append("|---|---:|---:|---:|---:|")
        for _, name, old_rps, new_rps, us in rows:
            lines.append(
                f"| `{name}` | {old_rps:,} | **{new_rps:,}** | {us:.3f} | **{_fmt_delta(old_rps, new_rps)}** |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare two TRAM benchmark snapshot directories.")
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    report = render_report(args.baseline, args.current)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
