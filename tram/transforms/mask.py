"""Mask transform — redacts, hashes, or partially obscures field values."""

from __future__ import annotations

import hashlib

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

_HASH_MEMO_CAP = 4096


@register_transform("mask")
class MaskTransform(BaseTransform):
    """Mask sensitive field values via redaction, hashing, or partial obscuring."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        fields = config.get("fields")
        if not fields:
            raise TransformError("mask: 'fields' config key is required and must not be empty")
        self.fields: list[str] = fields
        self.mode: str = config.get("mode", "redact")
        if self.mode not in ("redact", "hash", "partial"):
            raise TransformError(
                f"mask: 'mode' must be 'redact', 'hash', or 'partial', got '{self.mode}'"
            )
        self.placeholder: str = config.get("placeholder", "***")
        self.visible_start: int = config.get("visible_start", 2)
        self.visible_end: int = config.get("visible_end", 2)

    def _mask_value(self, val: str) -> str:
        if self.mode == "redact":
            return self.placeholder
        if self.mode == "hash":
            return hashlib.sha256(val.encode()).hexdigest()
        # partial
        s = len(val)
        vs = self.visible_start
        ve = self.visible_end
        if s <= vs + ve:
            return self.placeholder
        return val[:vs] + self.placeholder + val[s - ve:]

    def apply(self, records: list[dict]) -> list[dict]:
        fields = tuple(self.fields)
        mode = self.mode
        result: list[dict] = []
        append = result.append

        if mode == "redact":
            placeholder = self.placeholder
            for record in records:
                new_record = dict(record)
                for field in fields:
                    if field in new_record:
                        new_record[field] = placeholder
                append(new_record)
            return result

        if mode == "hash":
            sha256 = hashlib.sha256
            cache: dict[str, str] = {}
            for record in records:
                new_record = dict(record)
                for field in fields:
                    if field not in new_record:
                        continue
                    raw = new_record[field]
                    val = raw if type(raw) is str else str(raw)
                    hashed = cache.get(val)
                    if hashed is None:
                        hashed = sha256(val.encode()).hexdigest()
                        if len(cache) < _HASH_MEMO_CAP:
                            cache[val] = hashed
                    new_record[field] = hashed
                append(new_record)
            return result

        # partial
        placeholder = self.placeholder
        vs = self.visible_start
        ve = self.visible_end
        min_len = vs + ve
        for record in records:
            new_record = dict(record)
            for field in fields:
                if field not in new_record:
                    continue
                raw = new_record[field]
                val = raw if type(raw) is str else str(raw)
                n = len(val)
                if n <= min_len:
                    new_record[field] = placeholder
                else:
                    new_record[field] = val[:vs] + placeholder + val[n - ve:]
            append(new_record)
        return result
