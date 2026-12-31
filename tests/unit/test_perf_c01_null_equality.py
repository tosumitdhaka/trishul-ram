"""Parquet column-to-column equality must select the same rows as Python (#137)."""
import io
from contextlib import nullcontext
from unittest.mock import patch

import pytest

from tram.core.context import RunStatus
from tram.models.pipeline import PipelineConfig
from tram.pipeline.columnar_lane import transform_chunk_columnar
from tram.pipeline.executor import PipelineExecutor
from tram.serializers.parquet_serializer import ParquetSerializer
from tram.transforms.filter_rows import FilterRowsTransform

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402


def _table(dtype, x, y):
    return pa.table({
        "id": [1, 2, 3, 4, 5],
        "a": pa.array([None, None, x, x, y], type=dtype),
        "b": pa.array([None, x, x, y, None], type=dtype),
    })


@pytest.mark.parametrize("dtype,x,y", [(pa.int64(), 1, 2), (pa.string(), "a", "b"), (pa.bool_(), False, True)])
@pytest.mark.parametrize(("condition", "ids"), [
    ("a == b", [1, 3]), ("not (a == b)", [2, 4, 5]),
    ("a != b", [2, 4, 5]), ("a == None", [1, 2]), ("None != b", [2, 3, 4]),
])
def test_nullable_parquet_consumer_and_row_lane(tmp_path, dtype, x, y, condition, ids):
    table = _table(dtype, x, y)
    src = tmp_path / "in"
    src.mkdir()
    pq.write_table(table, src / "in.parquet", row_group_size=2)
    expected = table.take(pa.array([i - 1 for i in ids]))
    for lane in ("arrow", "row"):
        out = tmp_path / lane
        out.mkdir()
        config = PipelineConfig(
            name="nullable-column-equality",
            source={"type": "local", "path": str(src), "file_pattern": "*.parquet", "skip_processed": False},
            serializer_in={"type": "parquet"}, transforms=[{"type": "filter", "condition": condition}],
            serializer_out={"type": "parquet"},
            sinks=[{"type": "local", "path": str(out), "filename_template": "received.parquet"}],
        )
        if lane == "row":
            guard = patch("tram.pipeline.columnar_lane.columnar_lane_eligible", return_value=False)
        elif condition == "a != b":
            # Nullable != deliberately falls back; its behavior remains Python's.
            guard = nullcontext()
        else:
            guard = patch.object(ParquetSerializer, "parse", side_effect=AssertionError("unexpected row fallback"))
        with guard:
            ctx = PipelineExecutor().batch_run(config)
        assert (ctx.status, ctx.records_in, ctx.records_out, ctx.records_skipped, list(ctx.errors)) == (
            RunStatus.SUCCESS, table.num_rows, len(ids), 0, [],
        )
        # The row serializer infers its schema from surviving Python records.
        # In particular a column with only None becomes Arrow null there;
        # the columnar writer retains the input type. Assert both contracts.
        expected_table = pa.Table.from_pylist(expected.to_pylist()) if lane == "row" else expected
        assert pq.read_table(out / "received.parquet").equals(expected_table)


@pytest.mark.parametrize("condition,expected", [
    ("a == b", [1, 3]), ("a == a", [1, 2, 3, 4, 5]),
    ("a == 1", [3, 4]), ("1 == a", [3, 4]),
    ("a == b or b == None", [1, 3, 5]), ("a == b and a == None", [1]), ("a != 1", None),
    ("missing == b", None), ("a == s", None),
])
def test_schema_and_literal_controls(condition, expected):
    table = _table(pa.int64(), 1, 2).append_column("s", pa.array(["x"] * 5))
    buf = io.BytesIO()
    pq.write_table(table, buf, row_group_size=1)
    ser = ParquetSerializer({})
    result = transform_chunk_columnar(buf.getvalue(), ser, [FilterRowsTransform({"condition": condition})], ser)
    if expected is None:
        assert result is None  # missing, incompatible, and nullable != keep safe row fallback
    else:
        assert result is not None
        payload, n_in, n_out, fmt = result
        assert (n_in, n_out, fmt) == (5, len(expected), "parquet")
        assert pq.read_table(io.BytesIO(payload)).equals(table.take(pa.array([i - 1 for i in expected])))


def test_nullable_float_equality_does_not_treat_nan_as_none():
    table = pa.table({"id": [1, 2, 3, 4], "a": [None, float("nan"), 0.0, None],
                      "b": [None, float("nan"), -0.0, float("nan")]})
    buf = io.BytesIO()
    pq.write_table(table, buf, row_group_size=1)
    ser = ParquetSerializer({})
    result = transform_chunk_columnar(buf.getvalue(), ser, [FilterRowsTransform({"condition": "a == b"})], ser)
    assert result is not None
    assert pq.read_table(io.BytesIO(result[0]))["id"].to_pylist() == [1, 3]
