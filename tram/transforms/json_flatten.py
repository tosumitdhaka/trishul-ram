"""json_flatten transform — explicit ordered row shaping for nested records."""

from __future__ import annotations

from copy import deepcopy

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_patterns import CompiledPathPattern, has_path_pattern
from tram.transforms.path_utils import delete_path, get_path, set_path

_SCALAR_TYPES = frozenset({str, int, float, bool, type(None), bytes})


def _is_choice_dict(value: object) -> bool:
    return isinstance(value, dict) and len(value) == 2 and "type" in value and "value" in value


def _cow_clone_ancestors(record: dict, parent_parts: tuple[str, ...]) -> dict:
    """Shallow-copy *record* and only the ancestor dicts along *parent_parts*."""
    cloned = dict(record)
    cur = cloned
    for key in parent_parts:
        nxt = cur.get(key)
        if not isinstance(nxt, dict):
            break
        nxt_copy = dict(nxt)
        cur[key] = nxt_copy
        cur = nxt_copy
    return cloned


def _prune_empty_parents(record: dict, path: str) -> None:
    if "." not in path:
        return

    tokens = path.split(".")
    stack: list[tuple[dict, str]] = []
    current = record
    for token in tokens[:-1]:
        next_value = current.get(token)
        if not isinstance(next_value, dict):
            return
        stack.append((current, token))
        current = next_value

    for parent, token in reversed(stack):
        child = parent.get(token)
        if isinstance(child, dict) and not child:
            del parent[token]
        else:
            break


def _delete_path_pruned(record: dict, path: str) -> bool:
    deleted = delete_path(record, path)
    if deleted:
        _prune_empty_parents(record, path)
    return deleted


