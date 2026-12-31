"""P08 changes only the allocation strategy of two CSV emptiness checks."""

import tracemalloc

import pytest

from tram.pipeline.columnar_lane import _csv_has_content, _read_table, transform_chunk_columnar
from tram.serializers.csv_serializer import CsvSerializer

pa = pytest.importorskip("pyarrow")
import pyarrow.csv as pacsv  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402


def test_all_bytes_and_offset_match_original_strip():
    for value in range(256):
        for length in (0, 1, 13):
            body = b" \t" * length + bytes([value]) + b"\v\f\n" * length
            data = b"header\r\n" + body
            for start in (0, 8, 8 + length, len(data) - 1, len(data)):
                assert _csv_has_content(data, start) == bool(data[start:].strip())
    # Unicode-aware regex and str.isspace() are not equivalent for these bytes.
    for raw in (b"", b" \t\n\r\v\f", b"\xe2\x80\x83", b"\x85", b"\x1c", b"\xa0"):
        assert _csv_has_content(raw) == bool(raw.strip())


def test_padded_data_and_ordinary_data_bound_preflight_temporaries():
    for data, start, expected in [
        (b"h\n" + b"1,2\n" * 400_000, 2, True),
        (b"h\n" + b" \t\n\r\v\f" * 200_000, 2, False),
        (b"h\n" + b" " * (2**18 - 1) + b"x" + b" " * 1000, 2, True),
        (b"h\n" + b" " * (2**18) + b"x" + b" " * 1000, 2, True),
    ]:
        tracemalloc.start()
        try:
            value = _csv_has_content(data, start)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert value is expected
        assert peak < 192 * 1024  # Python temporaries only, not process RSS.


@pytest.mark.parametrize(
    "raw,fields,rows",
    [
        (b"", [], []),
        (b"\xef\xbb\xbf", [], []),
        (b"\t\v\f\r\n ", [], []),
        (b"a,b", ["a", "b"], []),
        (b"a,b\r\n", ["a", "b"], []),
        (b"a,b\r\n\v\f \r\n\t", ["a", "b"], []),
        (b"\xef\xbb\xbfa,b\n01,02\n", ["a", "b"], [{"a": "01", "b": "02"}]),
        (b'a,b\r\n"z\nq",01\r\n', ["a", "b"], [{"a": "z\nq", "b": "01"}]),
        (b"a,b\n\x1c,2\n", ["a", "b"], [{"a": "\x1c", "b": "2"}]),
        (b"a,b\n ,\t\r\n", ["a", "b"], [{"a": " ", "b": "\t"}]),
        (b'  a,b\n  1," "\n', ["  a", "b"], [{"  a": "  1", "b": " "}]),
    ],
)
def test_actual_arrow_read_preserves_header_types_rows(raw, fields, rows):
    table = _read_table(raw, CsvSerializer({}), pa, pacsv, pq)
    assert table.column_names == fields
    assert all(f.type == pa.string() for f in table.schema)
    assert table.to_pylist() == rows


@pytest.mark.parametrize(
    "raw",
    [
        b"a,a\n1,2",
        b"a,b\n1\n",
        b"a,b\n1,2,3",
        b"a,b\n\xff,2",
    ],
)
def test_invalid_or_duplicate_falls_back_without_partial_columnar_result(raw):
    ser = CsvSerializer({})
    assert transform_chunk_columnar(raw, ser, [], ser) is None


def test_no_header_dialect_and_bytearray_eligibility():
    c = CsvSerializer({"delimiter": ";", "quotechar": "'"})
    t = _read_table(b"a;b\n' ';01\r\n", c, pa, pacsv, pq)
    assert t.to_pylist() == [{"a": " ", "b": "01"}]
    assert transform_chunk_columnar(b"1,2\n", CsvSerializer({"has_header": False}), [], c) is None
    src = bytearray(b"\xef\xbb\xbfa,b\n01,02\n")
    s = CsvSerializer({})
    assert transform_chunk_columnar(src, s, [], s) == transform_chunk_columnar(bytes(src), s, [], s)
