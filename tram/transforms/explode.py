"""Explode transform — expands an array field into one record per element."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import delete_path, get_path, set_path

_IMMUTABLE_TYPES = frozenset({int, float, str, bool, type(None), bytes})


def _safe_clone(obj: Any) -> Any:
    """Clone an element without invoking deepcopy on immutable scalars or flat scalar dicts."""
    t = type(obj)
    if t in _IMMUTABLE_TYPES:
        return obj
    if t is dict:
        for val in obj.values():
            if type(val) not in _IMMUTABLE_TYPES:
                return deepcopy(obj)
        return dict(obj)
    return deepcopy(obj)


@register_transform("explode")
class ExplodeTransform(BaseTransform):
    """Emit one record per element of an array field."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        if not config.get("field"):
            raise TransformError("explode: 'field' config key is required")
        self.field: str = config["field"]
        self.include_index: bool = config.get("include_index", False)
        self.index_field: str = config.get("index_field", "index")
        self.drop_source: bool = config.get("drop_source", True)
        # Issue #80 cost center 3: a top-level field only deletes the record's
        # own key and writes top-level keys per element, so a shallow
        # ``dict(record)`` per element is provably safe (and turns the old
        # O(n x record) per-element deepcopy into O(n)). The ELEMENT is still
        # cloned into each row — GH #18 pinned that exploded rows must not
        # alias the source record's containers. A dotted field writes through
        # set_path into a nested container shared by a shallow copy, so it
        # keeps the per-element record deepcopy (gated by mutation tests).
        self._needs_deepcopy = "." in self.field

    def apply(self, records: list[dict]) -> list[dict]:
        result: list[dict] = []
        append = result.append
        field = self.field
        drop_source = self.drop_source
        include_index = self.include_index
        index_field = self.index_field

        if not self._needs_deepcopy:
            immutable_types = _IMMUTABLE_TYPES
            for record in records:
                elements = record.get(field)
                if type(elements) is not list and not isinstance(elements, list):
                    append(record)
                    continue
                if not elements:
                    continue
                base = dict(record)
                if drop_source:
                    base.pop(field, None)
                for i, element in enumerate(elements):
                    et = type(element)
                    if et is dict:
                        is_flat = True
                        for v in element.values():
                            if type(v) not in immutable_types:
                                is_flat = False
                                break
                        if is_flat:
                            new_record = {**base, **element}
                        else:
                            new_record = dict(base)
                            new_record.update(deepcopy(element))
                    elif isinstance(element, dict):
                        new_record = dict(base)
                        new_record.update(deepcopy(element))
                    else:
                        new_record = dict(base)
                        new_record[field] = element if et in immutable_types else _safe_clone(element)
                    if include_index:
                        new_record[index_field] = i
                    append(new_record)
            return result

        for record in records:
            found, value = get_path(record, field)
            if not found or not isinstance(value, list):
                append(record)
                continue
            for i, element in enumerate(value):
                new_record = deepcopy(record)
                if drop_source:
                    delete_path(new_record, field)
                if isinstance(element, dict):
                    new_record.update(_safe_clone(element))
                else:
                    set_path(new_record, field, _safe_clone(element), create_missing=True)
                if include_index:
                    new_record[index_field] = i
                append(new_record)
        return result
