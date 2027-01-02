"""Opt-in structured_v2 correctness and offline state refusal."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime

import pytest
import yaml

from tram.core.exceptions import ConfigError, WindowStateIntegrityError
from tram.persistence.db import TramDB
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.loader import load_pipeline
from tram.pipeline.state_store import DbTransformStateStore, HttpTransformStateStore
from tram.transforms.window_aggregate import WindowAggregateTransform

T = 1735689600
A = ("a\x1fb", "c")
B = ("a", "b\x1fc")

def event(group, offset, value):
    return {"a": group[0], "b": group[1], "t": T + offset, "v": value}

EVENTS = [event(A, 1, 11), event(B, 1, 21), event(B, 61, 22), event(A, 61, 12)]
ADVANCE = event(("clock", ""), 240, 100)

@pytest.fixture
def yaml_path(tmp_path):
    (tmp_path / "in").mkdir()
    cfg = {"pipeline": {
        "name": "structured-window", "on_error": "abort",
        "source": {"type": "local", "path": str(tmp_path / "in"), "file_pattern": "events.json"},
        "serializer_in": {"type": "json"}, "serializer_out": {"type": "json"},
        "sinks": [{"type": "local", "path": str(tmp_path / "out"), "filename_template": "{run_id}_{part}.json"}],
        "transforms": [{"type": "window_aggregate", "group_key_format": "structured_v2",
                        "group_by": ["a", "b"], "window_seconds": 60, "allowed_lateness_seconds": 120,
                        "timestamp_field": "t", "operations": {"count": "count:v", "total": "sum:v",
                        "first": "first:v", "last": "last:v"}}],
    }}
    p = tmp_path / "pipe.yml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return p

def _db(p):
    return TramDB(url=f"sqlite:///{p.parent / 'state.db'}")

def _tick(p, rows, run_id, *, flush=False, store_factory=DbTransformStateStore, modify_executor=None):
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401

    cfg, raw = load_pipeline(p)
    (p.parent / "in/events.json").write_text(json.dumps(rows), encoding="utf-8")
    db = _db(p)
    ex = PipelineExecutor(state_store=store_factory(db))
    if modify_executor:
        modify_executor(ex)
    result = ex.batch_run(cfg, run_id=run_id, config_sha256=hashlib.sha256(raw.encode()).hexdigest(), flush=flush)
    return result

def _raw(p):
    with sqlite3.connect(p.parent / "state.db") as con:
        return con.execute("SELECT * FROM transform_state ORDER BY pipeline_name").fetchall()

def _outputs(p):
    return [x for f in sorted((p.parent / "out").glob("*.json"))
            for x in json.loads(f.read_text(encoding="utf-8"))]

def test_real_sqlite_fresh_processes(yaml_path):
    p = yaml_path
    code = """
