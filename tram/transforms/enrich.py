"""Enrich transform — left-join records with a static lookup file."""

from __future__ import annotations

import csv
import io
import json
import logging
from pathlib import Path

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

logger = logging.getLogger(__name__)


def _load_lookup(path: str, fmt: str, lookup_key: str) -> dict[str, dict]:
    """Load lookup file into a dict keyed by lookup_key value."""
    p = Path(path)
    if not p.exists():
        logger.warning("enrich: lookup file not found: %s — enrichment skipped (empty table)", path)
        return {}

    raw = p.read_text(encoding="utf-8")

    if fmt == "json":
        data = json.loads(raw)
        if not isinstance(data, list):
            raise TransformError("enrich: JSON lookup file must contain a list of objects")
        rows = data
    elif fmt == "csv":
        reader = csv.DictReader(io.StringIO(raw))
        rows = [dict(r) for r in reader]
    else:
        raise TransformError(f"enrich: unsupported lookup_format '{fmt}'. Use 'csv' or 'json'")

    table: dict[str, dict] = {}
    for row in rows:
        key_val = row.get(lookup_key)
        if key_val is not None:
            table[str(key_val)] = row

    logger.debug(
        "Loaded lookup file",
        extra={"filepath": path, "rows": len(table), "key": lookup_key},
    )
    return table


@register_transform("enrich")
class EnrichTransform(BaseTransform):
    """Left-join each record with a static lookup file loaded once at init.

    Lookup file is read from disk at pipeline startup (not on each apply call).

    Config keys:
        lookup_file    (str, required)        Path to lookup file.
        lookup_format  (str, default "csv")   "csv" or "json".
        join_key       (str, required)        Field in records to join on.
        lookup_key     (str, optional)        Field in lookup file (defaults to join_key).
        add_fields     (list[str], optional)  Fields to copy from lookup row.
                                              Copies all fields if omitted.
        prefix         (str, default "")      Prefix added to copied field names.
        on_miss        (str, default "keep")  "keep" | "null_fields" — behaviour when
                                              no lookup row matches.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.join_key: str = config["join_key"]
        self.lookup_key: str = config.get("lookup_key") or self.join_key
        self.add_fields: list[str] | None = config.get("add_fields")
        self.prefix: str = config.get("prefix", "")
        self.on_miss: str = config.get("on_miss", "keep")
        fmt: str = config.get("lookup_format", "csv")
        self._table: dict[str, dict] = _load_lookup(
            config["lookup_file"], fmt, self.lookup_key
        )
        # Pre-compute (source_field, prefixed_target_field) pairs once at init.
        self._add_field_pairs: tuple[tuple[str, str], ...] | None = (
            tuple((f, f"{self.prefix}{f}") for f in self.add_fields)
            if self.add_fields
            else None
        )
        self._null_miss_dict: dict[str, None] | None = (
            {dest: None for _, dest in self._add_field_pairs}
            if self.on_miss == "null_fields" and self._add_field_pairs
            else None
        )

    def apply(self, records: list[dict]) -> list[dict]:
        table = self._table
        join_key = self.join_key
        lookup_key = self.lookup_key
        prefix = self.prefix
        add_field_pairs = self._add_field_pairs
        null_miss_dict = self._null_miss_dict

        result: list[dict] = []
        append = result.append
        for record in records:
            new_record = dict(record)
            join_val = record.get(join_key)
            if join_val is not None:
                lookup_row = table.get(join_val if type(join_val) is str else str(join_val))
            else:
                lookup_row = None

            if lookup_row is None:
                if null_miss_dict is not None:
                    new_record.update(null_miss_dict)
            elif add_field_pairs is not None:
                for src, dest in add_field_pairs:
                    if src in lookup_row:
                        new_record[dest] = lookup_row[src]
            elif prefix:
                for k, v in lookup_row.items():
                    if k != lookup_key:
                        new_record[f"{prefix}{k}"] = v
            else:
                for k, v in lookup_row.items():
                    if k != lookup_key:
                        new_record[k] = v

            append(new_record)
        return result
