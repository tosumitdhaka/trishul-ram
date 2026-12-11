"""3GPP PM XML serializer (Nokia NCOM / 3GPP TS 32.432 measData format).

Parses the measData structure and produces one flat record per measValue:

    {
        "end_time":       "<granPeriod endTime>",
        "duration":       "<granPeriod duration>",
        "meas_info_id":   "<measInfo measInfoId>",
        "managed_element": "<managedElement localDn>",
        "meas_obj_ldn":   "<measValue measObjLdn>",
        "<counter_name>": "<value>",   # one field per measType
        ...
    }

Config keys:
    encoding        (str, default "utf-8")   File encoding.
    add_managed_element (bool, default True) Include managed_element field.
    add_duration    (bool, default False)    Include granPeriod duration field.
    numeric_values  (bool, default True)     Cast counter values to float where possible.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from xml.sax.saxutils import escape as _xml_escape
from xml.sax.saxutils import quoteattr as _xml_quoteattr

try:
    import defusedxml.ElementTree as _defused_et
except ImportError:  # pragma: no cover
    _defused_et = None  # type: ignore[assignment]

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer

logger = logging.getLogger(__name__)

_META_KEYS = frozenset(("end_time", "meas_info_id", "managed_element", "duration", "meas_obj_ldn"))


def _fast_quoteattr(val: object) -> str:
    s = val if type(val) is str else str(val)
    if '"' not in s and "&" not in s and "<" not in s and ">" not in s:
        return f'"{s}"'
    return _xml_quoteattr(s)


@register_serializer("pm_xml")
class PmXmlSerializer(BaseSerializer):
    """3GPP PM XML (measData) deserializer — produces one record per measValue."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.encoding: str = config.get("encoding", "utf-8")
        self.add_managed_element: bool = config.get("add_managed_element", True)
        self.add_duration: bool = config.get("add_duration", False)
        self.numeric_values: bool = config.get("numeric_values", True)
        self._is_utf8: bool = self.encoding.lower() in ("utf-8", "utf8")

    def _get_et_module(self):
        et_mod = _defused_et
        if et_mod is None:
            try:
                import defusedxml.ElementTree as et_mod  # type: ignore[no-redef]
            except ImportError as exc:
                raise SerializerError("defusedxml is required for pm_xml serializer") from exc
        return et_mod

    def _prepare_xml_bytes(self, data: bytes) -> bytes:
        """Repair truncated PM XML tails and return bytes ready for XML parsing."""
        if self._is_utf8:
            stripped = data.rstrip()
            if stripped.endswith(b"</measData>") or stripped.endswith(b"</measCollecFile>"):
                return stripped
            raw = stripped.decode(self.encoding)
        else:
            raw = data.decode(self.encoding).rstrip()
            if raw.endswith("</measData>") or raw.endswith("</measCollecFile>"):
                return raw.encode("utf-8")

        if not raw.endswith("</measData>") and not raw.endswith("</measCollecFile>"):
            open_measvalue = raw.count("<measValue") - raw.count("</measValue>")
            open_measinfo = raw.count("<measInfo") - raw.count("</measInfo>")
            open_measdata = raw.count("<measData") - raw.count("</measData>")
            raw += "</measValue>" * max(open_measvalue, 0)
            raw += "</measInfo>" * max(open_measinfo, 0)
            raw += "</measData>" * max(open_measdata, 0)
        return raw.encode("utf-8")

    def parse(self, data: bytes) -> list[dict]:
        et_mod = self._get_et_module()

        try:
            xml_bytes = self._prepare_xml_bytes(data)
            root = et_mod.fromstring(xml_bytes)
        except Exception as exc:
            raise SerializerError(f"pm_xml: XML parse error: {exc}") from exc

        # Detect namespace once from root tag so all child tag checks are exact string equality
        root_tag = root.tag
        if "}" in root_tag:
            ns = root_tag[: root_tag.index("}") + 1]
        else:
            ns = ""

        tag_meas_data = f"{ns}measData"
        tag_managed_el = f"{ns}managedElement"
        tag_meas_info = f"{ns}measInfo"
        tag_gran_period = f"{ns}granPeriod"
        tag_meas_type = f"{ns}measType"
        tag_meas_value = f"{ns}measValue"
        tag_r = f"{ns}r"

        # Locate measData — may be root directly or wrapped (e.g. measCollecFile)
        if root_tag == tag_meas_data:
            meas_data = root
        else:
            meas_data = root
            for c in root:
                if c.tag == tag_meas_data:
                    meas_data = c
                    break

        # Extract managedElement attributes
        managed_element = ""
        for child in meas_data:
            if child.tag == tag_managed_el:
                attrib = child.attrib
                managed_element = attrib.get("localDn") or attrib.get("userLabel", "")
                break

        add_managed_element = self.add_managed_element
        add_duration = self.add_duration
        numeric_values = self.numeric_values
        records: list[dict] = []
        append = records.append
        _float = float

        for child in meas_data:
            if child.tag != tag_meas_info:
                continue

            meas_info_id = child.attrib.get("measInfoId", "")
            end_time = ""
            duration = ""
            counter_map: dict[str, str] = {}
            meas_values = []
            mv_append = meas_values.append

            for el in child:
                t = el.tag
                if t == tag_meas_value:
                    mv_append(el)
                elif t == tag_meas_type:
                    p = el.attrib.get("p", "")
                    text = el.text
                    if p and text:
                        name = text.strip()
                        if name:
                            counter_map[p] = name
                elif t == tag_gran_period:
                    attrib = el.attrib
                    end_time = attrib.get("endTime", "")
                    duration = attrib.get("duration", "")

            base: dict = {
                "end_time": end_time,
                "meas_info_id": meas_info_id,
            }
            if add_managed_element:
                base["managed_element"] = managed_element
            if add_duration:
                base["duration"] = duration

            counter_get = counter_map.get
            if numeric_values:
                for el in meas_values:
                    record = dict(base)
                    record["meas_obj_ldn"] = el.attrib.get("measObjLdn", "")
                    for r_el in el:
                        if r_el.tag == tag_r:
                            p = r_el.attrib.get("p", "")
                            counter_name = counter_get(p)
                            if counter_name is None:
                                counter_name = f"counter_{p}"
                            text = r_el.text
                            if text is None:
                                record[counter_name] = ""
                            else:
                                try:
                                    record[counter_name] = _float(text)
                                except ValueError:
                                    record[counter_name] = text.strip()
                    append(record)
            else:
                for el in meas_values:
                    record = dict(base)
                    record["meas_obj_ldn"] = el.attrib.get("measObjLdn", "")
                    for r_el in el:
                        if r_el.tag == tag_r:
                            p = r_el.attrib.get("p", "")
                            counter_name = counter_get(p)
                            if counter_name is None:
                                counter_name = f"counter_{p}"
                            text = r_el.text
                            record[counter_name] = text.strip() if text else ""
                    append(record)

        logger.debug("pm_xml: parsed %d records from measData", len(records))
        return records

    def parse_chunks(self, data: bytes, record_chunk_size: int) -> Iterator[list[dict]]:
        """Stream PM XML records via iterparse with bounded memory per chunk."""
        if record_chunk_size <= 0:
            yield self.parse(data)
            return

        et_mod = self._get_et_module()
        try:
            xml_bytes = self._prepare_xml_bytes(data)
        except Exception as exc:
            raise SerializerError(f"pm_xml: XML parse error: {exc}") from exc

        add_managed_element = self.add_managed_element
        add_duration = self.add_duration
        numeric_values = self.numeric_values
        _float = float

        ns: str | None = None
        tag_managed_el = ""
        tag_meas_info = ""
        tag_gran_period = ""
        tag_meas_type = ""
        tag_meas_value = ""
        tag_r = ""

        managed_element = ""
        meas_info_id = ""
        end_time = ""
        duration = ""
        counter_map: dict[str, str] = {}
        batch: list[dict] = []

        try:
            stream = io.BytesIO(xml_bytes)
            for event, elem in et_mod.iterparse(stream, events=("start", "end")):
                tag = elem.tag
                if ns is None:
                    if "}" in tag:
                        ns = tag[: tag.index("}") + 1]
                    else:
                        ns = ""
                    tag_managed_el = f"{ns}managedElement"
                    tag_meas_info = f"{ns}measInfo"
                    tag_gran_period = f"{ns}granPeriod"
                    tag_meas_type = f"{ns}measType"
                    tag_meas_value = f"{ns}measValue"
                    tag_r = f"{ns}r"

                if event == "start":
                    if tag == tag_meas_info:
                        meas_info_id = elem.attrib.get("measInfoId", "")
                        end_time = ""
                        duration = ""
                        counter_map = {}
                    continue

                # event == "end"
                if tag == tag_managed_el:
                    if not managed_element:
                        attrib = elem.attrib
                        managed_element = attrib.get("localDn") or attrib.get("userLabel", "")
                    elem.clear()
                elif tag == tag_gran_period:
                    attrib = elem.attrib
                    end_time = attrib.get("endTime", "")
                    duration = attrib.get("duration", "")
                    elem.clear()
                elif tag == tag_meas_type:
                    p = elem.attrib.get("p", "")
                    text = elem.text
                    if p and text:
                        name = text.strip()
                        if name:
                            counter_map[p] = name
                    elem.clear()
                elif tag == tag_meas_value:
                    record: dict = {
                        "end_time": end_time,
                        "meas_info_id": meas_info_id,
                    }
                    if add_managed_element:
                        record["managed_element"] = managed_element
                    if add_duration:
                        record["duration"] = duration
                    record["meas_obj_ldn"] = elem.attrib.get("measObjLdn", "")

                    counter_get = counter_map.get
                    if numeric_values:
                        for r_el in elem:
                            if r_el.tag == tag_r:
                                p = r_el.attrib.get("p", "")
                                counter_name = counter_get(p)
                                if counter_name is None:
                                    counter_name = f"counter_{p}"
                                text = r_el.text
                                if text is None:
                                    record[counter_name] = ""
                                else:
                                    try:
                                        record[counter_name] = _float(text)
                                    except ValueError:
                                        record[counter_name] = text.strip()
                    else:
                        for r_el in elem:
                            if r_el.tag == tag_r:
                                p = r_el.attrib.get("p", "")
                                counter_name = counter_get(p)
                                if counter_name is None:
                                    counter_name = f"counter_{p}"
                                text = r_el.text
                                record[counter_name] = text.strip() if text else ""

                    elem.clear()
                    batch.append(record)
                    if len(batch) >= record_chunk_size:
                        yield batch
                        batch = []
                elif tag == tag_meas_info:
                    elem.clear()
        except SerializerError:
            raise
        except Exception as exc:
            raise SerializerError(f"pm_xml: XML parse error: {exc}") from exc

        if batch:
            yield batch

    def serialize(self, records: list[dict]) -> bytes:
        """Serialize records back to PM XML (measData format)."""
        encoding = self.encoding
        if not records:
            return f"<?xml version='1.0' encoding='{encoding}'?>\n<measData/>\n".encode(
                encoding
            )

        parts: list[str] = [f"<?xml version='1.0' encoding='{encoding}'?>\n<measData>\n"]
        append = parts.append
        meta_keys = _META_KEYS
        xml_escape = _xml_escape
        fast_quote = _fast_quoteattr

        for rec in records:
            info_attr = fast_quote(rec.get("meas_info_id", ""))
            ldn_attr = fast_quote(rec.get("meas_obj_ldn", ""))
            append(f"  <measInfo measInfoId={info_attr}>\n    <measValue measObjLdn={ldn_attr}>\n")
            for k, v in rec.items():
                if k in meta_keys:
                    continue
                if v is None:
                    append("      <r></r>\n")
                    continue
                vt = type(v)
                if vt is int or vt is float:
                    append(f"      <r>{v}</r>\n")
                else:
                    text = v if vt is str else str(v)
                    if "&" in text or "<" in text or ">" in text:
                        text = xml_escape(text)
                    append(f"      <r>{text}</r>\n")
            append("    </measValue>\n  </measInfo>\n")

        append("</measData>\n")
        return "".join(parts).encode(encoding)
