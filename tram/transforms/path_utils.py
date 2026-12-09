"""Shared dotted-path helpers for transform implementations."""

from __future__ import annotations

from tram.core.exceptions import TransformError

_MISSING = object()


def get_path(record: dict, path: str) -> tuple[bool, object]:
    """Return (found, value) for a dotted dict path."""
    if "." not in path:
        val = record.get(path, _MISSING)
        if val is _MISSING:
            return False, None
        return True, val

    current: object = record
    for token in path.split("."):
        if not isinstance(current, dict):
            return False, None
        val = current.get(token, _MISSING)
        if val is _MISSING:
            return False, None
        current = val
    return True, current


def get_path_tokens(record: dict, tokens: tuple[str, ...]) -> tuple[bool, object]:
    """Return (found, value) using pre-split dotted-path tokens."""
    current: object = record
    for token in tokens:
        if not isinstance(current, dict):
            return False, None
        val = current.get(token, _MISSING)
        if val is _MISSING:
            return False, None
        current = val
    return True, current


def set_path(record: dict, path: str, value: object, create_missing: bool = True) -> None:
    """Set a dotted dict path, optionally creating missing intermediate dicts."""
    if "." not in path:
        record[path] = value
        return

    tokens = path.split(".")
    current = record
    for token in tokens[:-1]:
        next_value = current.get(token, _MISSING)
        if next_value is _MISSING:
            if not create_missing:
                raise TransformError(f"path '{path}' does not exist")
            next_value = {}
            current[token] = next_value
        elif not isinstance(next_value, dict):
            raise TransformError(
                f"path '{path}' traverses non-dict intermediate '{token}'"
            )
        current = next_value
    current[tokens[-1]] = value


def delete_path(record: dict, path: str) -> bool:
    """Delete a dotted dict path, returning False when it is not found."""
    if "." not in path:
        return record.pop(path, _MISSING) is not _MISSING

    tokens = path.split(".")
    current: object = record
    for token in tokens[:-1]:
        if not isinstance(current, dict):
            return False
        current = current.get(token, _MISSING)
        if current is _MISSING:
            return False
    if not isinstance(current, dict):
        return False
    return current.pop(tokens[-1], _MISSING) is not _MISSING


def rename_path(record: dict, old_path: str, new_path: str) -> bool:
    """Rename a dotted dict path, returning False when the source is missing."""
    if "." not in old_path and "." not in new_path:
        val = record.get(old_path, _MISSING)
        if val is _MISSING:
            return False
        if old_path != new_path:
            record[new_path] = val
            del record[old_path]
        return True

    found, value = get_path(record, old_path)
    if not found:
        return False
    if old_path == new_path:
        return True
    set_path(record, new_path, value, create_missing=True)
    delete_path(record, old_path)
    return True
