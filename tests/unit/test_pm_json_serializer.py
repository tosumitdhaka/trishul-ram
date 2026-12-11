"""Unit tests for PmJsonSerializer (3GPP TS 28.550 JSON PM / measDataCollection format)."""

from __future__ import annotations

import json

import pytest

from tram.core.exceptions import SerializerError
from tram.models.pipeline import PmJsonSerializerConfig
from tram.registry.registry import get_serializer
from tram.serializers.pm_json_serializer import PmJsonSerializer
from tram.serializers.pm_xml_serializer import PmXmlSerializer

_BASIC_JSON = json.dumps({
    "measDataCollection": {
        "granularityPeriod": 900,
        "measuredEntityDn": "SubNetwork=ONRM_ROOT_MO,MeContext=gNB1",
        "endTime": "2026-12-11T10:15:00Z",
        "measInfoList": [
            {
                "measInfoId": {"sMeasInfoId": "PM_NR_CELL"},
                "measTypes": {"sMeasTypesList": ["DRB.UEThpDl", "DRB.UEThpUl"]},
                "measValuesList": [
                    {
                        "measObjInstId": "ManagedElement=1,GNBDUFunction=1,NRCellDU=1",
                        "measResults": [
                            {"p": 1, "sValue": "123.5"},
                            {"p": 2, "sValue": "45.25"},
                        ],
                    },
                    {
                        "measObjInstId": "ManagedElement=1,GNBDUFunction=1,NRCellDU=2",
                        "measResults": [
                            {"p": 1, "sValue": "200"},
                            {"p": 2, "sValue": "80"},
                        ],
                    },
                ],
            }
        ],
    }
}).encode("utf-8")


class TestPmJsonSerializerParse:
    def test_registered_in_registry_and_model(self):
        cls = get_serializer("pm_json")
        assert cls is PmJsonSerializer
        cfg = PmJsonSerializerConfig(type="pm_json")
        assert cfg.encoding == "utf-8"
        assert cfg.add_managed_element is True
        assert cfg.add_duration is False
        assert cfg.numeric_values is True

    def test_parse_basic_ts28550(self):
        s = PmJsonSerializer({})
        records = s.parse(_BASIC_JSON)
        assert len(records) == 2
        assert records[0] == {
            "end_time": "2026-12-11T10:15:00Z",
            "meas_info_id": "PM_NR_CELL",
            "managed_element": "SubNetwork=ONRM_ROOT_MO,MeContext=gNB1",
            "meas_obj_ldn": "ManagedElement=1,GNBDUFunction=1,NRCellDU=1",
            "DRB.UEThpDl": 123.5,
            "DRB.UEThpUl": 45.25,
        }
        assert records[1]["meas_obj_ldn"] == "ManagedElement=1,GNBDUFunction=1,NRCellDU=2"
        assert records[1]["DRB.UEThpDl"] == 200.0
        assert records[1]["DRB.UEThpUl"] == 80.0

    def test_parse_options_duration_managed_element_numeric(self):
        s = PmJsonSerializer({
            "add_managed_element": False,
            "add_duration": True,
            "numeric_values": False,
        })
        records = s.parse(_BASIC_JSON)
        assert "managed_element" not in records[0]
        assert records[0]["duration"] == "PT900S"
        assert records[0]["DRB.UEThpDl"] == "123.5"

    def test_parse_compact_smeasresultslist_and_perf3gpp_wrapper(self):
        doc = {
            "perf3gppFields": {
                "measDataCollection": {
                    "measuredEntityUserName": "gNB-West",
                    "measInfoList": [
                        {
                            "measInfoId": "PM_COMPACT",
                            "granPeriod": {
                                "endTime": "2026-12-11T11:00:00Z",
                                "duration": "PT15M",
                            },
                            "sMeasTypesList": ["rxBytes", "status"],
                            "measValuesList": [
                                {
                                    "measObjInstId": "Cell=1",
                                    "sMeasResultsList": ["1024", "ACTIVE"],
                                }
                            ],
                        }
                    ],
                }
            }
        }
        s = PmJsonSerializer({"add_duration": True})
        records = s.parse(json.dumps(doc).encode("utf-8"))
        assert len(records) == 1
        assert records[0]["managed_element"] == "gNB-West"
        assert records[0]["meas_info_id"] == "PM_COMPACT"
        assert records[0]["end_time"] == "2026-12-11T11:00:00Z"
        assert records[0]["duration"] == "PT15M"
        assert records[0]["rxBytes"] == 1024.0
        assert records[0]["status"] == "ACTIVE"

    def test_parse_unknown_p_fallback(self):
        doc = {
            "measDataCollection": {
                "measInfoList": [
                    {
                        "measInfoId": {"sMeasInfoId": "PM_X"},
                        "measValuesList": [
                            {
                                "measObjInstId": "obj=1",
                                "measResults": [{"p": 7, "iValue": 42}],
                            }
                        ],
                    }
                ]
            }
        }
        records = PmJsonSerializer({}).parse(json.dumps(doc).encode("utf-8"))
        assert records[0]["counter_7"] == 42.0

    def test_parse_invalid_json_raises_serializer_error(self):
        s = PmJsonSerializer({})
        with pytest.raises(SerializerError, match="JSON parse error"):
            s.parse(b"{not-valid-json")

    def test_parse_missing_collection_raises_serializer_error(self):
        s = PmJsonSerializer({})
        with pytest.raises(SerializerError, match="measDataCollection"):
            s.parse(b'{"foo": "bar"}')


