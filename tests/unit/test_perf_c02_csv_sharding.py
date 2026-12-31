"""Single-source CSV process shards must agree with an intact source unit."""

from __future__ import annotations

import csv
import io
import json

import pytest

import tram.connectors  # noqa: F401
import tram.serializers  # noqa: F401
import tram.transforms  # noqa: F401
from tram.models.pipeline import PipelineConfig
from tram.pipeline import process_sharding as ps
from tram.pipeline.executor import PipelineExecutor


def _csv(rows, **dialect):
    dst = io.StringIO(newline="")
    csv.writer(dst, **dialect).writerows(rows)
    return dst.getvalue().encode()


def _run(tmp_path, monkeypatch, raw, sin, sout, transforms, *, use_pool):
    srcdir = tmp_path / "in"
    srcdir.mkdir()
    (srcdir / "data.bin").write_bytes(raw)
    real_pool = ps.ProcessPoolExecutor
    calls = []

    def observed_pool(*args, **kwargs):
        calls.append(kwargs["max_workers"])
        return real_pool(*args, **kwargs)

    monkeypatch.setattr(ps, "ProcessPoolExecutor", observed_pool)
    outputs = []
    states = []
    for n in (1, 2):
        dest = tmp_path / f"out{n}"
        config = PipelineConfig(
            name="csv-shard-parity",
            process_workers=n,
            on_error="abort",
            source={
                "type": "local",
                "path": str(srcdir),
                "file_pattern": "data.bin",
                "skip_processed": False,
            },
            serializer_in=sin,
            serializer_out=sout,
            transforms=transforms,
            sinks=[{"type": "local", "path": str(dest), "filename_template": "data.out"}],
        )
        result = PipelineExecutor().batch_run(config)
        assert result.status.value == "success", result.error
        states.append(
            (result.records_in, result.records_out, result.records_skipped, result.errors)
        )
        files = list(dest.glob("**/*")) if dest.exists() else []
        assert all(not p.is_file() or p.name == "data.out" for p in files), files
        path = dest / "data.out"
        outputs.append(path.read_bytes() if path.exists() else b"")
    assert states[0] == states[1]
    assert outputs[0] == outputs[1]
    assert bool(calls) is use_pool, calls
    return outputs[1], states[1]


@pytest.mark.parametrize("has_header", [False, True])
@pytest.mark.parametrize("minimum", [0, 70, 200])
def test_first_survivor_owns_csv_header(tmp_path, monkeypatch, has_header, minimum):
    rows = [{"i": i, "payload": "p" * 100} for i in range(100)]
    raw = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
    result, counts = _run(
        tmp_path,
        monkeypatch,
        raw,
        {"type": "ndjson"},
        {"type": "csv", "has_header": has_header},
        [
            {"type": "filter", "condition": f"i >= {minimum}"},
            {"type": "project", "fields": {"index": "i", "value": "payload"}},
        ],
        use_pool=True,
    )
    expected = [(r["i"], r["payload"]) for r in rows if r["i"] >= minimum]
    assert result == _csv(([("index", "value")] if has_header and expected else []) + expected)
    assert counts[:3] == (100, len(expected), 0)


@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_quoted_logical_record_not_cut(tmp_path, monkeypatch, eol):
    # The LF after the midpoint falls inside the quoted field, not between rows.
    value = ("A" * 2800) + eol + "'quoted';" + ("B" * 1900)
    raw = _csv(
        [("id", "text"), ("001", value), ("002", "last")],
        delimiter=";",
        quotechar="'",
        lineterminator=eol,
    )
    out, counts = _run(
        tmp_path,
        monkeypatch,
        raw,
        {"type": "csv", "delimiter": ";", "quotechar": "'"},
        {"type": "ndjson"},
        [{"type": "project", "fields": {"id": "id", "text": "text"}}],
        use_pool=False,
    )
    assert [json.loads(line) for line in out.splitlines()] == [
        {"id": "001", "text": value},
        {"id": "002", "text": "last"},
    ]
    assert counts[:3] == (2, 2, 0)


