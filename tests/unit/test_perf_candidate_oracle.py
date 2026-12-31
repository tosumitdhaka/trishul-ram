"""Exercise the frozen workload (including corruption ignored by counter-only checks)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "scripts/perf/candidate"


def load_bootstrap():
    spec = importlib.util.spec_from_file_location("perf_test_bootstrap", DIR / "case_bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("variant", ["corrupt", "drop", "duplicate", "stale", "failed", "skipped"])
def test_consumer_oracle_rejects_false_success(tmp_path, variant):
    # First produce a real, properly committed, non-empty local output file.
    m = load_bootstrap()
    trial = m.run("pipeline-json", "ordinary", 42, tmp_path)
    assert trial["oracle_ok"]
    out = tmp_path / "output"
    file = out / "records.json"
    rows = json.loads(file.read_bytes())
    expected = m.canonical(rows)
    result = dict(trial["observables"])
    if variant == "corrupt":
        rows[0]["amount"] = str(rows[0]["amount"])
        file.write_bytes(m.canonical(rows))
    elif variant == "drop":
        file.write_bytes(m.canonical(rows[:-1]))
    elif variant == "duplicate":
        # Same length, wrong identity/order; producer and consumer counts agree.
        file.write_bytes(m.canonical([rows[1], *rows[1:]]))
    elif variant == "stale":
        # A previous trial has a valid result, but this trial wrote nothing.
        out = tmp_path / "fresh-output"
        out.mkdir()
    elif variant == "failed":
        result["status"] = "partial"
    elif variant == "skipped":
        result["records_skipped"] = 1
    _, witness = m.check_output(
        out,
        file.name,
        expected,
        raw=False,
        inputs=result["records_in"],
        outputs=len(rows),
        result=result,
    )
    assert witness is not None


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_case_runner_real_pipeline_and_freshness(tmp_path, fmt):
    source = ROOT
    w = tmp_path / "work"
    w.mkdir()
    receipt = tmp_path / "receipt.json"
    cmd = [
        sys.executable,
        str(DIR / "case_runner.py"),
        "--source-root",
        str(source),
        "--case",
        f"pipeline-{fmt}",
        "--profile",
        "ordinary",
        "--seed",
        "42",
        "--workdir",
        str(w),
        "--output",
        str(receipt),
    ]
    subprocess.run(cmd, check=True)
    data = json.loads(receipt.read_text())
    assert data["oracle_ok"] and data["failure_witness"] is None
    assert data["observables"]["status"] == "success"
    assert data["observables"]["records_in"] == 128
    assert data["provenance"]["import_path"] == str(source / "tram/__init__.py")
    assert (
        data["provenance"]["source_sha"]
        == subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True
        ).strip()
    )
    assert (
        data["provenance"]["tree"]
        == subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD^{tree}"], text=True
        ).strip()
    )
    assert data["elapsed_seconds"] > 0
    assert subprocess.run(cmd).returncode != 0  # stale output/working dir rejected
    assert json.loads(receipt.read_text()) == data


def test_legacy_benchmark_checks_each_attempt(tmp_path, monkeypatch):
    # Do not leak the dynamic benchmark import/path injection into other unit tests.
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location(
        "perf_legacy", ROOT / "scripts/perf/microbench/bench_e2e.py"
    )
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    case = m._build_pipelines(25, 42)[0]
    original = m.PipelineExecutor.batch_run
    first = None
    calls = []

    def skip_second(self, cfg):
        nonlocal first
        calls.append(cfg)
        if len(calls) == 1:
            first = original(self, cfg)
        return first  # successful counters but second run delivered nothing

    monkeypatch.setattr(m.PipelineExecutor, "batch_run", skip_second)
    with pytest.raises(ValueError, match="trial 1 oracle rejected"):
        m._run_one(case, 25, 2)
    assert len(calls) == 2