import sys
from pathlib import Path
from tram.pipeline.loader import load_pipeline
from tram.persistence.db import TramDB
from tram.pipeline.state_store import DbTransformStateStore
from tram.pipeline.executor import PipelineExecutor
import hashlib
import tram.connectors, tram.serializers, tram.transforms
p=Path(sys.argv[1]); cfg, raw=load_pipeline(p)
db=TramDB(url=f"sqlite:///{p.parent / 'state.db'}")
r=PipelineExecutor(state_store=DbTransformStateStore(db)).batch_run(cfg,run_id=sys.argv[2],config_sha256=hashlib.sha256(raw.encode()).hexdigest(),flush=sys.argv[3]=='1')
assert r.status.value=='success', r.error
"""
    for idx, rows in enumerate([EVENTS, [ADVANCE], [], []], 1):
        (p.parent / "in/events.json").write_text(json.dumps(rows), encoding="utf-8")
        subprocess.run([sys.executable, "-c", code, str(p), f"stage{idx}", str(int(idx >= 3))],
                       check=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        current = _db(p).load_transform_state("structured-window")["state"]["window_aggregate:0"]
        if idx == 1:
            assert current["group_key_version"] == 2
            assert len(current["windows"]) == 2
            assert sum(len(w) for w in current["windows"].values()) == 4
        if idx in (3, 4):
            assert not current["windows"]
    records = _outputs(p)
    partial = [r for r in records if not r["window_complete"]]
    assert len(partial) == 1 and partial[0]["total"] == 100
    done = [r for r in records if r["window_complete"]]
    observed = {(r["a"], r["b"], int(datetime.fromisoformat(r["window_start"]).timestamp())):
                (r["sample_count"], r["total"], r["first"], r["last"]) for r in done}
    expected = {(r["a"], r["b"], r["t"] // 60 * 60): (1, r["v"], r["v"], r["v"]) for r in EVENTS}
    assert len(done) == 4 and observed == expected

@pytest.mark.parametrize("defect", [
    "legacy", "unknown", "bad_end", "wrong_key", "bad_count", "bad_watermark",
    "sibling", "stale", "json_corrupt", "duplicate_json", "missing_state_key",
])
def test_invalid_state_does_not_open_io_or_overwrite(yaml_path, defect):
    p = yaml_path
    assert _tick(p, EVENTS, "init").status.value == "success"
    db = _db(p)
    row = db.load_transform_state("structured-window")
    x = copy.deepcopy(row["state"])
    blob = x["window_aggregate:0"]
    w = next(iter(blob["windows"].values()))
    ent = next(iter(w.values()))
    fingerprint = row["config_sha256"]
    if defect == "legacy":
        blob.pop("group_key_version")
    elif defect == "unknown":
        blob["group_key_version"] = 3
    elif defect == "bad_end":
        w["bad"] = w.pop(next(iter(w)))
    elif defect == "wrong_key":
        blob["windows"]["wrong"] = blob["windows"].pop(next(iter(blob["windows"])))
    elif defect == "bad_count":
        ent["sample_count"] = 0
    elif defect == "bad_watermark":
        blob["max_ts"] = None
    elif defect == "sibling":
        x["counter_delta:1"] = {"other": {"v": 1, "t": 2}}
    elif defect == "stale":
        fingerprint = "stale"
    elif defect == "missing_state_key":
        x = {}
    raw = json.dumps(x)
    if defect == "json_corrupt":
        raw = "{invalid"
    elif defect == "duplicate_json":
        raw = raw.replace('"group_key_version": 2', '"group_key_version": 3, "group_key_version": 2')
    with sqlite3.connect(p.parent / "state.db") as con:
        con.execute("UPDATE transform_state SET state_json=?, config_sha256=? WHERE pipeline_name=?",
                    (raw, fingerprint, "structured-window"))
    before = _raw(p)
    def guard(ex):
        def forbidden(*_a, **_kw):
            pytest.fail("source/sink was opened for incompatible stored state")
        ex._build_source = forbidden
        ex._build_sinks = forbidden
    res = _tick(p, [ADVANCE], "refusal", flush=True, modify_executor=guard)
    assert res.status.value == "failed"
    assert _raw(p) == before
    assert not _outputs(p)
    assert json.loads((p.parent / "in/events.json").read_text()) == [ADVANCE]

def test_database_unavailable_and_http_rejected(yaml_path):
    p = yaml_path
    def broken(db):
        with sqlite3.connect(p.parent / "state.db") as con:
            con.execute("DROP TABLE transform_state")
        return DbTransformStateStore(db)
    def guard(ex):
        def forbidden(*_a, **_kw):
            pytest.fail("I/O opened before failed preflight")
        ex._build_source = forbidden
        ex._build_sinks = forbidden
    for factory in (broken, lambda _: HttpTransformStateStore("http://127.0.0.1:1")):
        r = _tick(p, EVENTS, "failed", store_factory=factory, modify_executor=guard)
        assert r.status.value == "failed" and not _outputs(p)

def test_late_invalid_record_in_complete_file_cannot_publish_or_advance_state(yaml_path):
    p = yaml_path
    assert _tick(p, EVENTS, "initial").status.value == "success"
    before = _raw(p)
    # The first record advances the watermark and would normally produce 4
    # completed rows. A bad final record causes the whole decoded source file
    # to abort before any of those staged in-memory results reach a sink.
    r = _tick(p, [ADVANCE, {"a": "bad", "b": "last", "v": 42}], "bad-late", flush=True)
    assert r.status.value == "failed" and not _outputs(p) and _raw(p) == before
    assert _tick(p, [ADVANCE], "replayed").status.value == "success"
    assert len(_outputs(p)) == 4

@pytest.mark.parametrize("field,value", [
    ("record_chunk_size", 1), ("batch_size", 1), ("on_error", "continue"),
    ("pipelined_io", True), ("workers", {"count": "all"}), ("schedule", {"type": "stream"}),
    ("delivery", {"contract": "strict"}),
])
def test_unsupported_scope_never_loads(yaml_path, field, value):
    cfg = yaml.safe_load(yaml_path.read_text())
    cfg["pipeline"][field] = value
    yaml_path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ConfigError, match="structured_v2"):
        load_pipeline(yaml_path)

def _transform(group_by, **opts):
    return WindowAggregateTransform({"group_key_format": "structured_v2",
        "group_by": group_by, "timestamp_field": "t", "operations": {"n": "count:v", "first": "first:v", "last": "last:v"},
        "window_seconds": 60, "allowed_lateness_seconds": 120, **opts})

def _roundtrip(group_by, rows, **opts):
    t = _transform(group_by, **opts)
    emitted = t.apply(rows)
    state = json.loads(json.dumps(t.get_state()))
    reopened = _transform(group_by, **opts)
    reopened.set_state(state)
    return emitted + reopened.close(True)

def _typed(v):
    return type(v).__name__, json.dumps(v, sort_keys=True)

@pytest.mark.parametrize("group_by", [["a"], ["nest.a"], ["a", "b"], ["nest.a", "nest.b"]])
def test_typed_null_and_control_values(group_by):
    vals = [None, None, False, 0, 0., "0", True, 1, 1., "1", "\x1eN", "\x1f", "\x1ei:1",
            {"j": "\x1f"}, ["\x1f"], ""]
    rows = []
    for idx, val in enumerate(vals):
        row = {"t": T+1, "v": idx}
        dest = row.setdefault("nest", {}) if "." in group_by[0] else row
        if idx:
            dest["a"] = val
        if len(group_by) > 1:
            dest["b"] = "stable"
        rows.append(row)
    out = _roundtrip(group_by, rows)
    counts = {_typed(x[group_by[0]]): x["sample_count"] for x in out}
    assert len(out) == 15 and counts[_typed(None)] == 2
    assert counts == {_typed(v): (2 if v is None else 1) for v in vals}
    assert next(x for x in out if x[group_by[0]] is None)["last"] == 1

def test_ties_and_dst_order():
    groups = [("z", "x"), ("aa", "x"), ("b", "x"), ("a!", "x")]
    rows = [event(g, 1, i) for i, g in enumerate(groups)]
    assert [r["a"] for r in _roundtrip(["a", "b"], rows)] == [g[0] for g in groups]
    rows.append(ADVANCE)
    assert [r["a"] for r in _roundtrip(["a", "b"], rows) if r["window_complete"]] == sorted(g[0] for g in groups)
    dst = _roundtrip(["a"], [{"a":"K","t":"2025-11-02T01:30:00-04:00","v":1},
                             {"a":"K","t":"2025-11-02T01:30:00-05:00","v":2}],
                     window_seconds=3600, align_timezone="America/New_York")
    assert [(r["window_start"],r["window_end"]) for r in dst] == [
        ("2025-11-02T01:00:00-04:00","2025-11-02T01:00:00-05:00"),
        ("2025-11-02T01:00:00-05:00","2025-11-02T02:00:00-05:00"),
    ]
    tie = _roundtrip(["a"], [
        {"a":"g","t":T+5,"v":"later"}, {"a":"g","t":T+1,"v":"first"},
        {"a":"g","t":T+1,"v":"tie"}, {"a":"g","t":T+5,"v":"last"},
    ])[0]
    assert (tie["first"], tie["last"]) == ("first", "last")

def test_failed_set_state_keeps_live_snapshot():
    obj = _transform(["a", "b"])
    obj.apply(EVENTS)
    orig = obj.get_state()
    wrong = copy.deepcopy(orig)
    wrong["windows"]["bad"] = wrong["windows"].pop(next(iter(wrong["windows"])))
    with pytest.raises(WindowStateIntegrityError):
        obj.set_state(wrong)
    assert obj.get_state() == orig


def test_controller_refuses_activation_and_rollback_without_dropping_old_state(yaml_path):
    from tram.pipeline.controller import PipelineController
    p = yaml_path
    v2, _ = load_pipeline(p)
    v2_text = p.read_text()
    old_yaml = yaml.safe_load(v2_text)
    old_yaml["pipeline"]["transforms"][0].pop("group_key_format")
    legacy_text = yaml.safe_dump(old_yaml)
    p.write_text(legacy_text)
    legacy, _ = load_pipeline(p)
    assert _tick(p, EVENTS, "old").status.value == "success"
    db = _db(p)
    controller = PipelineController(db=db)
    controller.register(legacy, legacy_text)
    before = _raw(p)
    with pytest.raises(ConfigError, match="fresh isolated pipeline"):
        controller.update(legacy.name, v2_text)
    version = db.save_pipeline_version(legacy.name, v2_text)
    with pytest.raises(ConfigError, match="rollback unsupported"):
        controller.rollback(legacy.name, version)
    assert _raw(p) == before
    assert controller.get(legacy.name).yaml_text == legacy_text
    # Reverse direction: a current v2 config may not be changed or downgraded
    # through the ordinary state-purging lifecycle path either.
    migrated = PipelineController(db=db)
    migrated.manager.register(v2, yaml_text=v2_text)
    with pytest.raises(ConfigError, match="fresh isolated pipeline"):
        migrated.update(v2.name, legacy_text)
    old_version = db.save_pipeline_version(v2.name, legacy_text)
    with pytest.raises(ConfigError, match="rollback unsupported"):
        migrated.rollback(v2.name, old_version)
    assert _raw(p) == before


@pytest.mark.parametrize("op", ["sum", "avg"])
def test_finite_operands_overflow_before_cli_watermark_delivery(yaml_path, op):
    cfg = yaml.safe_load(yaml_path.read_text())
    cfg["pipeline"]["transforms"][0]["operations"] = {"total": f"{op}:v"}
    yaml_path.write_text(yaml.safe_dump(cfg))
    (yaml_path.parent / "in/events.json").write_text(json.dumps([
        event(A, 1, 1e308), event(A, 1, 1e308), ADVANCE,
    ]))
    result = subprocess.run(
        [sys.executable, "-c", "from tram.cli.main import app; app()", "run", str(yaml_path)],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "overflowed" in result.stdout + result.stderr
    assert not _outputs(yaml_path)


@pytest.mark.parametrize("op", ["sum", "avg"])
@pytest.mark.parametrize("flush", [False, True])
def test_persisted_finite_operands_overflow_does_not_publish_or_persist(yaml_path, op, flush, monkeypatch):
    from tram.connectors.local.sink import LocalSink

    p = yaml_path
    cfg = yaml.safe_load(p.read_text())
    cfg["pipeline"]["transforms"][0]["operations"] = {"total": f"{op}:v"}
    p.write_text(yaml.safe_dump(cfg))
    # One finite extreme in the saved bucket, plus a different earlier
    # window that the bad file would close before hitting the late overflow.
    first = [event(("early", "window"), 1, 3), event(A, 61, 1e308)]
    assert _tick(p, first, "init").status.value == "success"
    before = _raw(p)
    assert not _outputs(p)
    commits = []
    original_commit = LocalSink.commit
    def observed_commit(self, **kwargs):
        commits.append(True)
        return original_commit(self, **kwargs)
    monkeypatch.setattr(LocalSink, "commit", observed_commit)
    # T+180 closes the earlier t=0..60 group, but allowed lateness means
    # the t=60..120 window is still open for the late extreme operand.
    bad = [event(("advance", "clock"), 181, 7), event(A, 62, 1e308)]
    if not flush:
        bad.append(ADVANCE)
    status = _tick(p, bad, "bad-overflow", flush=flush)
    assert status.status.value == "failed" and "overflowed" in status.error
    assert _raw(p) == before
    assert not _outputs(p)
    assert not commits
    assert json.loads((p.parent / "in/events.json").read_text()) == bad
    # Recover the old finite state on a valid subsequent input; it must not
    # have incorporated either the dropped extreme or the abandoned clock.
    ok = _tick(p, [ADVANCE], "safe", flush=True)
    assert ok.status.value == "success"
    by_group = {(x["a"], x["b"]): x for x in _outputs(p)}
    assert by_group[A]["total"] == 1e308 and by_group[A]["sample_count"] == 1
    assert by_group[("early", "window")]["total"] == 3


@pytest.mark.parametrize("template", [
    "{{run_id}}_{{part}}.json", "{run_id!r}_{part}.json", "{run_id}_{part}.json/..",
    "./{run_id}_{part}.json", "{run_id}_{part}_{{x}}.json", "{run_id:>20}_{part}.json",
])
def test_unsafe_name_rejected(yaml_path, template):
    cfg = yaml.safe_load(yaml_path.read_text())
    cfg["pipeline"]["sinks"][0]["filename_template"] = template
    yaml_path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ConfigError, match="structured_v2"):
        load_pipeline(yaml_path)


@pytest.mark.parametrize("pattern", ["*.json", "events[12].json", "**/events.json", "../event.json"])
def test_multiple_input_unit_or_path_alias_rejected(yaml_path, pattern):
    cfg = yaml.safe_load(yaml_path.read_text())
    cfg["pipeline"]["source"]["file_pattern"] = pattern
    yaml_path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ConfigError, match="structured_v2"):
        load_pipeline(yaml_path)


def test_recursive_even_literal_rejected(yaml_path):
    cfg = yaml.safe_load(yaml_path.read_text())
    cfg["pipeline"]["source"]["recursive"] = True
    yaml_path.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ConfigError, match="structured_v2"):
        load_pipeline(yaml_path)


def test_two_runs_and_same_run_partial_completed_survive(yaml_path):
    p = yaml_path
    r = _tick(p, [event(A, 1, 11), event(B, 240, 21)], "one", flush=True)
    assert r.status.value == "success"
    out = p.parent / "out"
    first = {f.name: f.read_bytes() for f in out.glob("*.json")}
    assert set(first) == {"one_00001.json", "one-window-flush_00001.json"}
    r = _tick(p, [event(A, 481, 31), event(B, 720, 41)], "two", flush=True)
    assert r.status.value == "success"
    files = {f.name: f.read_bytes() for f in out.glob("*.json")}
    assert len(files) == 4 and all(files[k] == v for k, v in first.items())
    assert {x["total"] for x in _outputs(p)} == {11, 21, 31, 41}
    assert all(x["sample_count"] == 1 for x in _outputs(p))


def test_directory_alias_refused_before_source_open(yaml_path):
    p = yaml_path
    cfg = yaml.safe_load(p.read_text())
    actual = p.parent / "in"
    alias = p.parent / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    cfg["pipeline"]["sinks"][0]["path"] = str(alias)
    p.write_text(yaml.safe_dump(cfg))
    def guard(ex):
        def forbidden(*_args, **_kwargs):
            pytest.fail("opened source/sink before directory alias refusal")
        ex._build_source = forbidden
        ex._build_sinks = forbidden
    assert _tick(p, EVENTS, "no-alias", modify_executor=guard).status.value == "failed"
    assert {f.name for f in actual.iterdir()} == {"events.json"}
