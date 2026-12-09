"""Deduplicate transform — removes duplicate records based on key fields."""

from __future__ import annotations

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform


@register_transform("deduplicate")
class DeduplicateTransform(BaseTransform):
    """Remove duplicate records, keeping either the first or last occurrence."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        fields = config.get("fields")
        if not fields:
            raise TransformError("deduplicate: 'fields' config key is required and must not be empty")
        self.fields: list[str] = list(fields)
        self.keep: str = config.get("keep", "first")
        if self.keep not in ("first", "last"):
            raise TransformError(
                f"deduplicate: 'keep' must be 'first' or 'last', got '{self.keep}'"
            )

    def apply(self, records: list[dict]) -> list[dict]:
        fields = self.fields
        if self.keep == "first":
            if len(fields) == 1:
                f0 = fields[0]
                seen: set = set()
                add = seen.add
                return [r for r in records if (k := r.get(f0)) not in seen and not add(k)]
            seen = set()
            add = seen.add
            out: list[dict] = []
            append = out.append
            for record in records:
                key = tuple(record.get(f) for f in fields)
                if key not in seen:
                    add(key)
                    append(record)
            return out

        # keep == "last": preserve original order of kept records
        if len(fields) == 1:
            f0 = fields[0]
            last_idx: dict = {r.get(f0): i for i, r in enumerate(records)}
        else:
            last_idx = {tuple(r.get(f) for f in fields): i for i, r in enumerate(records)}
        kept = set(last_idx.values())
        return [r for i, r in enumerate(records) if i in kept]
