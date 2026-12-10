"""hex_decode transform — interpret hex-string leaf values with heuristics or explicit codecs."""

from __future__ import annotations

import re
import socket
import string
from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_patterns import has_path_pattern, path_matches_pattern
from tram.transforms.path_utils import get_path

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_PRINTABLE_CHARS: frozenset[str] = frozenset(string.printable) | {"\n", "\r", "\t"}


def _build_tbcd_table() -> tuple[str, ...]:
    table: list[str] = []
    for byte in range(256):
        low = byte & 0x0F
        high = (byte >> 4) & 0x0F
        chars = ""
        if low <= 9:
            chars += chr(48 + low)
        if high <= 9:
            chars += chr(48 + high)
        table.append(chars)
    return tuple(table)


_TBCD_TABLE: tuple[str, ...] = _build_tbcd_table()


def _is_hex_string(value: str) -> bool:
    return bool(value) and (len(value) & 1) == 0 and _HEX_RE.match(value) is not None


def _is_printable_text(value: str) -> bool:
    return _PRINTABLE_CHARS.issuperset(value)


def _decode_text(data: bytes, mode: str) -> str | None:
    if mode == "utf8_or_hex":
        try:
            decoded = data.decode("utf-8")
            if _PRINTABLE_CHARS.issuperset(decoded):
                return decoded
        except UnicodeDecodeError:
            pass
        decoded = data.decode("latin-1")
        if _PRINTABLE_CHARS.issuperset(decoded):
            return decoded
        return None
    if mode == "latin1_or_hex":
        decoded = data.decode("latin-1")
        if _PRINTABLE_CHARS.issuperset(decoded):
            return decoded
    return None


def _decode_tbcd(data: bytes) -> str:
    table = _TBCD_TABLE
    return "".join(table[b] for b in data)


def _decode_bcd_timestamp(data: bytes) -> str:
    parts = [f"{(byte >> 4) & 0x0F}{byte & 0x0F}" for byte in data]
    if len(parts) >= 6:
        return f"20{parts[0]}-{parts[1]}-{parts[2]} {parts[3]}:{parts[4]}:{parts[5]}"
    return " ".join(parts)


def _decode_tbcd_timezone(data: bytes) -> str:
    if not data:
        raise TransformError("hex_decode: timezone tbcd_quarter_hour codec requires at least 1 byte")
    first = data[0]
    low = first & 0x0F
    high = (first >> 4) & 0x0F
    negative = bool(low & 0x08)
    tens = low & 0x07
    units = high
    if tens > 9 or units > 9:
        raise TransformError("hex_decode: invalid tbcd_quarter_hour timezone value")
    quarter_hours = tens * 10 + units
    total_minutes = quarter_hours * 15
    sign = "-" if negative else "+"
    result = f"UTC{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"
    if len(data) > 1:
        result += f" DST={data[1]}"
    return result


def _decode_packed_ip(data: bytes) -> str:
    n = len(data)
    if n == 4:
        return socket.inet_ntoa(data)
    if n == 16:
        return socket.inet_ntop(socket.AF_INET6, data)
    raise TransformError("hex_decode: packed IP codec expects 4 or 16 bytes")


def _decode_bit_flags(
    raw_hex: str,
    bit_length: int | None,
    mapping: dict[int, str],
    output: str | None,
    *,
    data: bytes | None = None,
):
    if data is None:
        data = bytes.fromhex(raw_hex)
    total_bits = len(data) * 8
    if bit_length is None:
        bit_length = total_bits
    if bit_length < 0:
        raise TransformError("hex_decode: bit_length_field must be >= 0")
    if bit_length > total_bits:
        raise TransformError("hex_decode: bit_length_field exceeds available bits")

    indexes: list[int] = []
    for index in range(bit_length):
        byte_index = index >> 3
        bit_index = 7 - (index & 7)
        if data[byte_index] & (1 << bit_index):
            indexes.append(index)

    mode = output or ("names" if mapping else "indexes")
    if mode not in {"names", "indexes", "both"}:
        raise TransformError("hex_decode: bit_flags output must be names, indexes, or both")

    names = [mapping[index] for index in indexes if index in mapping]
    if mode == "indexes":
        return indexes
    if mode == "both":
        return {"indexes": indexes, "names": names}
    return names if mapping else indexes


def _decode_value(
    raw_hex: str,
    decode_as: str,
    fmt: str | None,
    bit_length: int | None = None,
    mapping: dict[int, str] | None = None,
    output: str | None = None,
):
    if decode_as == "hex":
        return raw_hex
    data = bytes.fromhex(raw_hex)
    if decode_as == "digits" and fmt == "tbcd":
        return _decode_tbcd(data)
    if decode_as == "ip" and fmt == "packed":
        return _decode_packed_ip(data)
    if decode_as == "text":
        encoding = fmt or "utf8"
        if encoding == "utf8":
            return data.decode("utf-8")
        if encoding == "latin1":
            return data.decode("latin-1")
        raise TransformError(f"hex_decode: unsupported text format {encoding!r}")
    if decode_as == "timestamp" and fmt == "bcd_semi_octet":
        return _decode_bcd_timestamp(data)
    if decode_as == "timezone" and fmt == "tbcd_quarter_hour":
        return _decode_tbcd_timezone(data)
    if decode_as == "bit_flags":
        return _decode_bit_flags(raw_hex, bit_length, mapping or {}, output, data=data)
    raise TransformError(
        f"hex_decode: unsupported decode pair decode_as={decode_as!r}, format={fmt!r}"
    )


