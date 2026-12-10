"""Unit and parity tests for v1.10.2 Wave 3 performance optimizations."""

from __future__ import annotations

import hashlib
import ipaddress
import sys
import types
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

try:
    import jmespath  # noqa: F401

    HAS_JMESPATH = True
except ImportError:
    HAS_JMESPATH = False

from tram.core.exceptions import SerializerError
from tram.serializers.csv_serializer import CsvSerializer
from tram.serializers.ndjson_serializer import NdjsonSerializer
from tram.serializers.parquet_serializer import ParquetSerializer
from tram.serializers.pm_xml_serializer import PmXmlSerializer
from tram.serializers.xml_serializer import XmlSerializer
from tram.transforms.explode import ExplodeTransform, _safe_clone
from tram.transforms.hex_decode import HexDecodeTransform, _decode_packed_ip, _decode_tbcd
from tram.transforms.jmespath_extract import JmesPathExtractTransform
from tram.transforms.json_flatten import JsonFlattenTransform
from tram.transforms.mask import MaskTransform
from tram.transforms.melt import MeltTransform
from tram.transforms.select_from_list import SelectFromListTransform
from tram.transforms.timestamp_normalize import TimestampNormalizeTransform

# ── 1. High-Impact Transforms Parity ───────────────────────────────────────


class TestHexDecodeWave3Parity:
    def test_tbcd_table_parity_all_byte_values(self):
        for b in range(256):
            data = bytes([b])
            expected_digits = []
            for nib in (b & 0x0F, (b >> 4) & 0x0F):
                if nib != 0xF and 0 <= nib <= 9:
                    expected_digits.append(str(nib))
            assert _decode_tbcd(data) == "".join(expected_digits)

    def test_packed_ip_socket_matches_ipaddress_v4_and_v6(self):
        v4_samples = [b"\x00\x00\x00\x00", b"\xc0\xa8\x01\x01", b"\xff\xff\xff\xff", b"\x0a\x00\x00\x2a"]
        for raw in v4_samples:
            assert _decode_packed_ip(raw) == str(ipaddress.IPv4Address(raw))

        v6_samples = [
            b"\x00" * 16,
            b"\x00" * 15 + b"\x01",
            bytes.fromhex("20010db8000000000000000000000001"),
            bytes.fromhex("fe800000000000000202b3fffe1e8329"),
        ]
        for raw in v6_samples:
            assert _decode_packed_ip(raw) == str(ipaddress.IPv6Address(raw))

    def test_flat_hex_mode_fast_path_and_non_hex_passthrough(self):
        t = HexDecodeTransform(
            {
                "mode": "hex",
                "preserve_original": True,
                "overrides": [
                    {"path": "imsi", "decode_as": "digits", "format": "tbcd"},
                    {"path": "ip", "decode_as": "ip", "format": "packed"},
                    {"path": "ips", "decode_as": "ip", "format": "packed"},
                ],
            }
        )
        assert t._flat_hex_mode is True
        records = [
            {
                "imsi": "2143658709f1",
                "ip": "c0a8010a",
                "ips": ["0a000001", "not-hex"],
                "plain": "hello-world-not-hex",
                "odd_hex": "abc",
                "nested": {"untouched": "414243"},
            }
        ]
        out = t.apply(records)
        assert out[0]["imsi"] == "12345678901"
        assert out[0]["imsi_hex"] == "2143658709f1"
        assert out[0]["ip"] == "192.168.1.10"
        assert out[0]["ip_hex"] == "c0a8010a"
        assert out[0]["ips"] == ["10.0.0.1", "not-hex"]
        assert out[0]["plain"] == "hello-world-not-hex"
        assert out[0]["odd_hex"] == "abc"
        assert out[0]["nested"] == {"untouched": "414243"}

    def test_utf8_heuristic_with_printable_frozenset(self):
        t = HexDecodeTransform({"mode": "utf8_or_hex"})
        out = t.apply([{"a": "48656c6c6f0a", "b": "000102ff", "c": "plain_text"}])
        assert out == [{"a": "Hello\n", "b": "000102ff", "c": "plain_text"}]


