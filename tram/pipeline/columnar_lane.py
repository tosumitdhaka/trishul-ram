"""Zero-dict pyarrow.compute columnar fast lane (v1.10.3 Wave 4).

When a batch pipeline transforms CSV or Parquet payloads into CSV or Parquet
output using only flat columnar-safe transforms (``project``, ``rename``,
``drop``, ``cast``, ``limit``, and simple numeric/string comparison ``filter``
expressions), with no DLQ, no ``record_chunk_size``, and only eligible ``local``
sinks (no sink conditions, sink transforms, per-sink serializer overrides, or
record-field filename templates), this module executes directly on
``pyarrow.Table`` via ``pyarrow.csv`` / ``pyarrow.parquet`` and
``pyarrow.compute`` — completely bypassing Python ``dict`` allocation and
``.to_pylist()``.

On any unsupported construct, type mismatch, malformed input, or missing
``pyarrow`` installation, :func:`try_process_chunk` returns ``None`` before
mutating ``ctx``, ``stats``, or ``delivery`` so the executor transparently
falls back to the standard row-based path with 100% parity.
"""

from __future__ import annotations

import ast
import csv
import io
import logging
import time
from typing import TYPE_CHECKING, Any

from tram.connectors.file_sink_common import extract_field_paths
from tram.core.exceptions import TramError
from tram.pipeline.byte_passthrough import _write_sinks
from tram.pipeline.executor import _source_unit_key
from tram.serializers.csv_serializer import CsvSerializer
from tram.serializers.parquet_serializer import ParquetSerializer

if TYPE_CHECKING:
    from tram.models.pipeline import PipelineConfig

logger = logging.getLogger(__name__)

_ELIGIBLE_SINK_TYPES = frozenset({"local"})
_FILE_TEMPLATE_ATTRS = ("filename_template", "key_template", "blob_template")
_SUPPORTED_SERIALIZER_TYPES = frozenset({"csv", "parquet"})
_SUPPORTED_CAST_TYPES = frozenset({"str", "int", "float", "bool"})
_SUPPORTED_CMP_OPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
)
_BOOL_TRUTHY = ("true", "1", "yes", "on")


class _ColumnarFallback(Exception):
    """Internal signal to fall back transparently to the row-based path."""


def _is_flat_name(name: Any) -> bool:
    return isinstance(name, str) and bool(name) and "." not in name and "[" not in name