def test_unproven_schema_reorder_and_missing_keys_replay(tmp_path, monkeypatch):
    rows = [dict(a=str(i), b="x" * 90) for i in range(45)]
    rows += [dict(b="y" * 90, a=str(i), extra="ignored") for i in range(45, 95)]
    rows += [{"a": "missing b"} for _ in range(5)]
    raw = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
    out, _ = _run(
        tmp_path,
        monkeypatch,
        raw,
        {"type": "ndjson"},
        {"type": "csv"},
        [{"type": "filter", "condition": "1 == 1"}],
        use_pool=False,
    )
    assert out == _csv([("a", "b"), *((r.get("a", ""), r.get("b", "")) for r in rows)])


def test_quoted_input_and_output_header_newlines(tmp_path, monkeypatch):
    pairs = [(str(i), "payload" * 12) for i in range(80)]
    raw = _csv([("source\nid", "txt"), *pairs])
    out, _ = _run(
        tmp_path,
        monkeypatch,
        raw,
        {"type": "csv"},
        {"type": "csv", "delimiter": ";", "quotechar": "'"},
        [{"type": "project", "fields": {"dest\nid": "source\nid", "txt": "txt"}}],
        use_pool=False,
    )
    assert out == _csv([("dest\nid", "txt"), *pairs], delimiter=";", quotechar="'")


@pytest.mark.parametrize("ragged", [False, True])
def test_headered_csv_filters_safe_only_without_overflow(tmp_path, monkeypatch, ragged):
    pairs = [(str(i), "payload" * 15) for i in range(80)]
    data = [("i", "text"), *pairs]
    if ragged:
        data[62] += ("overflow",)
    raw = _csv(data)
    out, _ = _run(
        tmp_path,
        monkeypatch,
        raw,
        {"type": "csv"},
        {"type": "csv", "quotechar": "'"},
        [{"type": "filter", "condition": "1 == 1"}],
        use_pool=not ragged,
    )
    assert out == _csv([("i", "text"), *pairs], quotechar="'")


@pytest.mark.parametrize("internal_bom", [False, True])
def test_headerless_input_preserves_first_cell_of_each_shard(tmp_path, monkeypatch, internal_bom):
    rows = [(f"{i:03}", "x" * 95) for i in range(100)]
    if internal_bom:
        rows[51] = ("\ufeff051", rows[51][1])
    out, counts = _run(
        tmp_path,
        monkeypatch,
        _csv(rows, delimiter=";"),
        {"type": "csv", "delimiter": ";", "has_header": False},
        {"type": "csv", "has_header": False},
        [{"type": "project", "fields": {"a": "field_0", "b": "field_1"}}],
        use_pool=not internal_bom,
    )
    assert out == _csv(rows)
    assert counts[:3] == (100, 100, 0)


def test_invalid_csv_dialect_fails_without_publishing(tmp_path):
    indir = tmp_path / "in"
    indir.mkdir()
    (indir / "x.csv").write_bytes(b"id,value\n" + b"01,abc\n" * 1000)
    for n in (1, 2):
        dst = tmp_path / f"out{n}"
        cfg = PipelineConfig(
            name="bad-dialect",
            process_workers=n,
            on_error="abort",
            source={
                "type": "local",
                "path": str(indir),
                "file_pattern": "x.csv",
                "skip_processed": False,
            },
            serializer_in={"type": "csv", "quotechar": "not-one-character"},
            serializer_out={"type": "ndjson"},
            transforms=[{"type": "project", "fields": {"i": "id"}}],
            sinks=[{"type": "local", "path": str(dst), "filename_template": "x.out"}],
        )
        result = PipelineExecutor().batch_run(cfg)
        assert result.status.value == "failed"
        assert "quotechar" in (result.error or "")
        assert not list(dst.glob("**/*"))
