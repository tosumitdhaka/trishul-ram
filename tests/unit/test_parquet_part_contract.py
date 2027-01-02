"""Ordinary valid Parquet records in separate parts; not a unified writer contract."""

import io

import pytest

from tram.serializers.parquet_serializer import ParquetSerializer

# Normal dev-only CI does not install this optional codec. The scoped real
# Parquet adapter installs it and requires these exact tests with zero skips.
pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402


@pytest.mark.parametrize(
    "values,size",
    [([None, 7], 0), ([None, 7], 1), ([3, 7], 1)],
    ids=["mixed-eager", "late-value-parts", "typed-parts"],
)
def test_ordinary_parquet_part_schema(tmp_path, values, size):
    rows = [{"id": i, "late": value} for i, value in enumerate(values)]
    schema = pa.schema([("id", pa.int64()), ("late", pa.int64())])
    source = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), source)
    serializer = ParquetSerializer({})
    parts = serializer.parse_chunks(source.getvalue(), size)
    actual = []
    files = []
    for i, part in enumerate(parts):
        path = tmp_path / f"rows_{i:05}.parquet"
        path.write_bytes(serializer.serialize(part))
        table = pq.read_table(path)
        assert table.schema.names == ["id", "late"]
        assert table.schema.field("id").type == pa.int64()
        assert table.schema.field("late").type == (
            pa.null() if all(r["late"] is None for r in part) else pa.int64()
        )
        actual.extend(table.to_pylist())
        files.append(path)
    assert actual == rows and len(files) == (2 if size else 1)
    assert all(type(r["id"]) is int for r in actual)
    assert all(type(r["late"]) is int or r["late"] is None for r in actual)
    # Individual files are already proven valid. A mixed-type directory may
    # or may not be readable depending on the reader; do not require failure.
    try:
        data = pq.read_table(tmp_path)
    except pa.ArrowNotImplementedError as exc:
        assert values[0] is None and size == 1
        assert "Unsupported cast from int64 to null" in str(exc)
    else:
        assert data.schema.field("late").type == pa.int64()
        assert data.to_pylist() == rows