@register_transform("hex_decode")
class HexDecodeTransform(BaseTransform):
    """Decode hex-string leaves heuristically or via explicit field-path overrides.

    Override paths are dict-key based (`a.b.c`). List indexes are intentionally unsupported;
    list members inherit the parent list path when traversed.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.mode: str = config.get("mode", "utf8_or_hex")
        self.preserve_original: bool = bool(config.get("preserve_original", False))
        self.original_suffix: str = config.get("original_suffix", "_hex")
        self.exact_overrides: dict[str, dict[str, Any]] = {}
        self.pattern_overrides: list[tuple[str, dict[str, Any]]] = []
        for item in config.get("overrides", []):
            override = {
                "decode_as": item["decode_as"],
                "format": item.get("format"),
                "bit_length_field": item.get("bit_length_field"),
                "mapping": item.get("mapping", {}),
                "output": item.get("output"),
            }
            path = item["path"]
            if has_path_pattern(path):
                self.pattern_overrides.append((path, override))
            else:
                self.exact_overrides[path] = override

        if self.mode not in {"hex", "utf8_or_hex", "latin1_or_hex"}:
            raise TransformError("hex_decode: mode must be hex, utf8_or_hex, or latin1_or_hex")

        self._flat_hex_mode: bool = (
            self.mode == "hex"
            and not self.pattern_overrides
            and all("." not in path for path in self.exact_overrides)
        )
        self._flat_override_items: tuple[tuple[str, dict[str, Any], str], ...] = tuple(
            (key, ov, f"{key}{self.original_suffix}")
            for key, ov in self.exact_overrides.items()
        )

    def apply(self, records: list[dict]) -> list[dict]:
        if self._flat_hex_mode:
            override_items = self._flat_override_items
            if not override_items:
                return [dict(record) for record in records]
            preserve_original = self.preserve_original
            hex_match = _HEX_RE.match
            decode_value = _decode_value
            resolve_bit_length = self._resolve_bit_length
            transform_list = self._transform_list
            out: list[dict] = []
            append = out.append
            for record in records:
                result = dict(record)
                for key, override, shadow_key in override_items:
                    if key not in result:
                        continue
                    val = result[key]
                    vt = type(val)
                    if vt is str or isinstance(val, str):
                        if val and (len(val) & 1) == 0 and hex_match(val) is not None:
                            bit_length = (
                                resolve_bit_length(override, record)
                                if override["bit_length_field"]
                                else None
                            )
                            result[key] = decode_value(
                                val,
                                override["decode_as"],
                                override["format"],
                                bit_length=bit_length,
                                mapping=override["mapping"],
                                output=override["output"],
                            )
                            if preserve_original:
                                result[shadow_key] = val
                    elif vt is list or isinstance(val, list):
                        result[key] = transform_list(val, key, record)
                append(result)
            return out

        return [self._transform_mapping(record, "", record) for record in records]

    def _resolve_bit_length(self, override: dict[str, Any], root: dict[str, Any]) -> int | None:
        bit_length_field = override.get("bit_length_field")
        if not bit_length_field:
            return None
        found, value = get_path(root, bit_length_field)
        if not found:
            raise TransformError(
                f"hex_decode: bit_length_field '{bit_length_field}' not found"
            )
        if not isinstance(value, int):
            raise TransformError(
                f"hex_decode: bit_length_field '{bit_length_field}' must be an int"
            )
        return value

    def _maybe_decode(self, value: Any, path: str, root: dict[str, Any]):
        if type(value) is not str and not isinstance(value, str):
            return value, False
        if not value or (len(value) & 1) != 0 or _HEX_RE.match(value) is None:
            return value, False

        override = self.exact_overrides.get(path)
        if override is None and self.pattern_overrides:
            override = next(
                (candidate for pattern, candidate in self.pattern_overrides
                 if path_matches_pattern(path, pattern)),
                None,
            )
        if override is not None:
            bit_length = (
                self._resolve_bit_length(override, root)
                if override.get("bit_length_field")
                else None
            )
            return _decode_value(
                value,
                override["decode_as"],
                override.get("format"),
                bit_length=bit_length,
                mapping=override.get("mapping", {}),
                output=override.get("output"),
            ), True

        if self.mode == "hex":
            return value, False

        decoded = _decode_text(bytes.fromhex(value), self.mode)
        if decoded is None:
            return value, False
        return decoded, True

    def _transform_mapping(self, data: dict[str, Any], prefix: str, root: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        preserve_original = self.preserve_original
        original_suffix = self.original_suffix
        maybe_decode = self._maybe_decode
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else key
            vt = type(value)
            if vt is dict or isinstance(value, dict):
                result[key] = self._transform_mapping(value, path, root)
                continue
            if vt is list or isinstance(value, list):
                result[key] = self._transform_list(value, path, root)
                continue
            decoded, changed = maybe_decode(value, path, root)
            result[key] = decoded
            if preserve_original and changed:
                result[f"{key}{original_suffix}"] = value
        return result

    def _transform_list(self, values: list[Any], prefix: str, root: dict[str, Any]) -> list[Any]:
        result: list[Any] = []
        append = result.append
        maybe_decode = self._maybe_decode
        for value in values:
            vt = type(value)
            if vt is dict or isinstance(value, dict):
                append(self._transform_mapping(value, prefix, root))
                continue
            if vt is list or isinstance(value, list):
                append(self._transform_list(value, prefix, root))
                continue
            decoded, _ = maybe_decode(value, prefix, root)
            append(decoded)
        return result
