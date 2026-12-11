"""Explode transform — expands an array field into one record per element."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import get_path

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


def _cow_clone_ancestors(
    record: dict, parent_parts: tuple[str, ...]
) -> tuple[dict, dict]:
    """Copy-on-write clone only the ancestor dicts along *parent_parts*.

    Sibling subtrees outside the dotted path are shared by reference instead
    of deep-copied, avoiding O(K^2) copying when exploding K elements.
    Returns ``(new_root, new_leaf_parent)``.
    """
    new_root = dict(record)
    curr = new_root
    for part in parent_parts:
        child = curr.get(part)
        if isinstance(child, dict):
            child_copy = dict(child)
        else:
            child_copy = {}
        curr[part] = child_copy
        curr = child_copy
    return new_root, curr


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
        self._parts: tuple[str, ...] = tuple(self.field.split("."))
        self._is_dotted: bool = len(self._parts) > 1
        self._parent_parts: tuple[str, ...] = self._parts[:-1]
        self._leaf_key: str = self._parts[-1]

    def apply(self, records: list[dict]) -> list[dict]:
        result: list[dict] = []
        append = result.append
        field = self.field
        drop_source = self.drop_source
        include_index = self.include_index
        index_field = self.index_field
        immutable_types = _IMMUTABLE_TYPES

        if not self._is_dotted:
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

        parent_parts = self._parent_parts
        leaf_key = self._leaf_key

        for record in records:
            found, value = get_path(record, field)
            if not found or not isinstance(value, list):
                append(record)
                continue
            if not value:
                continue

            # Clone the ancestor chain once per record and detach the source
            # list if drop_source is True; sibling subtrees are never deep-copied.
            base_root, base_leaf = _cow_clone_ancestors(record, parent_parts)
            if drop_source:
                base_leaf.pop(leaf_key, None)

            for i, element in enumerate(value):
                et = type(element)
                if et is dict or isinstance(element, dict):
                    new_record, _ = _cow_clone_ancestors(base_root, parent_parts)
                    if et is dict:
                        is_flat = True
                        for v in element.values():
                            if type(v) not in immutable_types:
                                is_flat = False
                                break
                        if is_flat:
                            new_record.update(element)
                        else:
                            new_record.update(deepcopy(element))
                    else:
                        new_record.update(deepcopy(element))
                else:
                    # Shallow-clone only the ancestor chain along parent_parts
                    # so each exploded row gets its own leaf parent dict.
                    new_record, new_leaf = _cow_clone_ancestors(base_root, parent_parts)
                    new_leaf[leaf_key] = (
                        element if et in immutable_types else _safe_clone(element)
                    )
                if include_index:
                    new_record[index_field] = i
                append(new_record)
        return result
