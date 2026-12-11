"""Regression tests for Phase 5 Group D: Serializer parse_chunks, shallow context & framing (P14, P20, Q9)."""

from __future__ import annotations

import json
import struct
import sys
import types

import pytest

from tram.core.exceptions import SerializerError
from tram.serializers.asn1_serializer import _emit_split_record
from tram.serializers.pm_json_serializer import PmJsonSerializer
from tram.serializers.pm_xml_serializer import PmXmlSerializer
from tram.serializers.protobuf_serializer import ProtobufSerializer

SAMPLE_PM_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<measCollecFile xmlns="http://www.3gpp.org/ftp/specs/archive/32_series/32.435#measCollec">
  <measData>
    <managedElement localDn="SubNetwork=1,MeContext=ENODEB-1"/>
    <measInfo measInfoId="MI-1">
      <granPeriod duration="PT900S" endTime="2026-01-01T00:15:00Z"/>
      <measType p="1">pmRrcConnEstabAtt</measType>
      <measType p="2">pmRrcConnEstabSucc</measType>
      <measValue measObjLdn="Cell=1"><r p="1">100</r><r p="2">98</r></measValue>
      <measValue measObjLdn="Cell=2"><r p="1">200</r><r p="2">195</r></measValue>
      <measValue measObjLdn="Cell=3"><r p="1">300</r><r p="2">299</r></measValue>
    </measInfo>
    <measInfo measInfoId="MI-2">
      <granPeriod duration="PT900S" endTime="2026-01-01T00:30:00Z"/>
      <measType p="1">pmPrbUtil</measType>
      <measValue measObjLdn="Cell=1"><r p="1">42.5</r></measValue>
      <measValue measObjLdn="Cell=2"><r p="1">55.0</r></measValue>
    </measInfo>
  </measData>
