"""XML serializer — defusedxml for safe parsing, lxml for output."""

from __future__ import annotations

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer


@register_serializer("xml")
class XmlSerializer(BaseSerializer):
    """Serialize/deserialize XML data.

    Parsing uses defusedxml to prevent XXE attacks.
    Serialization uses lxml for standards-compliant output.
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
            from lxml import etree
            root = etree.Element(self.root_element)
            sub_element = etree.SubElement
            rec_tag = self.record_element
            for rec in records:
                child = sub_element(root, rec_tag)
                for key, val in rec.items():
                    field = sub_element(child, key if type(key) is str else str(key))
                    field.text = (val if type(val) is str else str(val)) if val is not None else ""
            return etree.tostring(
                root,
                pretty_print=True,
                xml_declaration=True,
                encoding=self.encoding,
            )
        except Exception as exc:
            raise SerializerError(f"XML serialize error: {exc}") from exc
