"""AddField transform — adds computed fields using safe expression evaluation."""

from __future__ import annotations

import ast
import logging
import math
import operator
import threading
from collections.abc import Callable
from datetime import UTC

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

logger = logging.getLogger(__name__)


class _DotDict:
    """Wraps a dict so both dot-access and key-access work in simpleeval expressions."""
    def __init__(self, d: dict):
        for k, v in d.items():
            setattr(self, k, _DotDict(v) if isinstance(v, dict) else v)

    def __getitem__(self, key):
        return getattr(self, key)

    def __repr__(self):
        return repr(vars(self))


_MAX_POW_EXPONENT = 1000


def _safe_pow(base, exp):
    """Bounded exponentiation helper for RF/dB math without memory-DoS risk."""
    if not isinstance(base, (int, float)) or isinstance(base, bool):
        raise ValueError("pow() base must be numeric")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise ValueError("pow() exponent must be numeric")
    if abs(exp) > _MAX_POW_EXPONENT:
        raise ValueError(f"pow() exponent {exp} exceeds safe limit (+/-{_MAX_POW_EXPONENT})")
    return math.pow(base, exp)


def _make_evaluator():
    """Return a configured simpleeval EvalWithCompoundTypes instance."""
    try:
        from datetime import datetime

        from simpleeval import DEFAULT_FUNCTIONS, EvalWithCompoundTypes

        def _now(fmt=None):
            dt = datetime.now(UTC)
            return dt.strftime(fmt) if fmt else dt.isoformat()

        def _epoch():
            return datetime.now(UTC).timestamp()

        def _epoch_ms():
            return int(datetime.now(UTC).timestamp() * 1000)

        funcs = dict(DEFAULT_FUNCTIONS)
        funcs.update({
            "round": round,
            "abs": abs,
            "int": int,
            "float": float,
            "str": str,
            "len": len,
            "min": min,
            "max": max,
            "sum": sum,
            "bool": bool,
            "sqrt": math.sqrt,
            "log": math.log,
            "log10": math.log10,
            "pow": _safe_pow,
            "now": _now,
            "epoch": _epoch,
            "epoch_ms": _epoch_ms,
        })
        return EvalWithCompoundTypes, funcs
    except ImportError as exc:
        raise TransformError("simpleeval is required for add_field transform") from exc


_EvalCls, _EVAL_FUNCS = _make_evaluator()

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

_UNARY_OPS = {
    ast.Not: operator.not_,
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}

_FAST_FUNCS = {
    "round": round,
    "abs": abs,
    "int": int,
    "float": float,
    "str": str,
    "len": len,
    "min": min,
    "max": max,
    "sum": sum,
    "bool": bool,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "pow": _safe_pow,
}

_RESERVED_NAMES = frozenset({"record", "pipeline"})


def _compile_fast_add_expr(node: ast.AST) -> Callable[[dict], object] | None:
    """Compile common safe add_field AST nodes into direct callables on *new_record*.

    Returns ``None`` whenever an expression references ``record``, ``pipeline``,
    dynamic time helpers (``now``/``epoch``), attribute access, or unsupported
    constructs so ``simpleeval`` handles them identically.
    """
    if isinstance(node, ast.Expression):
        return _compile_fast_add_expr(node.body)
    if isinstance(node, ast.Expr):
        return _compile_fast_add_expr(node.value)
    if isinstance(node, ast.Constant):
        val = node.value
        return lambda _r, _v=val: _v
    if isinstance(node, ast.Name):
        name = node.id
        if name in _RESERVED_NAMES or name in _EVAL_FUNCS:
            return None
        if name in ("True", "False", "None"):
            val = {"True": True, "False": False, "None": None}[name]
            return lambda _r, _v=val: _v
        return lambda r, _k=name: r[_k]
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        operand = _compile_fast_add_expr(node.operand)
        if op_fn is None or operand is None:
            return None
        return lambda r, _op=op_fn, _a=operand: _op(_a(r))
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        left = _compile_fast_add_expr(node.left)
        right = _compile_fast_add_expr(node.right)
        if op_fn is None or left is None or right is None:
            return None
        return lambda r, _op=op_fn, _l=left, _ri=right: _op(_l(r), _ri(r))
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        op_fn = _CMP_OPS.get(type(node.ops[0]))
        left = _compile_fast_add_expr(node.left)
        right = _compile_fast_add_expr(node.comparators[0])
        if op_fn is None or left is None or right is None:
            return None
        return lambda r, _op=op_fn, _l=left, _ri=right: _op(_l(r), _ri(r))
    if isinstance(node, ast.IfExp):
        test = _compile_fast_add_expr(node.test)
        body = _compile_fast_add_expr(node.body)
        orelse = _compile_fast_add_expr(node.orelse)
        if test is None or body is None or orelse is None:
            return None
        return lambda r, _t=test, _b=body, _o=orelse: _b(r) if _t(r) else _o(r)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        func = _FAST_FUNCS.get(node.func.id)
        if func is None:
            return None
        arg_fns = [_compile_fast_add_expr(a) for a in node.args]
        if any(a is None for a in arg_fns):
            return None
        if len(arg_fns) == 1:
            a0 = arg_fns[0]
            return lambda r, _fn=func, _a0=a0: _fn(_a0(r))
        if len(arg_fns) == 2:
            a0, a1 = arg_fns
            return lambda r, _fn=func, _a0=a0, _a1=a1: _fn(_a0(r), _a1(r))
        af = tuple(arg_fns)
        return lambda r, _fn=func, _af=af: _fn(*(f(r) for f in _af))
    return None


