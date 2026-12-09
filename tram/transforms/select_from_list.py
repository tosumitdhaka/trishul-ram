"""Select-from-list transform — project fields from matching list elements without exploding."""

from __future__ import annotations

from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import get_path


@register_transform("select_from_list")
class SelectFromListTransform(BaseTransform):
    """Select list elements by exact match or first-item rule and project fields upward."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.field: str = config["field"]
        self.select: list[dict] = list(config.get("select", []))
        self.on_no_match: str = config.get("on_no_match", "null_fields")
        self._is_flat_field: bool = "." not in self.field

        compiled: list[
            tuple[
                bool,
                tuple[str, Any] | None,
                tuple[tuple[str, Any], ...],
                tuple[tuple[str, str, bool], ...],
                Any,
            ]
        ] = []
        for selection in self.select:
            first_item = bool(selection.get("first_item"))
            match_items = tuple(selection.get("match", {}).items())
            single_match = match_items[0] if len(match_items) == 1 else None
            outputs = tuple(
                (src_field, out_field, "." not in src_field)
                for src_field, out_field in selection.get("output", {}).items()
            )
            label = selection.get("name") or selection.get("match") or "selection"
            compiled.append((first_item, single_match, match_items, outputs, label))
        self._compiled_select = tuple(compiled)

    def _matches(self, item: object, expected: dict) -> bool:
        if not isinstance(item, dict):
            return False
        return all(item.get(key) == value for key, value in expected.items())

    def _pick_item(self, items: list, selection: dict):
        if selection.get("first_item"):
            return items[0] if items else None

        expected = selection.get("match", {})
        for item in items:
            if self._matches(item, expected):
                return item
        return None

    def _project(self, item: object, source_path: str):
        found, value = get_path(item, source_path) if isinstance(item, dict) else (False, None)
        return value if found else None

    def apply(self, records: list[dict]) -> list[dict]:
        field = self.field
        is_flat_field = self._is_flat_field
        compiled_select = self._compiled_select
        raise_on_no_match = self.on_no_match == "raise"

        result: list[dict] = []
        append = result.append
        for record in records:
            # Issue #80 cost center 3: the transform only reads via get_path
            # and writes top-level output keys (``new_record[output_field]``) —
            # it never mutates a nested container, so a shallow copy is
            # provably safe (mutation tests in test_transform_mutation_safety).
            new_record = dict(record)
            if is_flat_field:
                val = record.get(field)
                items = val if type(val) is list or isinstance(val, list) else None
            else:
                found, val = get_path(record, field)
                items = val if found and isinstance(val, list) else None

            for first_item, single_match, match_items, outputs, label in compiled_select:
                selected_item: Any = None
                if items:
                    if first_item:
                        selected_item = items[0]
                    elif single_match is not None:
                        mk, mv = single_match
                        for item in items:
                            if (type(item) is dict or isinstance(item, dict)) and item.get(mk) == mv:
                                selected_item = item
                                break
                    else:
                        for item in items:
                            if type(item) is dict or isinstance(item, dict):
                                matched = True
                                for mk, mv in match_items:
                                    if item.get(mk) != mv:
                                        matched = False
                                        break
                                if matched:
                                    selected_item = item
                                    break

                if selected_item is None:
                    if raise_on_no_match:
                        raise TransformError(
                            f"select_from_list: no match for {label!r} in field '{field}'"
                        )
                    for _, out_field, _ in outputs:
                        new_record[out_field] = None
                    continue

                if type(selected_item) is dict or isinstance(selected_item, dict):
                    for src_field, out_field, is_flat_src in outputs:
                        if is_flat_src:
                            new_record[out_field] = selected_item.get(src_field)
                        else:
                            found_s, val_s = get_path(selected_item, src_field)
                            new_record[out_field] = val_s if found_s else None
                else:
                    for _, out_field, _ in outputs:
                        new_record[out_field] = None

            append(new_record)
        return result
