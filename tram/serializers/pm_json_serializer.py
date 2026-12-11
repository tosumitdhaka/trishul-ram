"""3GPP TS 28.550 JSON PM serializer (measDataCollection format).

Parses 3GPP TS 28.550 JSON Performance Management files and produces one flat
record per measValue entry, matching ``PmXmlSerializer``'s flat record contract:

    {
        "end_time":        "<granPeriod endTime / endTime>",
        "duration":        "<granPeriod duration / PT<granularityPeriod>S>",
        "meas_info_id":    "<measInfoId sMeasInfoId>",
        "managed_element": "<measuredEntityDn / measuredEntityUserName>",
        "meas_obj_ldn":    "<measValue measObjInstId>",
        "<counter_name>":  "<value>",   # one field per measType
        ...
    }

Config keys:
    encoding            (str, default "utf-8")  File encoding.
    add_managed_element (bool, default True)    Include managed_element field.
    add_duration        (bool, default False)   Include granPeriod duration field.
    numeric_values      (bool, default True)    Cast counter values to float where possible.
    indent              (int | None, default None) JSON indentation on serialize.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover
    _orjson = None  # type: ignore[assignment]

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer

logger = logging.getLogger(__name__)

_META_KEYS = frozenset(("end_time", "meas_info_id", "managed_element", "duration", "meas_obj_ldn"))


def _format_duration(raw: object) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, bool):
        return ""
    if isinstance(raw, (int, float)):
        return f"PT{int(raw)}S"
    return str(raw)


def _extract_meas_info_id(raw: object) -> str:
    if isinstance(raw, dict):
        val = raw.get("sMeasInfoId")
        if val is None:
            val = raw.get("iMeasInfoId")
        return "" if val is None else str(val)
    if raw is None:
        return ""
    return str(raw)


def _extract_meas_types(meas_info: dict) -> dict[int, str]:
    """Return 1-based position -> counter name mapping from measTypes / sMeasTypesList."""
    raw = meas_info.get("measTypes")
    if raw is None:
        raw = meas_info.get("sMeasTypesList") or meas_info.get("iMeasTypesList")
    if raw is None:
        return {}

    if isinstance(raw, dict):
        names = raw.get("sMeasTypesList")
        if names is None:
            names = raw.get("iMeasTypesList")
        if isinstance(names, list):
            return {idx: str(name).strip() for idx, name in enumerate(names, start=1) if str(name).strip()}
        return {}

    if isinstance(raw, list):
        counter_map: dict[int, str] = {}
        for idx, item in enumerate(raw, start=1):
            if isinstance(item, dict):
                p = item.get("p", idx)
                name = item.get("sMeasType") or item.get("name") or item.get("value") or ""
                try:
                    p_int = int(p)
                except (TypeError, ValueError):
                    p_int = idx
                if str(name).strip():
                    counter_map[p_int] = str(name).strip()
            else:
                name = str(item).strip()
                if name:
                    counter_map[idx] = name
        return counter_map

    return {}


def _cast_value(val: object, numeric_values: bool) -> object:
    if val is None:
        return ""
    if numeric_values:
        if isinstance(val, bool):
            return str(val)
        if isinstance(val, (int, float)):
            return float(val)
        text = str(val).strip()
        try:
            return float(text)
        except ValueError:
            return text
    if isinstance(val, str):
        return val.strip()
    return str(val)


@register_serializer("pm_json")
class PmJsonSerializer(BaseSerializer):
    """3GPP TS 28.550 JSON PM (measDataCollection) serializer & deserializer."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.encoding: str = config.get("encoding", "utf-8")
        self.add_managed_element: bool = config.get("add_managed_element", True)
        self.add_duration: bool = config.get("add_duration", False)
        self.numeric_values: bool = config.get("numeric_values", True)
        self.indent: int | None = config.get("indent")
        self._is_utf8: bool = self.encoding.lower() in ("utf-8", "utf8")

    def _loads_payload(self, data: bytes) -> object:
        if self._is_utf8 and _orjson is not None:
            return _orjson.loads(data)
        return json.loads(data.decode(self.encoding))

    def _dumps_payload(self, doc: dict) -> bytes:
        if self._is_utf8 and _orjson is not None:
            if self.indent is None:
                return _orjson.dumps(doc)
            if self.indent == 2:
                return _orjson.dumps(doc, option=_orjson.OPT_INDENT_2)
        return json.dumps(doc, indent=self.indent).encode(self.encoding)

    def _iter_records(self, data: bytes) -> Iterator[dict]:
        try:
            payload = self._loads_payload(data)
        except Exception as exc:
            raise SerializerError(f"pm_json: JSON parse error: {exc}") from exc

        if not isinstance(payload, dict):
            raise SerializerError("pm_json: expected a JSON object at top level")

        # Locate measDataCollection (top-level, wrapped in perf3gppFields, or bare)
        collection = payload.get("measDataCollection")
        if collection is None and isinstance(payload.get("perf3gppFields"), dict):
            collection = payload["perf3gppFields"].get("measDataCollection")
        if collection is None:
            if "measInfoList" in payload:
                collection = payload
            else:
                raise SerializerError("pm_json: missing 'measDataCollection' object")
        if not isinstance(collection, dict):
            raise SerializerError("pm_json: 'measDataCollection' must be a JSON object")

        managed_element = (
            collection.get("measuredEntityDn")
            or collection.get("measuredEntityUserName")
            or ""
        )
        default_end_time = (
            collection.get("endTime")
            or collection.get("collectionEndTime")
            or ""
        )
        default_duration = _format_duration(collection.get("granularityPeriod"))

        meas_info_list = collection.get("measInfoList") or []
        if not isinstance(meas_info_list, list):
            raise SerializerError("pm_json: 'measInfoList' must be a JSON list")

        add_managed_element = self.add_managed_element
        add_duration = self.add_duration
        numeric_values = self.numeric_values

        for meas_info in meas_info_list:
            if not isinstance(meas_info, dict):
                continue

            meas_info_id = _extract_meas_info_id(meas_info.get("measInfoId"))
            gran_period = meas_info.get("granPeriod") if isinstance(meas_info.get("granPeriod"), dict) else {}
            end_time = (
                gran_period.get("endTime")
                or meas_info.get("endTime")
                or default_end_time
            )
            duration = (
                _format_duration(gran_period.get("duration"))
                or _format_duration(meas_info.get("granularityPeriod"))
                or default_duration
            )

            counter_map = _extract_meas_types(meas_info)
            meas_values_list = meas_info.get("measValuesList") or []
            if not isinstance(meas_values_list, list):
                continue

            base: dict = {
                "end_time": str(end_time) if end_time is not None else "",
                "meas_info_id": meas_info_id,
            }
            if add_managed_element:
                base["managed_element"] = str(managed_element)
            if add_duration:
                base["duration"] = duration

            for mv in meas_values_list:
                if not isinstance(mv, dict):
                    continue
                record = dict(base)
                ldn = mv.get("measObjInstId")
                if ldn is None:
                    ldn = mv.get("measObjLdn", "")
                record["meas_obj_ldn"] = "" if ldn is None else str(ldn)

                # Standard TS 28.550 measResults: list of {"p": 1, "sValue": "..."}
                meas_results = mv.get("measResults")
                if isinstance(meas_results, list):
                    for idx, item in enumerate(meas_results, start=1):
                        if isinstance(item, dict):
                            p_raw = item.get("p", idx)
                            try:
                                p = int(p_raw)
                            except (TypeError, ValueError):
                                p = idx
                            counter_name = counter_map.get(p, f"counter_{p}")
                            if "sValue" in item:
                                raw_val = item["sValue"]
                            elif "iValue" in item:
                                raw_val = item["iValue"]
                            elif "rValue" in item:
                                raw_val = item["rValue"]
                            elif "value" in item:
                                raw_val = item["value"]
                            else:
                                raw_val = ""
                            record[counter_name] = _cast_value(raw_val, numeric_values)
                        else:
                            counter_name = counter_map.get(idx, f"counter_{idx}")
                            record[counter_name] = _cast_value(item, numeric_values)
                else:
                    # Alternative TS 28.550 compact positional list: sMeasResultsList / iMeasResultsList
                    positional = mv.get("sMeasResultsList")
                    if positional is None:
                        positional = mv.get("iMeasResultsList")
                    if isinstance(positional, list):
                        for idx, raw_val in enumerate(positional, start=1):
                            counter_name = counter_map.get(idx, f"counter_{idx}")
                            record[counter_name] = _cast_value(raw_val, numeric_values)

                yield record

    def parse(self, data: bytes) -> list[dict]:
        records = list(self._iter_records(data))
        logger.debug("pm_json: parsed %d records from measDataCollection", len(records))
        return records

    def parse_chunks(self, data: bytes, record_chunk_size: int) -> Iterator[list[dict]]:
        """Yield flat PM JSON records in bounded chunks without full-list materialization."""
        if record_chunk_size <= 0:
            yield self.parse(data)
            return

        batch: list[dict] = []
        for record in self._iter_records(data):
            batch.append(record)
            if len(batch) >= record_chunk_size:
                yield batch
                batch = []
        if batch:
            yield batch

    def serialize(self, records: list[dict]) -> bytes:
        """Serialize flat PM records to 3GPP TS 28.550 JSON (measDataCollection)."""
        if not records:
            empty_doc = {"measDataCollection": {"measInfoList": []}}
            return self._dumps_payload(empty_doc)

        managed_element = ""
        for rec in records:
            me = rec.get("managed_element")
            if me:
                managed_element = str(me)
                break

        def _str_or_empty(val: object) -> str:
            return "" if val is None else str(val)

        # Group records by (meas_info_id, end_time, duration) while preserving order
        grouped: dict[tuple[str, str, str], list[dict]] = {}
        for rec in records:
            key = (
                _str_or_empty(rec.get("meas_info_id")),
                _str_or_empty(rec.get("end_time")),
                _str_or_empty(rec.get("duration")),
            )
            grouped.setdefault(key, []).append(rec)

        meas_info_list: list[dict] = []
        for (meas_info_id, end_time, duration), group_recs in grouped.items():
            # Collect ordered unique counter names across records in this measInfo group
            counter_names: list[str] = []
            seen_counters: set[str] = set()
            for rec in group_recs:
                for k in rec:
                    if k not in _META_KEYS and k not in seen_counters:
                        seen_counters.add(k)
                        counter_names.append(k)

            counter_index = {name: idx for idx, name in enumerate(counter_names, start=1)}

            meas_values_list: list[dict] = []
            for rec in group_recs:
                results_list: list[dict] = []
                for name in counter_names:
                    if name not in rec:
                        continue
                    val = rec[name]
                    s_val = "" if val is None else str(val)
                    results_list.append({"p": counter_index[name], "sValue": s_val})
                meas_values_list.append({
                    "measObjInstId": _str_or_empty(rec.get("meas_obj_ldn")),
                    "measResults": results_list,
                })

            meas_info_entry: dict = {
                "measInfoId": {"sMeasInfoId": meas_info_id},
                "measTypes": {"sMeasTypesList": counter_names},
                "measValuesList": meas_values_list,
            }
            if end_time or duration:
                gran_period: dict = {}
                if end_time:
                    gran_period["endTime"] = end_time
                if duration:
                    gran_period["duration"] = duration
                meas_info_entry["granPeriod"] = gran_period

            meas_info_list.append(meas_info_entry)

        collection: dict = {}
        if managed_element:
            collection["measuredEntityDn"] = managed_element
        collection["measInfoList"] = meas_info_list

        doc = {"measDataCollection": collection}
        return self._dumps_payload(doc)