def _extract_literal(node: ast.AST) -> tuple[bool, Any]:
    """Return ``(True, value)`` when *node* is a simple literal constant."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, str, bool)) or node.value is None:
            return True, node.value
        return False, None
    if isinstance(node, ast.Name) and node.id in ("True", "False", "None"):
        return True, {"True": True, "False": False, "None": None}[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        ok, val = _extract_literal(node.operand)
        if ok and isinstance(val, (int, float)) and not isinstance(val, bool):
            return True, (-val if isinstance(node.op, ast.USub) else +val)
    return False, None


def _extract_literal_container(node: ast.AST) -> tuple[bool, list[Any]]:
    """Return ``(True, list_of_values)`` for a constant tuple/list/set."""
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        vals: list[Any] = []
        for elt in node.elts:
            ok, val = _extract_literal(elt)
            if not ok:
                return False, []
            vals.append(val)
        return True, vals
    return False, []


def _is_columnar_filter_ast(node: ast.AST) -> bool:
    """Validate that a filter AST uses only columnar-safe comparisons & booleans."""
    if isinstance(node, ast.Expression):
        return _is_columnar_filter_ast(node.body)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
        return all(_is_columnar_filter_ast(v) for v in node.values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _is_columnar_filter_ast(node.operand)
    if isinstance(node, ast.Compare):
        if not node.ops or not all(isinstance(op, _SUPPORTED_CMP_OPS) for op in node.ops):
            return False
        operands = [node.left, *node.comparators]
        for idx, op in enumerate(node.ops):
            lhs = operands[idx]
            rhs = operands[idx + 1]
            if isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(lhs, ast.Name):
                    return False
                ok_set, _ = _extract_literal_container(rhs)
                if not ok_set:
                    return False
            else:
                lhs_is_col = isinstance(lhs, ast.Name) and lhs.id not in ("True", "False", "None")
                rhs_is_col = isinstance(rhs, ast.Name) and rhs.id not in ("True", "False", "None")
                lhs_is_lit, _ = _extract_literal(lhs)
                rhs_is_lit, _ = _extract_literal(rhs)
                if not ((lhs_is_col or lhs_is_lit) and (rhs_is_col or rhs_is_lit)):
                    return False
                if not (lhs_is_col or rhs_is_col):
                    return False
        return True
    return False


def _transform_cfg_columnar_safe(t_cfg) -> bool:
    """Return True when a single TransformConfig is supported by columnar_lane."""
    t_type = getattr(t_cfg, "type", None)
    if t_type == "project":
        fields = getattr(t_cfg, "fields", None)
        if not isinstance(fields, dict) or not fields:
            return False
        return all(_is_flat_name(dst) and _is_flat_name(src) for dst, src in fields.items())
    if t_type == "rename":
        fields = getattr(t_cfg, "fields", None)
        if not isinstance(fields, dict):
            return False
        return all(_is_flat_name(old) and _is_flat_name(new) for old, new in fields.items())
    if t_type == "drop":
        fields = getattr(t_cfg, "fields", None)
        if not isinstance(fields, list):
            return False
        return all(_is_flat_name(f) for f in fields)
    if t_type == "cast":
        fields = getattr(t_cfg, "fields", None)
        if not isinstance(fields, dict):
            return False
        return all(
            _is_flat_name(col) and target in _SUPPORTED_CAST_TYPES
            for col, target in fields.items()
        )
    if t_type == "limit":
        count = getattr(t_cfg, "count", None)
        return isinstance(count, int) and count > 0
    if t_type == "filter":
        condition = getattr(t_cfg, "condition", None)
        if not isinstance(condition, str) or not condition.strip():
            return False
        try:
            tree = ast.parse(condition, mode="eval")
        except SyntaxError:
            return False
        return _is_columnar_filter_ast(tree)
    return False


def columnar_lane_eligible(
    config: PipelineConfig, *, record_chunk_size: int | None = None
) -> bool:
    """Return True when *config* can execute on the pyarrow columnar fast lane."""
    if record_chunk_size:
        return False
    if config.dlq is not None:
        return False
    if not config.sinks:
        return False
    if getattr(config, "batch_size", None) is not None:
        return False

    ser_in = config.serializer_in
    ser_out = config.serializer_out
    if ser_in.type not in _SUPPORTED_SERIALIZER_TYPES:
        return False
    if ser_out is None or ser_out.type not in _SUPPORTED_SERIALIZER_TYPES:
        return False
    if ser_in.type == "csv" and not getattr(ser_in, "has_header", True):
        return False
    if ser_out.type == "csv" and getattr(ser_out, "quotechar", '"') != '"':
        return False

    for sink in config.sinks:
        if sink.type not in _ELIGIBLE_SINK_TYPES:
            return False
        if getattr(sink, "transforms", None):
            return False
        if getattr(sink, "condition", None):
            return False
        if getattr(sink, "serializer_out", None) is not None:
            return False
        for attr in _FILE_TEMPLATE_ATTRS:
            template = getattr(sink, attr, None)
            if isinstance(template, str) and extract_field_paths(template):
                return False

    return all(_transform_cfg_columnar_safe(t_cfg) for t_cfg in config.transforms)


def _flatten_transforms(transforms: list) -> list:
    """Unwrap any FusedTransformStage back into its underlying original transforms."""
    flat: list = []
    for t in transforms:
        originals = getattr(t, "originals", None)
        if originals is not None:
            flat.extend(originals)
        else:
            flat.append(t)
    return flat


def _csv_has_content(data: bytes, start: int = 0) -> bool:
    """Test exactly the bytes.strip() whitespace set, without copying the payload.

    Ordinary CSV starts a header/record with a non-whitespace byte. For
    unusual whitespace-padded inputs, bound temporary slices and keep the
    scan in the built-in bytes implementation.
    """
    end = len(data)
    if start >= end:
        return False
    whitespace = b" \t\n\r\v\f"
    if data[start] not in whitespace or data[-1] not in whitespace:
        return True
    block = 64 * 1024
    return any(data[i : i + block].strip() for i in range(start, end, block))


def _read_table(raw_bytes: bytes, serializer_in, pa, pacsv, pq):
    """Decode *raw_bytes* into a ``pyarrow.Table`` without ``.to_pylist()``."""
    if isinstance(serializer_in, ParquetSerializer):
        return pq.read_table(io.BytesIO(raw_bytes))

    if isinstance(serializer_in, CsvSerializer):
        if not serializer_in.has_header:
            raise _ColumnarFallback("CSV without header")
        if not raw_bytes:
            return pa.table({})
        # Strip UTF-8 BOM if present so first column name matches CsvSerializer.
        data = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
        if not _csv_has_content(data):
            return pa.table({})
        # Extract header column names so every CSV column is read as string,
        # preserving exact CsvSerializer string semantics (e.g. leading zeros,
        # explicit cast before numeric compare).
        first_nl = data.find(b"\n")
        header_line = (data if first_nl == -1 else data[:first_nl]).decode("utf-8")
        header_rows = list(
            csv.reader(
                [header_line],
                delimiter=serializer_in.delimiter,
                quotechar=serializer_in.quotechar,
            )
        )
        if not header_rows or not header_rows[0]:
            return pa.table({})
        header = header_rows[0]
        if len(set(header)) != len(header):
            raise _ColumnarFallback("Duplicate CSV column names")
        # Header-only CSV (no data rows).
        if first_nl == -1 or not _csv_has_content(data, first_nl + 1):
            return pa.table({col: pa.array([], type=pa.string()) for col in header})
        parse_opts = pacsv.ParseOptions(
            delimiter=serializer_in.delimiter,
            quote_char=serializer_in.quotechar,
        )
        convert_opts = pacsv.ConvertOptions(
            column_types={col: pa.string() for col in header},
            strings_can_be_null=False,
            null_values=[],
            auto_dict_encode=False,
        )
        return pacsv.read_csv(
            io.BytesIO(data),
            parse_options=parse_opts,
            convert_options=convert_opts,
        )

    raise _ColumnarFallback("Unsupported input serializer")


def _write_table(table, serializer_out, pa, pacsv, pc, pq) -> bytes:
    """Encode ``pyarrow.Table`` directly to CSV or Parquet bytes."""
    if table.num_rows == 0:
        return b""

    if isinstance(serializer_out, ParquetSerializer):
        buf = io.BytesIO()
        compression = (
            serializer_out.compression if serializer_out.compression != "none" else None
        )
        pq.write_table(table, buf, compression=compression)
        return buf.getvalue()

    if isinstance(serializer_out, CsvSerializer):
        if serializer_out.quotechar != '"':
            raise _ColumnarFallback("Custom output quotechar")
        # Normalize boolean ("True"/"False") and whole-number float ("39.0")
        # columns in C++ SIMD for exact string parity with Python csv.writer.
        out_table = table
        bool_indices = [
            i for i, field in enumerate(out_table.schema) if pa.types.is_boolean(field.type)
        ]
        float_indices = [
            i for i, field in enumerate(out_table.schema) if pa.types.is_floating(field.type)
        ]
        if bool_indices or float_indices:
            cols = [out_table.column(i) for i in range(out_table.num_columns)]
            for idx in bool_indices:
                cols[idx] = pc.if_else(cols[idx], "True", "False")
            for idx in float_indices:
                col = cols[idx]
                as_str = pc.cast(col, pa.string())
                needs_dot_zero = pc.and_(
                    pc.is_finite(col),
                    pc.invert(pc.match_substring_regex(as_str, r"[.eE]")),
                )
                cols[idx] = pc.if_else(
                    needs_dot_zero,
                    pc.binary_join_element_wise(as_str, ".0", ""),
                    as_str,
                )
            out_table = pa.table(cols, names=out_table.column_names)
        buf = io.BytesIO()
        write_opts = pacsv.WriteOptions(
            include_header=serializer_out.has_header,
            delimiter=serializer_out.delimiter,
            quoting_style="needed",
        )
        pacsv.write_csv(out_table, buf, write_options=write_opts)
        return buf.getvalue()

    raise _ColumnarFallback("Unsupported output serializer")


def _is_numeric_arrow_type(arrow_type, pa) -> bool:
    return pa.types.is_integer(arrow_type) or pa.types.is_floating(arrow_type)


def _check_cmp_type_compatible(col_type, lit_val: Any, op: ast.cmpop, pa) -> None:
    """Verify Arrow comparison matches Python comparison semantics."""
    if lit_val is None:
        if not isinstance(op, (ast.Eq, ast.NotEq)):
            raise _ColumnarFallback("Ordering comparison with None")
        return
    if isinstance(lit_val, bool):
        if not pa.types.is_boolean(col_type):
            raise _ColumnarFallback("Bool vs non-bool comparison")
        return
    if isinstance(lit_val, (int, float)):
        if not _is_numeric_arrow_type(col_type, pa):
            raise _ColumnarFallback("Numeric literal vs non-numeric column")
        return
    if isinstance(lit_val, str):
        if not (pa.types.is_string(col_type) or pa.types.is_large_string(col_type)):
            raise _ColumnarFallback("String literal vs non-string column")
        return
    raise _ColumnarFallback("Unsupported literal type")


def _eval_cmp_pair(lhs_node: ast.AST, op: ast.cmpop, rhs_node: ast.AST, table, pa, pc):
    """Evaluate one comparison node into a boolean Arrow array."""
    if isinstance(op, (ast.In, ast.NotIn)):
        if not isinstance(lhs_node, ast.Name) or lhs_node.id not in table.column_names:
            raise _ColumnarFallback("Missing column in 'in' filter")
        col = table[lhs_node.id]
        ok, vals = _extract_literal_container(rhs_node)
        if not ok:
            raise _ColumnarFallback("Non-literal 'in' container")
        for v in vals:
            _check_cmp_type_compatible(col.type, v, ast.Eq(), pa)
        mask = pc.is_in(col, value_set=pa.array(vals))
        mask = pc.fill_null(mask, False)
        return pc.invert(mask) if isinstance(op, ast.NotIn) else mask

    lhs_is_col = isinstance(lhs_node, ast.Name) and lhs_node.id not in ("True", "False", "None")
    rhs_is_col = isinstance(rhs_node, ast.Name) and rhs_node.id not in ("True", "False", "None")

    if lhs_is_col:
        if lhs_node.id not in table.column_names:
            raise _ColumnarFallback(f"Missing column {lhs_node.id!r}")
        lhs_val = table[lhs_node.id]
    else:
        ok, lit = _extract_literal(lhs_node)
        if not ok:
            raise _ColumnarFallback("Unsupported LHS expression")
        lhs_val = lit

    if rhs_is_col:
        if rhs_node.id not in table.column_names:
            raise _ColumnarFallback(f"Missing column {rhs_node.id!r}")
        rhs_val = table[rhs_node.id]
    else:
        ok, lit = _extract_literal(rhs_node)
        if not ok:
            raise _ColumnarFallback("Unsupported RHS expression")
        rhs_val = lit

    # Validate type compatibility before invoking pyarrow.compute kernels.
    if lhs_is_col and not rhs_is_col:
        _check_cmp_type_compatible(lhs_val.type, rhs_val, op, pa)
        if rhs_val is None:
            return pc.is_null(lhs_val) if isinstance(op, ast.Eq) else pc.is_valid(lhs_val)
    elif rhs_is_col and not lhs_is_col:
        _check_cmp_type_compatible(rhs_val.type, lhs_val, op, pa)
        if lhs_val is None:
            return pc.is_null(rhs_val) if isinstance(op, ast.Eq) else pc.is_valid(rhs_val)
    elif lhs_is_col and rhs_is_col:
        both_num = _is_numeric_arrow_type(lhs_val.type, pa) and _is_numeric_arrow_type(
            rhs_val.type, pa
        )
        both_str = (pa.types.is_string(lhs_val.type) or pa.types.is_large_string(lhs_val.type)) and (
            pa.types.is_string(rhs_val.type) or pa.types.is_large_string(rhs_val.type)
        )
        both_bool = pa.types.is_boolean(lhs_val.type) and pa.types.is_boolean(rhs_val.type)
        if not (both_num or both_str or both_bool):
            raise _ColumnarFallback("Incompatible column-to-column comparison")
        if (lhs_val.null_count > 0 or rhs_val.null_count > 0) and not isinstance(
            op, (ast.Eq, ast.NotEq)
        ):
            raise _ColumnarFallback("Ordering comparison with nulls")

    if isinstance(op, ast.Eq):
        mask = pc.equal(lhs_val, rhs_val)
        if lhs_is_col and rhs_is_col and lhs_val.null_count and rhs_val.null_count:
            # Arrow equality is null when *either* value is null. Python
            # None == None is True; a null on just one side is still False.
            return pc.coalesce(mask, pc.and_(pc.is_null(lhs_val), pc.is_null(rhs_val)))
    elif isinstance(op, ast.NotEq):
        mask = pc.not_equal(lhs_val, rhs_val)
    elif isinstance(op, ast.Lt):
        mask = pc.less(lhs_val, rhs_val)
    elif isinstance(op, ast.LtE):
        mask = pc.less_equal(lhs_val, rhs_val)
    elif isinstance(op, ast.Gt):
        mask = pc.greater(lhs_val, rhs_val)
    elif isinstance(op, ast.GtE):
        mask = pc.greater_equal(lhs_val, rhs_val)
    else:
        raise _ColumnarFallback(f"Unsupported op {type(op).__name__}")

    # In Python, ordering comparison against None raises TypeError, and
    # None != x is True (for non-None x) while pc.fill_null(mask, False)
    # would coerce null != x to False; fall back on nulls for both cases.
    if not isinstance(op, ast.Eq):
        if lhs_is_col and lhs_val.null_count > 0:
            raise _ColumnarFallback("Null value in ordering or != comparison")
        if rhs_is_col and rhs_val.null_count > 0:
            raise _ColumnarFallback("Null value in ordering or != comparison")

    return pc.fill_null(mask, False)


def _eval_filter_ast(node: ast.AST, table, pa, pc):
    """Recursively evaluate a columnar filter AST into a boolean Arrow mask."""
    if isinstance(node, ast.Expression):
        return _eval_filter_ast(node.body, table, pa, pc)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return pc.invert(_eval_filter_ast(node.operand, table, pa, pc))
    if isinstance(node, ast.BoolOp):
        masks = [_eval_filter_ast(v, table, pa, pc) for v in node.values]
        acc = masks[0]
        comb = pc.and_ if isinstance(node.op, ast.And) else pc.or_
        for m in masks[1:]:
            acc = comb(acc, m)
        return acc
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        acc = _eval_cmp_pair(operands[0], node.ops[0], operands[1], table, pa, pc)
        for idx in range(1, len(node.ops)):
            nxt = _eval_cmp_pair(operands[idx], node.ops[idx], operands[idx + 1], table, pa, pc)
            acc = pc.and_(acc, nxt)
        return acc
    raise _ColumnarFallback(f"Unsupported filter node {type(node).__name__}")


def _apply_columnar_transforms(table, transforms: list, pa, pc):
    """Apply flat columnar transforms directly to ``pyarrow.Table``."""
    from tram.transforms.cast import CastTransform
    from tram.transforms.drop import DropTransform
    from tram.transforms.filter_rows import FilterRowsTransform
    from tram.transforms.limit import LimitTransform
    from tram.transforms.project import ProjectTransform
    from tram.transforms.rename import RenameTransform

    flat_transforms = _flatten_transforms(transforms)
    for t in flat_transforms:
        if table.num_rows == 0:
            # Keep schema transforms if needed, or short-circuit.
            return table

        if isinstance(t, FilterRowsTransform):
            tree = ast.parse(t.condition, mode="eval")
            mask = _eval_filter_ast(tree, table, pa, pc)
            table = table.filter(mask)

        elif isinstance(t, ProjectTransform):
            flat_pairs = getattr(t, "_flat_pairs", None)
            if flat_pairs is None:
                raise _ColumnarFallback("Non-flat project transform")
            existing = set(table.column_names)
            cols = []
            names = []
            for out_name, src_name in flat_pairs:
                if src_name in existing:
                    cols.append(table[src_name])
                else:
                    cols.append(pa.nulls(table.num_rows, type=pa.string()))
                names.append(out_name)
            table = pa.table(cols, names=names)

        elif isinstance(t, RenameTransform):
            if getattr(t, "_needs_deepcopy", False):
                raise _ColumnarFallback("Nested rename transform")
            names = list(table.column_names)
            cols = [table.column(i) for i in range(table.num_columns)]
            for old_key, new_key in t._pairs:
                if old_key in names and old_key != new_key:
                    old_idx = names.index(old_key)
                    col_data = cols[old_idx]
                    if new_key in names:
                        new_idx = names.index(new_key)
                        cols[new_idx] = col_data
                        names.pop(old_idx)
                        cols.pop(old_idx)
                    else:
                        names.pop(old_idx)
                        cols.pop(old_idx)
                        names.append(new_key)
                        cols.append(col_data)
            table = pa.table(cols, names=names)

        elif isinstance(t, DropTransform):
            fields = t.config.get("fields")
            if not isinstance(fields, list) or any(not _is_flat_name(f) for f in fields):
                raise _ColumnarFallback("Conditional or nested drop transform")
            drop_set = set(fields)
            keep_cols = [c for c in table.column_names if c not in drop_set]
            table = table.select(keep_cols)

        elif isinstance(t, CastTransform):
            if getattr(t, "_needs_deepcopy", False):
                raise _ColumnarFallback("Nested cast transform")
            names = list(table.column_names)
            cols = [table.column(i) for i in range(table.num_columns)]
            for col_name, target_type, _caster in t._specs:
                if col_name not in names:
                    continue
                idx = names.index(col_name)
                col = cols[idx]
                if target_type == "int":
                    if col.null_count > 0:
                        raise _ColumnarFallback("Null in int cast")
                    if pa.types.is_floating(col.type):
                        cols[idx] = pc.cast(pc.trunc(col), pa.int64())
                    else:
                        cols[idx] = pc.cast(col, pa.int64())
                elif target_type == "float":
                    if col.null_count > 0:
                        raise _ColumnarFallback("Null in float cast")
                    cols[idx] = pc.cast(col, pa.float64())
                elif target_type == "str":
                    if col.null_count > 0:
                        raise _ColumnarFallback("Null in str cast")
                    if pa.types.is_boolean(col.type):
                        cols[idx] = pc.if_else(col, "True", "False")
                    else:
                        cols[idx] = pc.cast(col, pa.string())
                elif target_type == "bool":
                    if col.null_count > 0:
                        raise _ColumnarFallback("Null in bool cast")
                    if not pa.types.is_boolean(col.type):
                        lowered = pc.utf8_lower(pc.cast(col, pa.string()))
                        cols[idx] = pc.is_in(lowered, value_set=pa.array(_BOOL_TRUTHY))
                else:
                    raise _ColumnarFallback(f"Unsupported cast target {target_type!r}")
            table = pa.table(cols, names=names)

        elif isinstance(t, LimitTransform):
            table = table.slice(0, t.count)

        else:
            raise _ColumnarFallback(f"Unsupported transform {type(t).__name__}")

    return table


def transform_chunk_columnar(
    raw: bytes,
    serializer_in,
    transforms: list,
    serializer_out,
) -> tuple[bytes, int, int, str] | None:
    """Execute parse -> columnar transforms -> serialize in pure Arrow.

    Returns ``(output_bytes, records_in, records_out, out_serializer_type)`` or
    ``None`` when the chunk should fall back to the row-based path.
    """
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if not isinstance(serializer_in, (CsvSerializer, ParquetSerializer)):
        return None
    if not isinstance(serializer_out, (CsvSerializer, ParquetSerializer)):
        return None

    try:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.csv as pacsv
        import pyarrow.parquet as pq
    except ImportError:
        return None

    raw_bytes = bytes(raw) if isinstance(raw, bytearray) else raw
    try:
        table = _read_table(raw_bytes, serializer_in, pa, pacsv, pq)
        records_in = table.num_rows
        table = _apply_columnar_transforms(table, transforms, pa, pc)
        records_out = table.num_rows
        out_bytes = _write_table(table, serializer_out, pa, pacsv, pc, pq)
        out_ser_type = "parquet" if isinstance(serializer_out, ParquetSerializer) else "csv"
        return out_bytes, records_in, records_out, out_ser_type
    except _ColumnarFallback:
        return None
    except Exception:
        # Transparent fallback on any Arrow parse/cast/type edge case so the row
        # path handles errors, DLQ, and jagged CSV rows identically.
        return None


def try_process_chunk(
    executor,
    raw: bytes,
    meta: dict,
    serializer_in,
    transforms: list,
    serializer_out,
    sinks: list[tuple],
    ctx,
    on_error: str,
    *,
    rate_limit_rps: float | None = None,
    parallel_sinks: bool = False,
    sink_cb_keys: list[str] | None = None,
    stats=None,
    delivery=None,
) -> bool | None:
    """Attempt to process one ``(raw, meta)`` chunk via the Arrow columnar fast lane.

    Returns ``None`` (without mutating *ctx*, *stats*, or *delivery*) when the
    chunk is not eligible and should fall back to the row-based path. Otherwise
    returns ``True`` on success or ``False`` on handled error.
    """
    t_start = time.monotonic()
    transformed = transform_chunk_columnar(raw, serializer_in, transforms, serializer_out)
    if transformed is None:
        return None

    out_bytes, records_in, records_out, out_ser_type = transformed

    from tram.metrics.registry import DURATION, ERRORS, RECORDS_IN, RECORDS_OUT, RECORDS_SKIP

    raw_size = len(raw)
    ctx.inc_bytes_in(raw_size)
    if stats is not None:
        stats.increment(bytes_in=raw_size)

    if records_in > 0:
        ctx.inc_records_in(records_in)
        RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(records_in)
        if stats is not None:
            stats.increment(records_in=records_in)

    key = _source_unit_key(meta)
    if records_out == 0:
        if delivery is not None and records_in > 0:
            delivery.record_chunk(key, records_in, 0)
        DURATION.labels(pipeline=ctx.pipeline_name).observe(time.monotonic() - t_start)
        return True

    try:
        written_counts = _write_sinks(
            executor,
            out_bytes,
            records_out,
            out_ser_type,
            meta,
            serializer_out,
            sinks,
            ctx,
            on_error,
            rate_limit_rps=rate_limit_rps,
            parallel_sinks=parallel_sinks,
            sink_cb_keys=sink_cb_keys,
            stats=stats,
            delivery=delivery,
        )

        records_written = max(written_counts) if written_counts else 0
        if delivery is not None:
            delivery.record_chunk(key, records_in, records_written)
        if records_written > 0:
            ctx.inc_records_out(records_written)
            RECORDS_OUT.labels(pipeline=ctx.pipeline_name).inc(records_written)
            if stats is not None:
                stats.increment(records_out=records_written)
        else:
            ctx.inc_records_skipped(records_out)
            RECORDS_SKIP.labels(pipeline=ctx.pipeline_name).inc(records_out)
            if stats is not None:
                stats.increment(skipped=records_out)
            msg = (
                "Records skipped — no sink wrote successfully "
                "(every sink failed/circuit-open)"
            )
            ctx.note_skip(msg)
            logger.warning(
                msg,
                extra={
                    "pipeline": ctx.pipeline_name,
                    "run_id": ctx.run_id,
                    "skipped": records_out,
                },
            )

        DURATION.labels(pipeline=ctx.pipeline_name).observe(time.monotonic() - t_start)
        return True

    except TramError as exc:
        if on_error == "abort":
            raise
        if on_error == "retry" and delivery is not None and delivery.has_loss():
            raise
        msg = f"Processing error: {exc}"
        logger.error(msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id})
        ERRORS.labels(pipeline=ctx.pipeline_name).inc()
        ctx.record_error(msg)
        if stats is not None:
            stats.increment(skipped=1, errors=[msg])
        return False