class TestExplodeWave3Parity:
    def test_safe_clone_scalars_flat_dicts_and_nested_containers(self):
        for scalar in (1, 2.5, "abc", True, None, b"raw"):
            assert _safe_clone(scalar) is scalar
        flat = {"a": 1, "b": "x"}
        cloned_flat = _safe_clone(flat)
        assert cloned_flat == flat and cloned_flat is not flat
        nested = {"a": [1, 2]}
        cloned_nested = _safe_clone(nested)
        assert cloned_nested == nested and cloned_nested["a"] is not nested["a"]

    def test_explode_flat_hoisted_base_and_mutation_safety(self):
        t = ExplodeTransform({"field": "items", "include_index": True, "index_field": "idx"})
        src = [{"id": 1, "items": [{"k": "a", "nested": [1]}, {"k": "b", "nested": [2]}]}]
        out = t.apply(src)
        assert out == [
            {"id": 1, "k": "a", "nested": [1], "idx": 0},
            {"id": 1, "k": "b", "nested": [2], "idx": 1},
        ]
        # Mutating exploded output must not mutate source elements
        out[0]["nested"].append(99)
        assert src[0]["items"][0]["nested"] == [1]

    def test_explode_flat_scalars_drop_source_false(self):
        t = ExplodeTransform({"field": "tags", "drop_source": False})
        out = t.apply([{"id": 1, "tags": ["x", "y"]}, {"id": 2, "tags": "not-a-list"}])
        assert out == [
            {"id": 1, "tags": "x"},
            {"id": 1, "tags": "y"},
            {"id": 2, "tags": "not-a-list"},
        ]


@pytest.mark.skipif(not HAS_JMESPATH, reason="jmespath not installed")
class TestJmesPathWave3Parity:
    def test_flat_dotted_and_complex_expressions_parity(self):
        t = JmesPathExtractTransform(
            {
                "fields": {
                    "id": "record_id",
                    "city": "user.address.city",
                    "deep": "a.b.c.d",
                    "missing_mid": "scalar.sub",
                    "first_tag": "tags[0]",
                }
            }
        )
        records = [
            {
                "record_id": 1,
                "user": {"address": {"city": "Bengaluru"}},
                "a": {"b": {"c": {"d": 42}}},
                "scalar": 123,
                "tags": ["alpha", "beta"],
            },
            {
                "record_id": 2,
                "user": None,
                "a": {"b": {}},
                "scalar": None,
                "tags": [],
            },
        ]
        out1 = t.apply(records)
        assert t._plan is not None
        out2 = t.apply(records)
        assert out1 == out2 == [
            {"id": 1, "city": "Bengaluru", "deep": 42, "missing_mid": None, "first_tag": "alpha"},
            {"id": 2, "city": None, "deep": None, "missing_mid": None, "first_tag": None},
        ]

    def test_all_flat_fast_path(self):
        t = JmesPathExtractTransform({"fields": {"x": "a", "y": "b"}})
        out = t.apply([{"a": 1, "b": 2, "c": 3}, {"a": 4}])
        assert t._flat_pairs is not None
        assert out == [{"x": 1, "y": 2}, {"x": 4, "y": None}]


class TestJsonFlattenWave3Parity:
    def test_flatten_into_and_inline_drop_paths_parity(self):
        t = JsonFlattenTransform(
            {
                "separator": ".",
                "drop_paths": ["meta.secret", "stats.*.debug"],
            }
        )
        records = [
            {
                "id": 1,
                "meta": {"secret": "hide", "public": "ok"},
                "stats": {"cpu": {"debug": 1, "pct": 55}, "mem": {"debug": 2, "pct": 70}},
                "empty": {},
            }
        ]
        out = t.apply(records)
        assert out == [
            {
                "id": 1,
                "meta.public": "ok",
                "stats.cpu.pct": 55,
                "stats.mem.pct": 70,
                "empty": {},
            }
        ]

    def test_multi_stage_explode_and_choice_unwrap_mutation_safety(self):
        t = JsonFlattenTransform(
            {
                "explode_paths": ["events"],
                "choice_unwrap": {"paths": ["status"], "mode": "both"},
            }
        )
        src = [
            {
                "id": 1,
                "status": {"type": "code", "value": 200},
                "events": [{"name": "e1"}, {"name": "e2"}],
            }
        ]
        out = t.apply(src)
        assert out == [
            {"id": 1, "status_type": "code", "status": 200, "name": "e1"},
            {"id": 1, "status_type": "code", "status": 200, "name": "e2"},
        ]
        assert src[0]["status"] == {"type": "code", "value": 200}


