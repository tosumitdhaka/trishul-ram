"""ValueMap transform — maps field values via lookup table."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, get_path, set_path

_SENTINEL = object()


@register_transform("value_map")
class ValueMapTransform(BaseTransform):
    """Replace field values using a lookup table."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.field: str = config["field"]
        self.mapping: dict[str, Any] = {str(k): v for k, v in config.get("mapping", {}).items()}
        # Keep _SENTINEL when omitted; honor explicit default: null only when key is present.
        self.default: Any = config["default"] if "default" in config else _SENTINEL
        self._needs_deepcopy = "." in self.field

    def apply(self, records: list[dict]) -> list[dict]:
        field = self.field
        mapping = self.mapping
        default = self.default
        has_default = default is not _SENTINEL

        if not self._needs_deepcopy:
            result = []
            append = result.append
            for record in records:
                new_record = dict(record)
                value = new_record.get(field, _MISSING)
                if value is not _MISSING:
                    key = value if type(value) is str else str(value)
                    mapped = mapping.get(key, _SENTINEL)
                    if mapped is not _SENTINEL:
                        new_record[field] = mapped
                    elif has_default:
                        new_record[field] = default
                append(new_record)
            return result

        result = []
        append = result.append
        for record in records:
            new_record = deepcopy(record)
            found, value = get_path(new_record, field)
            if found:
                key = value if type(value) is str else str(value)
                mapped = mapping.get(key, _SENTINEL)
                if mapped is not _SENTINEL:
                    set_path(new_record, field, mapped, create_missing=True)
                elif has_default:
                    set_path(new_record, field, default, create_missing=True)
            append(new_record)
        return result
