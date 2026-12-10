"""XML serializer — defusedxml for safe parsing, direct chunked emission for output."""

from __future__ import annotations

import re
from xml.sax.saxutils import escape as _xml_escape

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer

_XML_TAG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:-]*$")


def _validate_tag(tag: str) -> str:
    if not _XML_TAG_RE.match(tag):
        raise ValueError(f"Invalid XML tag name: {tag!r}")
    return tag


@register_serializer("xml")
class XmlSerializer(BaseSerializer):
    """Serialize/deserialize XML data.

    Parsing uses defusedxml to prevent XXE attacks.
    Serialization emits standards-compliant XML directly with saxutils escaping.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.root_element: str = config.get("root_element", "records")
        self.record_element: str = config.get("record_element", "record")
        self.encoding: str = config.get("encoding", "utf-8")

    def parse(self, data: bytes) -> list[dict]:
        try:
            import defusedxml.ElementTree as ET
            root = ET.fromstring(data.decode(self.encoding))
        except Exception as exc:
            raise SerializerError(f"XML parse error: {exc}") from exc

        if len(root) == 0:
            return [self._element_to_dict(root)]

        to_dict = self._element_to_dict
        return [to_dict(child) for child in root]

    @staticmethod
    def _element_to_dict(element) -> dict:
        """Convert an XML element to a dict (attributes + child text)."""
        result: dict = dict(element.attrib)
        has_children = False
        for child in element:
            has_children = True
            raw_tag = child.tag
            tag = raw_tag.rsplit("}", 1)[-1] if "}" in raw_tag else raw_tag
            result[tag] = child.text or ""
        if not has_children and element.text:
            result["_text"] = element.text
        return result

    def serialize(self, records: list[dict]) -> bytes:
        try:
            root_tag = _validate_tag(self.root_element)
            rec_tag = _validate_tag(self.record_element)
            encoding = self.encoding

            if not records:
                return f"<?xml version='1.0' encoding='{encoding}'?>\n<{root_tag}/>\n".encode(
                    encoding
                )

            parts: list[str] = [
                f"<?xml version='1.0' encoding='{encoding}'?>\n<{root_tag}>\n"
            ]
            append = parts.append
            rec_open = f"  <{rec_tag}>\n"
            rec_close = f"  </{rec_tag}>\n"
            tag_cache: dict[object, tuple[str, str]] = {}
            xml_escape = _xml_escape
            tag_re_match = _XML_TAG_RE.match

            for rec in records:
                append(rec_open)
                for key, val in rec.items():
                    pair = tag_cache.get(key)
                    if pair is None:
                        tag_str = key if type(key) is str else str(key)
                        if tag_re_match(tag_str) is None:
                            raise ValueError(f"Invalid XML tag name: {tag_str!r}")
                        pair = (f"    <{tag_str}>", f"</{tag_str}>\n")
                        tag_cache[key] = pair
                    open_t, close_t = pair
                    if val is None:
                        append(f"{open_t}{close_t}")
                        continue
                    vt = type(val)
                    if vt is int or vt is float:
                        append(f"{open_t}{val}{close_t}")
                    else:
                        text = val if vt is str else str(val)
                        if "&" in text or "<" in text or ">" in text:
                            text = xml_escape(text)
                        append(f"{open_t}{text}{close_t}")
                append(rec_close)

            append(f"</{root_tag}>\n")
            return "".join(parts).encode(encoding)
        except Exception as exc:
            raise SerializerError(f"XML serialize error: {exc}") from exc