class TestTimestampNormalizeWave3Parity:
    @pytest.mark.parametrize("out_fmt", ["epoch_s", "epoch_ms", "epoch_us", "epoch_ns"])
    def test_numeric_epoch_arithmetic_matches_datetime_conversion(self, out_fmt):
        t = TimestampNormalizeTransform({"fields": ["ts"], "output_format": out_fmt})
        samples = [
            1_700_000_000,
            1_700_000_000.25,
            1_700_000_000_123,
            1_700_000_000_123_456,
        ]
        records = [{"ts": s} for s in samples]
        out = t.apply(records)
        for s, rec in zip(samples, out):
            secs = s if abs(s) <= 9_999_999_999 else (
                s / 1_000 if abs(s) <= 9_999_999_999_999 else s / 1_000_000
            )
            dt = datetime.fromtimestamp(secs, tz=UTC)
            if out_fmt == "epoch_s":
                assert rec["ts"] == pytest.approx(dt.timestamp())
            elif out_fmt == "epoch_ms":
                assert rec["ts"] == int(dt.timestamp() * 1_000)
            elif out_fmt == "epoch_us":
                assert rec["ts"] == int(dt.timestamp() * 1_000_000)
            else:
                assert rec["ts"] == int(dt.timestamp() * 1_000_000_000)

    def test_batch_memoization_cap_and_correctness(self):
        t = TimestampNormalizeTransform({"fields": ["ts"], "output_format": "iso"})
        # Exceed 4096 distinct values + include repeats
        records = [{"ts": f"2026-01-01T{h:02d}:{m:02d}:{s:02d}Z"} for h in range(2) for m in range(40) for s in range(60)]
        # 4800 distinct + repeat of first
        records.append({"ts": "2026-01-01T00:00:00Z"})
        out = t.apply(records)
        assert len(out) == 4801
        assert out[0]["ts"] == "2026-01-01T00:00:00.000Z"
        assert out[-1]["ts"] == "2026-01-01T00:00:00.000Z"
        assert out[4799]["ts"] == "2026-01-01T01:39:59.000Z"


class TestSelectFromListWave3Parity:
    def test_single_key_multi_key_and_first_item_parity(self):
        t = SelectFromListTransform(
            {
                "field": "entries",
                "select": [
                    {"match": {"type": "imsi"}, "output": {"val": "imsi"}},
                    {"match": {"type": "ip", "ver": 4}, "output": {"nested.addr": "ipv4"}},
                    {"first_item": True, "output": {"type": "first_type"}},
                ],
            }
        )
        records = [
            {
                "id": 1,
                "entries": [
                    {"type": "imsi", "val": "310150123456789"},
                    {"type": "ip", "ver": 6, "nested": {"addr": "::1"}},
                    {"type": "ip", "ver": 4, "nested": {"addr": "10.0.0.1"}},
                ],
            },
            {"id": 2, "entries": []},
        ]
        out = t.apply(records)
        assert out == [
            {
                "id": 1,
                "entries": records[0]["entries"],
                "imsi": "310150123456789",
                "ipv4": "10.0.0.1",
                "first_type": "imsi",
            },
            {"id": 2, "entries": [], "imsi": None, "ipv4": None, "first_type": None},
        ]


class TestMaskWave3Parity:
    def test_all_modes_and_hash_memoization(self):
        redact = MaskTransform({"fields": ["a", "b"], "mode": "redact", "placeholder": "XXX"})
        assert redact.apply([{"a": 123, "b": None, "c": "keep"}]) == [
            {"a": "XXX", "b": "XXX", "c": "keep"}
        ]

        h = MaskTransform({"fields": ["msisdn"], "mode": "hash"})
        # Exercise repeated values + exceeding 4096 cap
        recs = [{"msisdn": f"u{i % 4200}"} for i in range(4300)]
        out = h.apply(recs)
        assert out[0]["msisdn"] == hashlib.sha256(b"u0").hexdigest()
        assert out[4200]["msisdn"] == out[0]["msisdn"]
        assert out[4199]["msisdn"] == hashlib.sha256(b"u4199").hexdigest()

        partial = MaskTransform(
            {"fields": ["s"], "mode": "partial", "visible_start": 2, "visible_end": 2, "placeholder": "**"}
        )
        assert partial.apply([{"s": "123456"}, {"s": "1234"}]) == [
            {"s": "12**56"},
            {"s": "**"},
        ]


