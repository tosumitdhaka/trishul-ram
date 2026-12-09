"""CSV serializer."""

from __future__ import annotations

import csv
import io
import operator
from collections.abc import Iterator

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
                col_names: list[str] = []
                records_nh: list[dict] = []
                append_nh = records_nh.append
                _dict = dict
                _zip = zip
                for row in reader:
                    n_row = len(row)
                    if n_row > len(col_names):
                        col_names.extend(f"field_{i}" for i in range(len(col_names), n_row))
                    append_nh(_dict(_zip(col_names, row)))
                return records_nh

            header = next(reader, None)
            if header is None:
                return []
            n_fields = len(header)
            records: list[dict] = []
            append = records.append
            _dict = dict
            _zip = zip
            for row in reader:
                if not row:
                    continue
                n_row = len(row)
                if n_row == n_fields:
                    append(_dict(_zip(header, row)))
                elif n_row < n_fields:
                    rec = _dict(_zip(header, row))
                    for k in header[n_row:]:
                        rec[k] = None
                    append(rec)
                else:
                    rec = _dict(_zip(header, row[:n_fields]))
                    rec[None] = row[n_fields:]
                    append(rec)
            return records
        except Exception as exc:
            raise SerializerError(f"CSV parse error: {exc}") from exc

    def parse_chunks(self, data: bytes, record_chunk_size: int) -> Iterator[list[dict]]:
        if record_chunk_size <= 0:
            yield self.parse(data)
            return

        try:
            text_stream = io.TextIOWrapper(
                io.BytesIO(data), encoding="utf-8-sig", newline=""
            )
            reader = csv.reader(
                text_stream,
                delimiter=self.delimiter,
                quotechar=self.quotechar,
            )
            _dict = dict
            _zip = zip
            chunk: list[dict] = []
            append = chunk.append

            if not self.has_header:
                col_names: list[str] = []
                for row in reader:
                    n_row = len(row)
                    if n_row > len(col_names):
                        col_names.extend(f"field_{i}" for i in range(len(col_names), n_row))
                    append(_dict(_zip(col_names, row)))
                    if len(chunk) >= record_chunk_size:
                        yield chunk
                        chunk = []
                        append = chunk.append
                if chunk:
                    yield chunk
                return

            header = next(reader, None)
            if header is None:
                return
            n_fields = len(header)
            for row in reader:
                if not row:
                    continue
                n_row = len(row)
                if n_row == n_fields:
                    append(_dict(_zip(header, row)))
                elif n_row < n_fields:
                    rec = _dict(_zip(header, row))
                    for k in header[n_row:]:
                        rec[k] = None
                    append(rec)
                else:
                    rec = _dict(_zip(header, row[:n_fields]))
                    rec[None] = row[n_fields:]
                    append(rec)
                if len(chunk) >= record_chunk_size:
                    yield chunk
                    chunk = []
                    append = chunk.append
            if chunk:
                yield chunk
        except SerializerError:
            raise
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
            n_fields = len(fieldnames)
            if n_fields > 1:
                getter = operator.itemgetter(*fieldnames)
                try:
                    rows = list(map(getter, records))
                except KeyError:
                    writer.writerows([r.get(f, "") for f in fieldnames] for r in records)
                else:
                    writer.writerows(rows)
            elif n_fields == 1:
                f0 = fieldnames[0]
                writer.writerows((r.get(f0, ""),) for r in records)
            else:
                writer.writerows(() for _ in records)
            return buf.getvalue().encode("utf-8")
        except Exception as exc:
            raise SerializerError(f"CSV serialize error: {exc}") from exc
