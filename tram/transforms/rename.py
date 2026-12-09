"""Rename transform — renames fields in each record."""

from __future__ import annotations

from copy import deepcopy

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, rename_path


@register_transform("rename")
class RenameTransform(BaseTransform):
    """Rename fields in each record according to a mapping."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: dict[str, str] = config.get("fields", {})
        sources = list(self.fields.keys())
        for i, source in enumerate(sources):
            for other in sources[i + 1:]:
                if source.startswith(f"{other}.") or other.startswith(f"{source}."):
                    raise TransformError(
                        "rename: overlapping source paths are not supported: "
                        f"{source!r} and {other!r}"
                    )
        self._needs_deepcopy = any(
            "." in path for path in list(self.fields) + list(self.fields.values())
        )
        self._pairs: tuple[tuple[str, str], ...] = tuple(self.fields.items())

    def apply(self, records: list[dict]) -> list[dict]:
        pairs = self._pairs
        if not self._needs_deepcopy:
            result: list[dict] = []
            append = result.append
            for record in records:
                new_record = dict(record)
                for old_key, new_key in pairs:
                    val = new_record.get(old_key, _MISSING)
                    if val is not _MISSING and old_key != new_key:
                        new_record[new_key] = val
                        del new_record[old_key]
                append(new_record)
            return result

        result = []
        append = result.append
        for record in records:
            new_record = deepcopy(record)
            for old_key, new_key in pairs:
                rename_path(new_record, old_key, new_key)
            append(new_record)
        return result