@register_transform("json_flatten")
class JsonFlattenTransform(BaseTransform):
    """Explicit row-shaping transform for nested dict/list payloads."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.explode_paths: list[str] = list(config.get("explode_paths", []))
        self.separator: str = config.get("separator", ".")
        self.keep_empty_rows: bool = config.get("keep_empty_rows", True)
        self.preserve_lists: bool = config.get("preserve_lists", True)
        self.max_depth: int = int(config.get("max_depth", 0))
        self.zip_groups: list[dict] = list(config.get("zip_groups", []))
        self.choice_unwrap: dict | None = config.get("choice_unwrap")
        self.drop_paths: list[str] = list(config.get("drop_paths", []))
        self._drop_set: set[str] = {path for path in self.drop_paths if not has_path_pattern(path)}
        self._drop_patterns: list[str] = [path for path in self.drop_paths if has_path_pattern(path)]
        self._compiled_drop_patterns: tuple[CompiledPathPattern, ...] = tuple(
            CompiledPathPattern(p) for p in self._drop_patterns
        )

        if not self.separator:
            raise TransformError("json_flatten: separator must not be empty")
        if self.max_depth < 0:
            raise TransformError("json_flatten: max_depth must be >= 0")

        if self.choice_unwrap is not None:
            mode = self.choice_unwrap.get("mode", "value")
            if mode not in {"keep", "value", "both"}:
                raise TransformError("json_flatten: choice_unwrap.mode must be keep, value, or both")

        # Issue #80 cost center 3: rows are only deep-copied when a stage can
        # mutate nested containers in place (explode/zip delete paths,
        # choice_unwrap rewrites paths). The pure flatten path is read-only
        # (``_flatten_into`` builds new dicts), so input records flow through
        # untouched.
        self._needs_private_rows = bool(
            self.explode_paths or self.zip_groups or self.choice_unwrap
        )
        # Pre-split dotted explode parent prefixes for copy-on-write cloning.
        self._explode_needs_deepcopy = ["." in p for p in self.explode_paths]
        self._explode_parent_parts: tuple[tuple[str, ...], ...] = tuple(
            tuple(p.split(".")[:-1]) if "." in p else () for p in self.explode_paths
        )
        self._zip_output_dotted = {
            group_index
            for group_index, group in enumerate(self.zip_groups)
            if any("." in out for out in group.get("fields", {}).values())
        }

    def apply(self, records: list[dict]) -> list[dict]:
        if self._needs_private_rows:
            rows = [deepcopy(record) for record in records]
            aliased = False
            if self.explode_paths:
                rows, aliased = self._apply_explodes(rows, aliased)
            if self.zip_groups:
                rows, aliased = self._apply_zip_groups(rows, aliased)
            if self.choice_unwrap:
                if aliased:
                    rows = [deepcopy(r) for r in rows]
                rows = self._apply_choice_unwrap(rows)
        else:
            rows = records

        has_drops = bool(self.drop_paths)
        if not has_drops:
            preserve_lists = self.preserve_lists
            flatten_into = self._flatten_into
            scalar_types = _SCALAR_TYPES
            result: list[dict] = []
            append = result.append
            for row in rows:
                out: dict = {}
                for key, value in row.items():
                    vt = type(value)
                    if vt in scalar_types:
                        out[key] = value
                    elif vt is dict:
                        if value:
                            flatten_into(value, key, 1, out)
                        else:
                            out[key] = value
                    elif vt is list:
                        if not preserve_lists:
                            raise TransformError(
                                f"json_flatten: list value at '{key}' requires preserve_lists=true"
                            )
                        out[key] = value
                    elif isinstance(value, dict) and value:
                        flatten_into(value, key, 1, out)
                    elif isinstance(value, list) and not preserve_lists:
                        raise TransformError(
                            f"json_flatten: list value at '{key}' requires preserve_lists=true"
                        )
                    else:
                        out[key] = value
                append(out)
            return result

        flatten_into_drop = self._flatten_into_with_drop
        result = []
        append = result.append
        for row in rows:
            out = {}
            flatten_into_drop(row, "", 0, out)
            append(out)
        return result

    def _apply_explodes(self, rows: list[dict], aliased: bool = True) -> tuple[list[dict], bool]:
        for path_index, path in enumerate(self.explode_paths):
            next_rows: list[dict] = []
            append = next_rows.append
            per_element_dotted = self._explode_needs_deepcopy[path_index]
            parent_parts = self._explode_parent_parts[path_index]
            keep_empty = self.keep_empty_rows
            next_aliased = aliased
            # If rows are already private & unaliased (or path is top-level so
            # deleting only mutates the row's own dict), mutate row in-place as
            # base_row instead of paying a second deepcopy.
            need_base_cow = aliased and per_element_dotted
            for row in rows:
                found, value = get_path(row, path)
                if not found or value == []:
                    if keep_empty:
                        append(row)
                    continue
                if not isinstance(value, list):
                    raise TransformError(f"json_flatten: explode path '{path}' is not a list")

                base_row = _cow_clone_ancestors(row, parent_parts) if need_base_cow else row
                _delete_path_pruned(base_row, path)

                if len(value) > 1:
                    next_aliased = True
                for element in value:
                    if isinstance(element, dict):
                        new_row = dict(base_row)
                        new_row.update(element)
                    elif per_element_dotted:
                        new_row = _cow_clone_ancestors(base_row, parent_parts)
                        set_path(new_row, path, element, create_missing=True)
                    else:
                        new_row = dict(base_row)
                        new_row[path] = element
                    append(new_row)
            rows = next_rows
            aliased = next_aliased
        return rows, aliased

    def _apply_zip_groups(self, rows: list[dict], aliased: bool = True) -> tuple[list[dict], bool]:
        for group_index, group in enumerate(self.zip_groups):
            next_rows: list[dict] = []
            append = next_rows.append
            fields = group.get("fields", {})
            strict = group.get("strict", True)
            if not isinstance(fields, dict) or not fields:
                raise TransformError("json_flatten: zip_groups[].fields must be a non-empty mapping")

            per_idx_deepcopy = group_index in self._zip_output_dotted
            has_dotted_source = any("." in sf for sf in fields)
            need_base_deepcopy = aliased and has_dotted_source
            next_aliased = aliased

            for row in rows:
                found_values: dict[str, list] = {}
                any_found = False
                for source_field in fields:
                    found, value = get_path(row, source_field)
                    any_found = any_found or found
                    if not found:
                        found_values = {}
                        break
                    if not isinstance(value, list):
                        raise TransformError(
                            f"json_flatten: zip group field '{source_field}' is not a list"
                        )
                    found_values[source_field] = value

                if not any_found or not found_values:
                    append(row)
                    continue

                lengths = {len(values) for values in found_values.values()}
                if len(lengths) != 1:
                    if strict:
                        raise TransformError(
                            f"json_flatten: zip group fields {list(fields)} have different lengths"
                        )
                    append(row)
                    continue

                base_row = deepcopy(row) if need_base_deepcopy else row
                for source_field in fields:
                    _delete_path_pruned(base_row, source_field)

                length = lengths.pop()
                if length > 1 and not per_idx_deepcopy:
                    next_aliased = True
                for idx in range(length):
                    new_row = deepcopy(base_row) if per_idx_deepcopy else dict(base_row)
                    for source_field, output_field in fields.items():
                        set_path(
                            new_row,
                            output_field,
                            found_values[source_field][idx],
                            create_missing=True,
                        )
                    append(new_row)
            rows = next_rows
            aliased = next_aliased
        return rows, aliased

    def _apply_choice_unwrap(self, rows: list[dict]) -> list[dict]:
        if not self.choice_unwrap:
            return rows

        mode = self.choice_unwrap.get("mode", "value")
        type_suffix = self.choice_unwrap.get("type_suffix", "_type")
        value_suffix = self.choice_unwrap.get("value_suffix", "")

        for row in rows:
            for path in self.choice_unwrap.get("paths", []):
                found, value = get_path(row, path)
                if not found or not _is_choice_dict(value):
                    continue
                if mode == "keep":
                    continue
                if mode == "value":
                    raw_val = value["value"]
                    set_path(
                        row,
                        path,
                        raw_val if type(raw_val) in _SCALAR_TYPES else deepcopy(raw_val),
                        create_missing=True,
                    )
                    continue

                _delete_path_pruned(row, path)
                raw_type = value["type"]
                raw_val = value["value"]
                set_path(
                    row,
                    f"{path}{type_suffix}",
                    raw_type if type(raw_type) in _SCALAR_TYPES else deepcopy(raw_type),
                    create_missing=True,
                )
                value_path = f"{path}{value_suffix}" if value_suffix else path
                set_path(
                    row,
                    value_path,
                    raw_val if type(raw_val) in _SCALAR_TYPES else deepcopy(raw_val),
                    create_missing=True,
                )
        return rows

    def _flatten_into(self, record: dict, prefix: str, depth: int, out: dict) -> None:
        sep = self.separator
        max_depth = self.max_depth
        can_descend = max_depth == 0 or depth < max_depth
        preserve_lists = self.preserve_lists
        scalar_types = _SCALAR_TYPES
        next_depth = depth + 1
        key_prefix = f"{prefix}{sep}" if prefix else ""
        for key, value in record.items():
            output_key = f"{key_prefix}{key}" if key_prefix else key
            vt = type(value)
            if vt in scalar_types:
                out[output_key] = value
            elif vt is dict:
                if value and can_descend:
                    self._flatten_into(value, output_key, next_depth, out)
                else:
                    out[output_key] = value
            elif vt is list:
                if not preserve_lists:
                    raise TransformError(
                        f"json_flatten: list value at '{output_key}' requires preserve_lists=true"
                    )
                out[output_key] = value
            elif isinstance(value, dict) and value and can_descend:
                self._flatten_into(value, output_key, next_depth, out)
            elif isinstance(value, list) and not preserve_lists:
                raise TransformError(
                    f"json_flatten: list value at '{output_key}' requires preserve_lists=true"
                )
            else:
                out[output_key] = value

    def _flatten_into_with_drop(self, record: dict, prefix: str, depth: int, out: dict) -> None:
        sep = self.separator
        max_depth = self.max_depth
        can_descend = max_depth == 0 or depth < max_depth
        preserve_lists = self.preserve_lists
        drop_set = self._drop_set
        compiled_drop_patterns = self._compiled_drop_patterns
        next_depth = depth + 1
        for key, value in record.items():
            output_key = f"{prefix}{sep}{key}" if prefix else key
            vt = type(value)
            if vt is dict:
                if value and can_descend:
                    self._flatten_into_with_drop(value, output_key, next_depth, out)
                    continue
            elif vt is list:
                if not preserve_lists:
                    raise TransformError(
                        f"json_flatten: list value at '{output_key}' requires preserve_lists=true"
                    )
            elif isinstance(value, dict) and value and can_descend:
                self._flatten_into_with_drop(value, output_key, next_depth, out)
                continue
            elif isinstance(value, list) and not preserve_lists:
                raise TransformError(
                    f"json_flatten: list value at '{output_key}' requires preserve_lists=true"
                )
            if output_key in drop_set:
                continue
            if compiled_drop_patterns:
                key_tokens = output_key.split(".")
                if any(p.matches_tokens(key_tokens) for p in compiled_drop_patterns):
                    continue
            out[output_key] = value

    def _flatten_record(self, record: dict, prefix: str, depth: int) -> dict:
        out: dict = {}
        self._flatten_into(record, prefix, depth, out)
        return out

    def _drop_flattened_paths(self, row: dict) -> dict:
        if not self.drop_paths:
            return row
        result: dict = {}
        drop_set = self._drop_set
        compiled_drop_patterns = self._compiled_drop_patterns
        for key, value in row.items():
            if key in drop_set:
                continue
            if compiled_drop_patterns:
                key_tokens = key.split(".")
                if any(p.matches_tokens(key_tokens) for p in compiled_drop_patterns):
                    continue
            result[key] = value
        return result
