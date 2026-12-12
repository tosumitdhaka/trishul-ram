"""Coalesce fields transform — pick the first non-empty value from candidate paths."""

from __future__ import annotations

from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, get_path_tokens


def _compile_empty_values(raw_empty: list | tuple | set) -> frozenset | tuple:
    try:
        return frozenset(raw_empty)
    except TypeError:
        return tuple(raw_empty)


@register_transform("coalesce_fields")
class CoalesceFieldsTransform(BaseTransform):
    """Write output fields from the first non-empty source path."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: dict[str, dict] = config.get("fields", {})
        compiled: list[tuple[str, object, frozenset | tuple, tuple, tuple[tuple[str, bool, tuple[str, ...]], ...]]] = []
        for output_field, rule in self.fields.items():
            default = rule.get("default")
            raw_empty_tuple = tuple(rule.get("empty_values", (None, "")))
            empty_fast = _compile_empty_values(raw_empty_tuple)
            sources = tuple(
                (src, "." not in src, () if "." not in src else tuple(src.split(".")))
                for src in rule.get("sources", ())
            )
            compiled.append((output_field, default, empty_fast, raw_empty_tuple, sources))
        self._compiled_fields = tuple(compiled)

    def apply(self, records: list[dict]) -> list[dict]:
        compiled_fields = self._compiled_fields
        result: list[dict] = []
        append = result.append
        for record in records:
            # Issue #80 cost center 3: coalesce only writes top-level output
            # keys (``new_record[output_field]``) and reads via get_path — it
            # never mutates a nested container, so a shallow copy is provably
            # safe (mutation tests in test_transform_mutation_safety).
            new_record = dict(record)
            for output_field, default, empty_fast, raw_empty_tuple, sources in compiled_fields:
                chosen = default
                for src, is_flat, tokens in sources:
                    if is_flat:
                        value = new_record.get(src, _MISSING)
                        if value is _MISSING:
                            continue
                    else:
                        found, value = get_path_tokens(new_record, tokens)
                        if not found:
                            continue
                    try:
                        is_empty = value in empty_fast
                    except TypeError:
                        is_empty = value in raw_empty_tuple
                    if not is_empty:
                        chosen = value
                        break
                new_record[output_field] = chosen
            append(new_record)
        return result