class TestPmJsonSerializerSerializeAndInterop:
    def test_serialize_empty_records(self):
        s = PmJsonSerializer({})
        raw = s.serialize([])
        parsed = json.loads(raw.decode("utf-8"))
        assert parsed == {"measDataCollection": {"measInfoList": []}}
        assert s.parse(raw) == []

    def test_round_trip(self):
        s = PmJsonSerializer({"add_duration": True})
        original = s.parse(_BASIC_JSON)
        encoded = s.serialize(original)
        round_tripped = s.parse(encoded)
        assert round_tripped == original

    def test_pm_xml_to_pm_json_interop(self):
        xml = b"""<?xml version="1.0" encoding="utf-8"?>
<measData>
  <managedElement localDn="SubNetwork=ONRM_ROOT_MO,MeContext=NodeB1"/>
  <measInfo measInfoId="PM_IF">
    <granPeriod endTime="2026-12-11T10:15:00Z" duration="PT15M"/>
    <measType p="1">ifInOctets</measType>
    <measType p="2">ifOutOctets</measType>
    <measValue measObjLdn="ManagedElement=1,ENodeBFunction=1">
      <r p="1">1000</r>
      <r p="2">2000</r>
    </measValue>
  </measInfo>
</measData>
"""
        xml_records = PmXmlSerializer({"add_duration": True}).parse(xml)
        pm_json = PmJsonSerializer({"add_duration": True})
        json_bytes = pm_json.serialize(xml_records)
        json_records = pm_json.parse(json_bytes)
        assert json_records == xml_records


    def test_serialize_explicit_none_metadata_does_not_emit_literal_none(self):
        s = PmJsonSerializer({"add_duration": True})
        raw = s.serialize([
            {
                "managed_element": None,
                "meas_info_id": None,
                "end_time": None,
                "duration": None,
                "meas_obj_ldn": None,
                "rx": 12.0,
            }
        ])
        doc = json.loads(raw.decode("utf-8"))
        coll = doc["measDataCollection"]
        assert "measuredEntityDn" not in coll
        info = coll["measInfoList"][0]
        assert info["measInfoId"] == {"sMeasInfoId": ""}
        assert "granPeriod" not in info
        assert info["measValuesList"][0]["measObjInstId"] == ""
        assert '"None"' not in raw.decode("utf-8")
