"""Validate transform — filters or rejects records that fail field-level rules."""

from __future__ import annotations

import re

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

_TYPE_CHECKS: dict[str, tuple] = {
    "str": (str,),
    "int": (int,),
    "float": (int, float),
    "bool": (bool,),
}


def _compile_allowed(allowed: list | None) -> tuple[frozenset | tuple | None, list | None]:
    """Convert an allowed list into a frozenset when all items are hashable."""
    if allowed is None:
        return None, None
    try:
        return frozenset(allowed), allowed
    except TypeError:
        return tuple(allowed), allowed


@register_transform("validate")
class ValidateTransform(BaseTransform):
    """Validate records against per-field rules; drop or raise on invalid records.

    Config keys:
        rules       (dict[str, dict], required)  Mapping of field_name → rule spec.
        on_invalid  (str, default "drop")        "drop" | "raise"

    Rule spec keys (all optional):
        required  (bool)    Field must be present and not None.
        type      (str)     "str" | "int" | "float" | "bool"
        min       (number)  Numeric value must be >= min.
        max       (number)  Numeric value must be <= max.
        regex     (str)     String value must match this pattern (re.search).
        allowed   (list)    Value must be in this list.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        rules = config.get("rules")
        if not rules:
            raise TransformError("validate: 'rules' dict is required")
        self.rules: dict[str, dict] = rules
        self.on_invalid: str = config.get("on_invalid", "drop")
        if self.on_invalid not in ("drop", "raise"):
            raise TransformError(
                f"validate: 'on_invalid' must be 'drop' or 'raise', got {self.on_invalid!r}"
            )
        # Pre-compile regex patterns, type specs, and allowed sets once at init.
        self._patterns: dict[str, re.Pattern] = {}
        compiled_rules: list[tuple] = []
        for field, rule in self.rules.items():
            pattern_str = rule.get("regex")
            compiled_pattern: re.Pattern | None = None
            if pattern_str is not None:
                try:
                    compiled_pattern = re.compile(pattern_str)
                except re.error as exc:
                    raise TransformError(
                        f"validate: invalid regex for field '{field}': {exc}"
                    ) from exc
                self._patterns[field] = compiled_pattern

            type_name = rule.get("type")
            expected_types = _TYPE_CHECKS.get(type_name) if type_name is not None else None
            allowed_fast, allowed_raw = _compile_allowed(rule.get("allowed"))
            compiled_rules.append(
                (
                    field,
                    bool(rule.get("required")),
                    type_name,
                    expected_types,
                    rule.get("min"),
                    rule.get("max"),
                    compiled_pattern,
                    pattern_str,
                    allowed_fast,
                    allowed_raw,
                )
            )
        self._compiled_rules: tuple[tuple, ...] = tuple(compiled_rules)

    def _check_record(self, record: dict) -> str | None:
        """Return an error message if the record fails any rule, else None."""
        for (
            field,
            required,
            type_name,
            expected_types,
            min_val,
            max_val,
            compiled_pattern,
            pattern_str,
            allowed_fast,
            allowed_raw,
        ) in self._compiled_rules:
            val = record.get(field)

            # required
            if required and val is None:
                return f"field '{field}' is required but missing or None"

            # skip remaining checks if value is absent
            if val is None:
                continue

            # type
            if type_name is not None:
                if expected_types is None:
                    raise TransformError(
                        f"validate: unknown type '{type_name}' for field '{field}'. "
                        f"Supported: {list(_TYPE_CHECKS)}"
                    )
                if not isinstance(val, expected_types):
                    return (
                        f"field '{field}' expected type {type_name}, "
                        f"got {type(val).__name__}"
                    )

            # min
            if min_val is not None:
                try:
                    if val < min_val:
                        return f"field '{field}' value {val!r} is less than min {min_val}"
                except TypeError:
                    return f"field '{field}' value {val!r} is not comparable to min {min_val}"

            # max
            if max_val is not None:
                try:
                    if val > max_val:
                        return f"field '{field}' value {val!r} is greater than max {max_val}"
                except TypeError:
                    return f"field '{field}' value {val!r} is not comparable to max {max_val}"

            # regex
            if compiled_pattern is not None:
                if not isinstance(val, str):
                    return (
                        f"field '{field}' regex check requires a string value, "
                        f"got {type(val).__name__}"
                    )
                if not compiled_pattern.search(val):
                    return (
                        f"field '{field}' value {val!r} does not match "
                        f"regex {pattern_str!r}"
                    )

            # allowed
            if allowed_fast is not None:
                try:
                    in_allowed = val in allowed_fast
                except TypeError:
                    in_allowed = val in allowed_raw
                if not in_allowed:
                    return f"field '{field}' value {val!r} not in allowed list {allowed_raw}"

        return None

    def apply(self, records: list[dict]) -> list[dict]:
        result: list[dict] = []
        append = result.append
        check_record = self._check_record
        raise_on_invalid = self.on_invalid == "raise"
        for record in records:
            error = check_record(record)
            if error is None:
                append(record)
            elif raise_on_invalid:
                raise TransformError(f"validate: record failed validation — {error}")
            # on_invalid == "drop": simply skip
        return result