# One evaluator instance PER THREAD (issue #80 cost center 2).
_thread_local = threading.local()


def _thread_evaluator():
    evaluator = getattr(_thread_local, "evaluator", None)
    if evaluator is None:
        evaluator = _EvalCls(names={}, functions=_EVAL_FUNCS)
        _thread_local.evaluator = evaluator
    return evaluator


@register_transform("add_field")
class AddFieldTransform(BaseTransform):
    """Add computed fields to records using safe expression evaluation."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: dict[str, str] = config.get("fields", {})
        self._pipeline_ctx = _DotDict(config.get("_pipeline", {}))
        self._parsed: dict[str, object] = {}
        self._parse_errors: dict[str, Exception] = {}
        fast_plan: list[tuple[str, str, Callable[[dict], object]]] = []
        all_fast = True
        for field_name, expression in self.fields.items():
            try:
                parsed = _EvalCls.parse(expression)
                self._parsed[field_name] = parsed
                fast_fn = (
                    _compile_fast_add_expr(parsed)
                    if field_name not in _RESERVED_NAMES
                    else None
                )
                if fast_fn is not None:
                    fast_plan.append((field_name, expression, fast_fn))
                else:
                    all_fast = False
            except Exception as exc:  # noqa: BLE001 — surfaced at apply time
                self._parsed[field_name] = None
                self._parse_errors[field_name] = exc
                all_fast = False

        self._fast_plan: tuple[tuple[str, str, Callable[[dict], object]], ...] | None = (
            tuple(fast_plan) if all_fast else None
        )

    def apply(self, records: list[dict]) -> list[dict]:
        fast_plan = self._fast_plan
        if fast_plan is not None:
            result = []
            append = result.append
            for record in records:
                new_record = dict(record)
                for field_name, expression, fn in fast_plan:
                    try:
                        new_record[field_name] = fn(new_record)
                    except Exception as exc:
                        raise TransformError(
                            f"Expression error for field '{field_name}': {expression!r} — {exc}"
                        ) from exc
                append(new_record)
            return result

        result = []
        append = result.append
        evaluator = _thread_evaluator()
        pipeline_ctx = self._pipeline_ctx
        fields_items = tuple(self.fields.items())
        parsed_map = self._parsed
        parse_errors = self._parse_errors
        for record in records:
            new_record = dict(record)
            names = {**new_record, "record": new_record, "pipeline": pipeline_ctx}
            evaluator.names = names
            for field_name, expression in fields_items:
                parse_error = parse_errors.get(field_name)
                if parse_error is not None:
                    raise TransformError(
                        f"Expression error for field '{field_name}': {expression!r} — "
                        f"{parse_error}"
                    ) from parse_error
                try:
                    new_record[field_name] = evaluator.eval(
                        expression, previously_parsed=parsed_map[field_name]
                    )
                except Exception as exc:
                    raise TransformError(
                        f"Expression error for field '{field_name}': {expression!r} — {exc}"
                    ) from exc
                if field_name not in ("record", "pipeline"):
                    names[field_name] = new_record[field_name]
            append(new_record)
        return result