</measCollecFile>
"""


class TestPmXmlParseChunksP14:
    def test_parse_chunks_matches_parse_exactly(self):
        ser = PmXmlSerializer({"add_duration": True})
        expected = ser.parse(SAMPLE_PM_XML)
        assert len(expected) == 5

        chunks = list(ser.parse_chunks(SAMPLE_PM_XML, record_chunk_size=2))
        assert [len(c) for c in chunks] == [2, 2, 1]
        flattened = [rec for chunk in chunks for rec in chunk]
        assert flattened == expected

    def test_parse_chunks_handles_truncated_xml(self):
        truncated = b"<measData><measInfo measInfoId='M1'><measType p='1'>c1</measType><measValue measObjLdn='L1'><r p='1'>7</r>"
        ser = PmXmlSerializer({})
        chunks = list(ser.parse_chunks(truncated, record_chunk_size=1))
        assert chunks == [ser.parse(truncated)]


class TestPmJsonParseChunksP14:
    def test_parse_chunks_matches_parse_and_orjson_serialize_roundtrip(self):
        doc = {
            "measDataCollection": {
                "measuredEntityDn": "MeContext=GNodeB-9",
                "measInfoList": [
                    {
                        "measInfoId": {"sMeasInfoId": "NR-1"},
                        "granPeriod": {"endTime": "2026-01-01T01:00:00Z", "duration": "PT300S"},
                        "measTypes": {"sMeasTypesList": ["c_a", "c_b"]},
                        "measValuesList": [
                            {"measObjInstId": f"Cell={i}", "measResults": [{"p": 1, "sValue": str(i)}, {"p": 2, "sValue": str(i * 10)}]}
                            for i in range(1, 6)
                        ],
                    }
                ],
            }
        }
        raw = json.dumps(doc).encode("utf-8")
        ser = PmJsonSerializer({"add_duration": True, "indent": 2})

        expected = ser.parse(raw)
        chunks = list(ser.parse_chunks(raw, record_chunk_size=2))
        assert [len(c) for c in chunks] == [2, 2, 1]
        assert [r for c in chunks for r in c] == expected

        encoded = ser.serialize(expected)
        assert ser.parse(encoded) == expected


class TestAsn1ShallowScalarContextP20:
    def test_scalar_context_skips_deepcopy_while_nested_context_uses_deepcopy(self, monkeypatch):
        import tram.serializers.asn1_serializer as mod

        deepcopy_calls = 0
        real_deepcopy = mod.deepcopy

        def counting_deepcopy(obj, memo=None):
            nonlocal deepcopy_calls
            deepcopy_calls += 1
            return real_deepcopy(obj, memo)

        monkeypatch.setattr(mod, "deepcopy", counting_deepcopy)

        r1 = _emit_split_record({"id": 1}, {"vendor": "Nokia", "ver": 2})
        r2 = _emit_split_record({"id": 2}, {"vendor": "Nokia", "ver": 2})
        assert deepcopy_calls == 0
        assert r1 == {"vendor": "Nokia", "ver": 2, "id": 1}
        assert r2 == {"vendor": "Nokia", "ver": 2, "id": 2}

        nested_ctx = {"tags": ["a"]}
        n1 = _emit_split_record({"id": 1}, nested_ctx)
        n2 = _emit_split_record({"id": 2}, nested_ctx)
        assert deepcopy_calls == 2
        assert n1["tags"] is not n2["tags"]


class _FakeProtoMsg:
    """Minimal protobuf message double for framing and parse_chunks tests."""

    def __init__(self) -> None:
        self.payload: dict = {}

    def Clear(self) -> None:
        self.payload = {}

    def ParseFromString(self, data: bytes | memoryview) -> None:
        self.payload = json.loads(bytes(data).decode("utf-8"))

    def SerializeToString(self) -> bytes:
        return json.dumps(self.payload, sort_keys=True).encode("utf-8")


def _install_fake_protobuf(monkeypatch):
    fake_google = types.ModuleType("google")
    fake_pb = types.ModuleType("google.protobuf")
    fake_jf = types.ModuleType("google.protobuf.json_format")

    def fake_parse_dict(rec: dict, msg: _FakeProtoMsg):
        msg.payload = dict(rec)

    def fake_msg_to_dict(msg: _FakeProtoMsg, preserving_proto_field_name: bool = False):
        return dict(msg.payload)

    fake_jf.ParseDict = fake_parse_dict
    fake_jf.MessageToDict = fake_msg_to_dict
    fake_pb.json_format = fake_jf
    fake_google.protobuf = fake_pb
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.protobuf", fake_pb)
    monkeypatch.setitem(sys.modules, "google.protobuf.json_format", fake_jf)


class TestProtobufChunksAndFramingP20Q9:
    def test_parse_chunks_streams_length_delimited_frames(self, tmp_path, monkeypatch):
        _install_fake_protobuf(monkeypatch)
        schema = tmp_path / "m.proto"
        schema.write_text("syntax = 'proto3';", encoding="utf-8")

        ser = ProtobufSerializer({"schema_file": str(schema), "message_class": "Msg"})
        ser._msg_class = _FakeProtoMsg

        records = [{"id": i} for i in range(5)]
        wire = ser.serialize(records)
        chunks = list(ser.parse_chunks(wire, record_chunk_size=2))
        assert [len(c) for c in chunks] == [2, 2, 1]
        assert [r for c in chunks for r in c] == records

    def test_framing_none_serialize_emits_raw_bytes_and_roundtrips(self, tmp_path, monkeypatch):
        _install_fake_protobuf(monkeypatch)
        schema = tmp_path / "m.proto"
        schema.write_text("syntax = 'proto3';", encoding="utf-8")

        ser = ProtobufSerializer(
            {"schema_file": str(schema), "message_class": "Msg", "framing": "none"}
        )
        ser._msg_class = _FakeProtoMsg

        raw = ser.serialize([{"id": 7, "name": "alpha"}])
        expected_raw = json.dumps({"id": 7, "name": "alpha"}, sort_keys=True).encode("utf-8")
        assert raw == expected_raw
        # Must NOT have a 4-byte length prefix
        assert not raw.startswith(struct.pack(">I", len(expected_raw)))
        assert ser.parse(raw) == [{"id": 7, "name": "alpha"}]
        assert list(ser.parse_chunks(raw, record_chunk_size=2)) == [[{"id": 7, "name": "alpha"}]]

        # Empty records -> empty bytes
        assert ser.serialize([]) == b""

        # More than 1 record under framing='none' must fail loudly
        with pytest.raises(SerializerError, match="framing='none'"):
            ser.serialize([{"id": 1}, {"id": 2}])
