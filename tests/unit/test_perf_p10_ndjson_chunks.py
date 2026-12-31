"""P10: preserve physical line errors and exact record chunk boundaries on both decoders."""

import json

import pytest

from tram.core.exceptions import SerializerError
from tram.serializers import ndjson_serializer as mod


@pytest.fixture(params=("orjson", "stdlib"))
def serializer(request, monkeypatch):
    if request.param == "stdlib":
        monkeypatch.setattr(mod, "_orjson", None)
    else:
        assert mod._orjson is not None, "The required fast decoder must actually be exercised"
    return mod.NdjsonSerializer({})


@pytest.mark.parametrize("size", (1, 2, 3, 7, 19, 100))
def test_interleaved_shapes_sizes_and_ownership(serializer, size):
    values = [{"k": "中"}, [], [True, None, {"x": [4]}, [2, 3], 0, "अ", 1.5] * 5, 1, False, {}]
    data = b" \r\n" + b"\r\n\n".join(json.dumps(v, ensure_ascii=False).encode() for v in values)
    expected = [
        x if isinstance(x, dict) else {"_value": x}
        for value in values for x in (value if isinstance(value, list) else [value])
    ]
    chunks = list(serializer.parse_chunks(data, size))
    assert len({id(c) for c in chunks}) == len(chunks)
    assert json.dumps(chunks, sort_keys=True) == json.dumps(
        [expected[i:i + size] for i in range(0, len(expected), size)], sort_keys=True
    )


def test_empty_eager_and_incremental(serializer):
    assert list(serializer.parse_chunks(b"\r\n[]\n  ", 5)) == []
    assert list(serializer.parse_chunks(b"\r\n[]\n  ", 0)) == [[]]
    assert list(serializer.parse_chunks(b' [{"x":2},null]', -1)) == [[{"x": 2}, {"_value": None}]]


@pytest.mark.parametrize("bad", (b"{broken", b"\xff"))
def test_prior_chunks_only_before_malformed_tail(serializer, bad):
    it = serializer.parse_chunks(b"\r\n[1,2,3,4,5]\n" + bad, 2)
    first = next(it)
    first.clear()  # The consumer owns its yielded list.
    assert next(it) == [{"_value": 3}, {"_value": 4}]
    with pytest.raises(SerializerError) as err:
        next(it)
    msg = str(err.value)
    assert ("parse error on line 3" in msg or bad == b"\xff" and "decode error" in msg)
    assert list(it) == []


@pytest.mark.parametrize(("payload", "kind"), [(b"[]", "array"), (b"true", "scalar")])
def test_strict_keeps_physical_line_and_error_before_partial(serializer, payload, kind):
    serializer.strict = True
    it = serializer.parse_chunks(b'\r\n{"ok":1}\n' + payload, 2)
    with pytest.raises(SerializerError, match=f"strict mode: line 3 is a (JSON )?{kind}"):
        next(it)
