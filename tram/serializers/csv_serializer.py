"""CSV serializer."""

from __future__ import annotations

import csv
import io

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer


@register_serializer("csv")
class CsvSerializer(BaseSerializer):
    """Serialize/deserialize CSV data."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.delimiter: str = config.get("delimiter", ",")
        self.has_header: bool = config.get("has_header", True)
        self.quotechar: str = config.get("quotechar", '"')

    def parse(self, data: bytes) -> list[dict]:
        try:
            text = data.decode("utf-8-sig")  # handle BOM
            reader = csv.reader(
                io.StringIO(text),
                delimiter=self.delimiter,
                quotechar=self.quotechar,
            )
            if not self.has_header:
                return [{f"field_{i}": v for i, v in enumerate(row)} for row in reader]

            header = next(reader, None)
            if header is None:
                return []
            n_fields = len(header)
            records: list[dict] = []
            append = records.append
            for row in reader:
                if not row:
                    continue
                n_row = len(row)
                if n_row == n_fields:
                    append(dict(zip(header, row)))
                elif n_row < n_fields:
                    rec = dict(zip(header, row))
                    for k in header[n_row:]:
                        rec[k] = None
                    append(rec)
                else:
                    rec = dict(zip(header, row[:n_fields]))
                    rec[None] = row[n_fields:]
                    append(rec)
            return records
        except Exception as exc:
            raise SerializerError(f"CSV parse error: {exc}") from exc

    def serialize(self, records: list[dict]) -> bytes:
        if not records:
            return b""
        try:
            buf = io.StringIO()
            fieldnames = list(records[0].keys())
            writer = csv.writer(
                buf,
                delimiter=self.delimiter,
                quotechar=self.quotechar,
            )
            if self.has_header:
                writer.writerow(fieldnames)
            writer.writerows([r.get(f, "") for f in fieldnames] for r in records)
            return buf.getvalue().encode("utf-8")
        except Exception as exc:
            raise SerializerError(f"CSV serialize error: {exc}") from exc
