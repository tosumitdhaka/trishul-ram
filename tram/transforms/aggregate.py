"""Aggregate transform — groupby + sum/avg/min/max/count across records."""

from __future__ import annotations

from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

_SUPPORTED_OPS = {"sum", "avg", "min", "max", "count", "first", "last"}
_NUMERIC = (int, float)


@register_transform("aggregate")
class AggregateTransform(BaseTransform):
    """Group records by key field(s) and compute aggregate functions.

    The entire input batch is collapsed into one output record per group.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.group_by: list[str] = list(config.get("group_by", []))
        raw_ops = config.get("operations", {})
        if not raw_ops:
            raise TransformError("aggregate: 'operations' dict is required")
        self.operations: dict[str, tuple[str, str]] = self._parse_ops(raw_ops)
        self._op_list: tuple[tuple[str, str, str], ...] = tuple(
            (out_field, op, src_field)
            for out_field, (op, src_field) in self.operations.items()
        )

    def _parse_ops(self, raw: dict) -> dict[str, tuple[str, str]]:
        parsed = {}
        for out_field, spec in raw.items():
            if isinstance(spec, str) and ":" in spec:
                op, src_field = spec.split(":", 1)
            elif isinstance(spec, dict):
                op = spec["op"]
                src_field = spec.get("field", out_field)
            else:
                raise TransformError(
                    f"aggregate: invalid operation spec for '{out_field}': {spec!r}. "
                    f"Use 'op:field' string or {{op: ..., field: ...}} dict."
                )
            op = op.strip().lower()
            if op not in _SUPPORTED_OPS:
                raise TransformError(
                    f"aggregate: unsupported operation '{op}'. Supported: {sorted(_SUPPORTED_OPS)}"
                )
            parsed[out_field] = (op, src_field.strip())
        return parsed

    def _group_key(self, record: dict) -> tuple:
        return tuple(record.get(k) for k in self.group_by)

    def apply(self, records: list[dict]) -> list[dict]:
        if not records:
            return []

        group_by = self.group_by
        n_gb = len(group_by)
        gb0 = group_by[0] if n_gb == 1 else ""
        op_list = self._op_list
        n_ops = len(op_list)

        # Streaming O(1)-memory accumulators per group (avoids materializing all
        # values per group and running list comprehensions at finalization).
        groups: dict[Any, list[Any]] = {}
        group_meta: dict[Any, dict] = {}

        for record in records:
            if n_gb == 0:
                key: Any = ()
            elif n_gb == 1:
                key = record.get(gb0)
            else:
                key = tuple(record.get(k) for k in group_by)

            acc_list = groups.get(key)
            if acc_list is None:
                acc_list = []
                for _out_field, op, _src_field in op_list:
                    if op in ("sum", "avg"):
                        acc_list.append([0, 0])
                    elif op == "count":
                        acc_list.append([0])
                    else:
                        acc_list.append([None, False])
                groups[key] = acc_list
                if n_gb == 0:
                    group_meta[key] = {}
                elif n_gb == 1:
                    group_meta[key] = {gb0: key}
                else:
                    group_meta[key] = {k: record.get(k) for k in group_by}

            for i in range(n_ops):
                _out_field, op, src_field = op_list[i]
                val = record.get(src_field)
                slot = acc_list[i]
                if op == "sum" or op == "avg":
                    if val is not None and isinstance(val, _NUMERIC):
                        slot[0] += val
                        slot[1] += 1
                elif op == "min":
                    if val is not None and isinstance(val, _NUMERIC):
                        if not slot[1] or val < slot[0]:
                            slot[0] = val
                            slot[1] = True
                elif op == "max":
                    if val is not None and isinstance(val, _NUMERIC):
                        if not slot[1] or val > slot[0]:
                            slot[0] = val
                            slot[1] = True
                elif op == "count":
                    if val is not None:
                        slot[0] += 1
                elif op == "first":
                    if not slot[1]:
                        slot[0] = val
                        slot[1] = True
                elif op == "last":
                    slot[0] = val
                    slot[1] = True

        result: list[dict] = []
        append = result.append
        for key, acc_list in groups.items():
            out_record = dict(group_meta[key])
            for i in range(n_ops):
                out_field, op, _src_field = op_list[i]
                slot = acc_list[i]
                if op == "sum":
                    out_record[out_field] = slot[0] if slot[1] else None
                elif op == "avg":
                    out_record[out_field] = (slot[0] / slot[1]) if slot[1] else None
                elif op == "min" or op == "max":
                    out_record[out_field] = slot[0] if slot[1] else None
                elif op == "count":
                    out_record[out_field] = slot[0]
                else:
                    out_record[out_field] = slot[0] if slot[1] else None
            append(out_record)

        return result
