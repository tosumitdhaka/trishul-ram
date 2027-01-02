"""LocalSource's empty observed set does not need a stability wait."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tram.connectors.local import source as local_module
from tram.connectors.local.source import LocalSource


def _file(root: Path, name: str, *, old: bool, value: int) -> Path:
    path = root / name
    path.write_text(json.dumps([{"value": value}]), encoding="utf-8")
    stamp = time.time() - (7200 if old else 10)
    os.utime(path, (stamp, stamp))
    return path


def _cfg(root: Path, *, seconds: int, age: int = 3600) -> dict:
    return {
        "path": str(root),
        "file_pattern": "*",
        "file_done_suffix": ".done",
        "file_stability_seconds": seconds,
        "file_min_age_seconds": age,
    }


@pytest.mark.parametrize("seconds", [1, 30])
@pytest.mark.parametrize("young_count", [0, 3])
def test_no_initial_observed_files_does_not_wait(tmp_path, monkeypatch, seconds, young_count):
    for i in range(young_count):
        _file(tmp_path, f"part-{i}.json.done", old=False, value=i)
    source = LocalSource(_cfg(tmp_path, seconds=seconds))
    requested = []
    clock = SimpleNamespace(time=time.time, sleep=requested.append)
    monkeypatch.setattr(local_module, "time", clock)
    assert list(source.read()) == []
    assert requested == []
    assert len(list(tmp_path.iterdir())) == young_count


@pytest.mark.parametrize("include_young", [False, True])
def test_initial_observed_files_keep_both_stats_and_wait(tmp_path, monkeypatch, include_young):
    old_a = _file(tmp_path, "a.json.done", old=True, value=1)
    old_b = _file(tmp_path, "b.json.done", old=True, value=2)
    files = [old_a, old_b]
    if include_young:
        files.append(_file(tmp_path, "c.json.done", old=False, value=3))
    source = LocalSource(_cfg(tmp_path, seconds=1))
    requested = []
    observed = []
    phase = ["first"]
    original_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path in files:
            observed.append((phase[0], path))
        return original_stat(path, *args, **kwargs)

    def sleep(seconds):
        requested.append(seconds)
        phase[0] = "second"

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(local_module, "time", SimpleNamespace(time=time.time, sleep=sleep))
    assert source._stable_candidates(files) == [old_a, old_b]
    assert requested == [1]
    assert observed == [("first", p) for p in files] + [("second", old_a), ("second", old_b)]


def test_zero_stability_age_and_metadata_are_unchanged(tmp_path, monkeypatch):
    old = _file(tmp_path, "a.json.done", old=True, value=1)
    _file(tmp_path, "b.json.done", old=False, value=2)
    _file(tmp_path, "c.json", old=True, value=3)
    requested = []
    monkeypatch.setattr(local_module, "time", SimpleNamespace(time=time.time, sleep=requested.append))
    got = list(LocalSource(_cfg(tmp_path, seconds=0)).read())
    assert requested == []
    assert got == [(old.read_bytes(), {"source_filename": "a.json", "source_path": str(old)})]


def test_default_without_age_or_stability_preserves_sorted_records(tmp_path, monkeypatch):
    b = _file(tmp_path, "b.json", old=False, value=2)
    a = _file(tmp_path, "a.json", old=True, value=1)
    requested = []
    monkeypatch.setattr(local_module, "time", SimpleNamespace(time=time.time, sleep=requested.append))
    got = list(LocalSource({"path": str(tmp_path), "file_pattern": "*.json"}).read())
    assert requested == []
    assert got == [
        (path.read_bytes(), {"source_filename": path.name, "source_path": str(path)})
        for path in [a, b]
    ]