class TestMeltWave3Parity:
    def test_all_filter_branches_and_label_fields(self):
        base_rec = {
            "host": "r1",
            "_labels": {"if": "eth0"},
            "_m": {"in": 10, "out": 20, "err": 1},
        }
        # No filter
        out_all = MeltTransform({"value_field": "_m", "label_fields": ["_labels"]}).apply([base_rec])
        assert out_all == [
            {"host": "r1", "if": "eth0", "metric_name": "in", "metric_value": 10},
            {"host": "r1", "if": "eth0", "metric_name": "out", "metric_value": 20},
            {"host": "r1", "if": "eth0", "metric_name": "err", "metric_value": 1},
        ]
        # include_only
        out_inc = MeltTransform({"value_field": "_m", "include_only": ["in", "err"]}).apply([base_rec])
        assert [r["metric_name"] for r in out_inc] == ["in", "err"]
        # exclude
        out_exc = MeltTransform({"value_field": "_m", "exclude": ["err"]}).apply([base_rec])
        assert [r["metric_name"] for r in out_exc] == ["in", "out"]
        # both
        out_both = MeltTransform(
            {"value_field": "_m", "include_only": ["in", "err"], "exclude": ["err"]}
        ).apply([base_rec])
        assert [r["metric_name"] for r in out_both] == ["in"]


# ── 2. Serializers & Streaming parse_chunks() Parity ───────────────────────


class TestCsvSerializerWave3:
    @pytest.mark.parametrize("chunk_size", [1, 2, 3, 10, 0])
    def test_parse_chunks_parity_with_header_and_bom(self, chunk_size):
        s = CsvSerializer({"has_header": True})
        data = b"\xef\xbb\xbfa,b,c\n1,2,3\n4,5\n6,7,8,9\n\n10,11,12\n"
        expected = s.parse(data)
        chunks = list(s.parse_chunks(data, chunk_size))
        flattened = [row for chunk in chunks for row in chunk]
        assert flattened == expected
        if chunk_size > 0:
            assert all(0 < len(c) <= chunk_size for c in chunks)

    def test_parse_chunks_no_header_and_empty(self):
        s = CsvSerializer({"has_header": False})
        data = b"1,2\n3,4\n5,6\n"
        chunks = list(s.parse_chunks(data, 2))
        assert [len(c) for c in chunks] == [2, 1]
        assert [r for c in chunks for r in c] == s.parse(data)
        assert list(s.parse_chunks(b"", 2)) == []

    def test_serialize_uniform_heterogeneous_and_single_column(self):
        s = CsvSerializer({"has_header": True})
        # Uniform keys (itemgetter fast path)
        uniform = [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]
        assert s.parse(s.serialize(uniform)) == [{"a": "1", "b": "x"}, {"a": "2", "b": "y"}]
        # Heterogeneous keys (fallback)
        hetero = [{"a": 1, "b": "x"}, {"a": 2}]
        assert s.parse(s.serialize(hetero)) == [{"a": "1", "b": "x"}, {"a": "2", "b": ""}]
        # Single column
        single = [{"only": "v1"}, {"only": "v2"}]
        assert s.parse(s.serialize(single)) == single


class TestNdjsonSerializerWave3:
    @pytest.mark.parametrize("chunk_size", [1, 2, 3, 10, 0])
    def test_parse_chunks_parity_orjson(self, chunk_size):
        s = NdjsonSerializer({})
        data = b'{"a": 1}\r\n\n{"a": 2}\n[{"a": 3}, {"a": 4}]\n42\n{"a": 5}'
        expected = s.parse(data)
        chunks = list(s.parse_chunks(data, chunk_size))
        assert [r for c in chunks for r in c] == expected
        if chunk_size > 0:
            assert all(0 < len(c) <= chunk_size for c in chunks)

    def test_parse_chunks_parity_stdlib_fallback(self, monkeypatch):
        monkeypatch.setattr("tram.serializers.ndjson_serializer._orjson", None)
        s = NdjsonSerializer({})
        data = b'{"a": 1}\n{"a": 2}\n{"a": 3}\n'
        chunks = list(s.parse_chunks(data, 2))
        assert chunks == [[{"a": 1}, {"a": 2}], [{"a": 3}]]

    def test_parse_chunks_strict_raises(self):
        s = NdjsonSerializer({"strict": True})
        with pytest.raises(SerializerError, match="strict mode"):
            list(s.parse_chunks(b"[1, 2]\n", 1))


