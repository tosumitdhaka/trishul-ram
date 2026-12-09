"""Cast transform — converts field values to target types."""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, get_path, set_path

logger = logging.getLogger(__name__)

_BOOL_TRUTHY = frozenset({"true", "1", "yes", "on"})


def _cast_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).lower() in _BOOL_TRUTHY


def _cast_datetime(val) -> datetime:
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val))
    except ValueError as exc:
        raise TransformError(f"Cannot parse datetime: {val!r}") from exc


_CASTERS = {
    "str": str,
    "int": int,
    "float": float,
    "bool": _cast_bool,
    "datetime": _cast_datetime,
}


@register_transform("cast")
class CastTransform(BaseTransform):
    """Cast field values to specified types."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: dict[str, str] = config.get("fields", {})
        for field_type in self.fields.values():
            if field_type not in _CASTERS:
                raise TransformError(
                    f"Unsupported cast type '{field_type}'. Supported: {list(_CASTERS)}"
                )
        self._needs_deepcopy = any("." in field for field in self.fields)
        self._specs = tuple(
            (field, target_type, _CASTERS[target_type])
            for field, target_type in self.fields.items()
        )

    def apply(self, records: list[dict]) -> list[dict]:
        specs = self._specs
        if not self._needs_deepcopy:
            result: list[dict] = []
            append = result.append
            for record in records:
                new_record = dict(record)
                for field, target_type, caster in specs:
                    value = new_record.get(field, _MISSING)
                    if value is _MISSING:
                        continue
                    try:
                        new_record[field] = caster(value)
                    except (TransformError, ValueError, TypeError) as exc:
                        raise TransformError(
                            f"Failed to cast field '{field}' to {target_type}: {exc}"
                        ) from exc
                append(new_record)
            return result

        result = []
        append = result.append
        for record in records:
            new_record = deepcopy(record)
            for field, target_type, caster in specs:
                found, value = get_path(new_record, field)
                if not found:
                    continue
                try:
                    set_path(new_record, field, caster(value), create_missing=True)
                except (TransformError, ValueError, TypeError) as exc:
                    raise TransformError(
                        f"Failed to cast field '{field}' to {target_type}: {exc}"
                    ) from exc
            append(new_record)
        return result
