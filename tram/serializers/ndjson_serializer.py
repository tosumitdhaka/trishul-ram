"""NDJSON (Newline-Delimited JSON) serializer — one JSON object per line."""

from __future__ import annotations

import json

try:
    import orjson as _orjson
except ImportError:  # pragma: no cover - fallback exercised in tests via monkeypatch
    _orjson = None  # type: ignore[assignment]

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer


@register_serializer("ndjson")
class NdjsonSerializer(BaseSerializer):
    """Newline-Delimited JSON (JSON Lines) serializer."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.ensure_ascii: bool = config.get("ensure_ascii", False)
        self.strict: bool = config.get("strict", False)
        self.newline: str = config.get("newline", "\n")
        self._newline_bytes: bytes = self.newline.encode("utf-8")

    def parse(self, data: bytes) -> list[dict]:
        records: list[dict] = []
        append = records.append
        if _orjson is not None:
            loads = _orjson.loads
            for lineno, raw_line in enumerate(data.splitlines(), start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = loads(line)
                except Exception as exc:
                    raise SerializerError(
                        f"NDJSON parse error on line {lineno}: {exc}"
                    ) from exc
                if type(obj) is dict:
                    append(obj)
                else:
                    self._append_parsed(obj, lineno, records)
            return records

        try:
            text = data.decode("utf-8")
        except Exception as exc:
            raise SerializerError(f"NDJSON decode error: {exc}") from exc

        loads_std = json.loads
        for lineno, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = loads_std(line)
            except json.JSONDecodeError as exc:
                raise SerializerError(
                    f"NDJSON parse error on line {lineno}: {exc}"
                ) from exc
            if type(obj) is dict:
                append(obj)
            else:
                self._append_parsed(obj, lineno, records)

        return records

    def _append_parsed(self, obj: object, lineno: int, records: list[dict]) -> None:
        if isinstance(obj, dict):
            records.append(obj)
        elif isinstance(obj, list):
            if self.strict:
                raise SerializerError(
                    f"NDJSON strict mode: line {lineno} is a JSON array, expected object"
                )
            for item in obj:
                records.append(item if isinstance(item, dict) else {"_value": item})
        else:
            if self.strict:
                raise SerializerError(
                    f"NDJSON strict mode: line {lineno} is a scalar, expected object"
                )
            records.append({"_value": obj})

    def serialize(self, records: list[dict]) -> bytes:
        if _orjson is not None:
            dumps = _orjson.dumps
            ensure_ascii = self.ensure_ascii
            byte_lines: list[bytes] = []
            append = byte_lines.append
            if not ensure_ascii:
                for record in records:
                    try:
                        append(dumps(record))
                    except Exception as exc:
                        raise SerializerError(f"NDJSON serialize error: {exc}") from exc
            else:
                for record in records:
                    try:
                        line_bytes = dumps(record)
                        if not line_bytes.isascii():
                            line_bytes = json.dumps(record, ensure_ascii=True).encode("utf-8")
                        append(line_bytes)
                    except Exception as exc:
                        raise SerializerError(f"NDJSON serialize error: {exc}") from exc
            try:
                return self._newline_bytes.join(byte_lines)
            except Exception as exc:
                raise SerializerError(f"NDJSON encode error: {exc}") from exc

        lines = []
        append_str = lines.append
        ensure_ascii = self.ensure_ascii
        dumps_std = json.dumps
        for record in records:
            try:
                append_str(dumps_std(record, ensure_ascii=ensure_ascii))
            except Exception as exc:
                raise SerializerError(f"NDJSON serialize error: {exc}") from exc
        try:
            return self.newline.join(lines).encode("utf-8")
        except Exception as exc:
            raise SerializerError(f"NDJSON encode error: {exc}") from exc