class TestParquetSerializerWave3:
    def test_parse_chunks_uses_iter_batches(self, monkeypatch):
        batch1 = MagicMock()
        batch1.to_pylist.return_value = [{"id": 1}, {"id": 2}]
        batch2 = MagicMock()
        batch2.to_pylist.return_value = [{"id": 3}]

        fake_pf = MagicMock()
        fake_pf.iter_batches.return_value = iter([batch1, batch2])

        fake_pq = types.ModuleType("pyarrow.parquet")
        fake_pq.ParquetFile = MagicMock(return_value=fake_pf)
        fake_pa = types.ModuleType("pyarrow")
        fake_pa.parquet = fake_pq

        monkeypatch.setitem(sys.modules, "pyarrow", fake_pa)
        monkeypatch.setitem(sys.modules, "pyarrow.parquet", fake_pq)

        s = ParquetSerializer({})
        chunks = list(s.parse_chunks(b"PAR1fake", 2))
        assert chunks == [[{"id": 1}, {"id": 2}], [{"id": 3}]]
        fake_pf.iter_batches.assert_called_once_with(batch_size=2)


# ── 3. XML & PM-XML Serialization + XXE / Billion-Laughs Safety ────────────


_XXE_PAYLOAD = b"""<?xml version="1.0"?>
<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<records><record><data>&xxe;</data></record></records>"""

_BILLION_LAUGHS_PAYLOAD = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
 <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<records><record><data>&lol3;</data></record></records>"""

_PM_XXE_PAYLOAD = b"""<?xml version="1.0"?>
<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
<measData><measInfo measInfoId="1"><measValue measObjLdn="a"><r p="1">&xxe;</r></measValue></measInfo></measData>"""

_PM_BILLION_LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY lol "lol">
 <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
]>
<measData><measInfo measInfoId="1"><measValue measObjLdn="a"><r p="1">&lol2;</r></measValue></measInfo></measData>"""


class TestXmlAndPmXmlWave3:
    def test_xml_serialize_escaping_roundtrip_and_invalid_tag(self):
        s = XmlSerializer({})
        records = [
            {"name": "A & B <tag>", "count": 42, "ratio": 3.5, "empty": None},
            {"name": "plain", "count": 0, "ratio": 1.0, "empty": ""},
        ]
        raw = s.serialize(records)
        assert raw.startswith(b"<?xml version='1.0' encoding='utf-8'?>")
        parsed = s.parse(raw)
        assert parsed == [
            {"name": "A & B <tag>", "count": "42", "ratio": "3.5", "empty": ""},
            {"name": "plain", "count": "0", "ratio": "1.0", "empty": ""},
        ]

        # Empty records serialize cleanly
        assert b"<records/>" in s.serialize([])

        # Invalid XML tag raises SerializerError
        with pytest.raises(SerializerError, match="XML serialize error"):
            s.serialize([{"bad tag <x>": "1"}])

    def test_xml_xxe_and_billion_laughs_blocked(self):
        s = XmlSerializer({})
        with pytest.raises(SerializerError):
            s.parse(_XXE_PAYLOAD)
        with pytest.raises(SerializerError):
            s.parse(_BILLION_LAUGHS_PAYLOAD)

    def test_pm_xml_serialize_escaping_and_xxe_blocked(self):
        s = PmXmlSerializer({})
        records = [
            {
                "meas_info_id": 'PM_"1"&<x>',
                "meas_obj_ldn": "Node=A&B",
                "end_time": "2026-12-09T00:00:00Z",
                "managed_element": "ME=1",
                "ifIn": 100.5,
                "status": "OK & <good>",
                "none_val": None,
            }
        ]
        raw = s.serialize(records)
        assert raw.startswith(b"<?xml version='1.0' encoding='utf-8'?>")
        # Must parse back as valid XML via defusedxml without error
        import defusedxml.ElementTree as ET

        root = ET.fromstring(raw)
        assert root.tag == "measData"
        mi = root[0]
        assert mi.attrib["measInfoId"] == 'PM_"1"&<x>'
        mv = mi[0]
        assert mv.attrib["measObjLdn"] == "Node=A&B"
        texts = [r.text or "" for r in mv]
        assert texts == ["100.5", "OK & <good>", ""]

        # XXE and billion laughs must be rejected
        with pytest.raises(SerializerError):
            s.parse(_PM_XXE_PAYLOAD)
        with pytest.raises(SerializerError):
            s.parse(_PM_BILLION_LAUGHS)
