"""Filter transform — removes rows that don't match a condition."""

from __future__ import annotations

import ast
import logging
import operator
import threading
from collections.abc import Callable

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

logger = logging.getLogger(__name__)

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

_FAST_FUNCS = {
    "round": round,
    "abs": abs,
    "int": int,
    "float": float,
    "str": str,
    "len": len,
    "min": min,
    "max": max,
}


def _compile_fast_expr(node: ast.AST) -> Callable[[dict], object] | None:
    """Compile common safe filter/arithmetic AST nodes into direct Python callables.

    Returns ``None`` when the AST uses any construct best handled by simpleeval
    (attribute access, subscripting, comprehensions, unknown functions, etc.).
    """
    if isinstance(node, ast.Expression):
        return _compile_fast_expr(node.body)
    if isinstance(node, ast.Expr):
        return _compile_fast_expr(node.value)
    if isinstance(node, ast.Constant):
        val = node.value
        return lambda _r, _v=val: _v
    if isinstance(node, ast.Name):
        name = node.id
        if name in ("True", "False", "None"):
            val = {"True": True, "False": False, "None": None}[name]
            return lambda _r, _v=val: _v
        if name in _FAST_FUNCS:
            return None
        return lambda r, _k=name: r[_k]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if all(isinstance(elt, ast.Constant) for elt in node.elts):
            if isinstance(node, ast.Set):
                const_val: object = frozenset(e.value for e in node.elts)
            elif isinstance(node, ast.Tuple):
                const_val = tuple(e.value for e in node.elts)
            else:
                const_val = [e.value for e in node.elts]
            return lambda _r, _v=const_val: _v
        return None
    if isinstance(node, ast.UnaryOp):
        op_fn = _UNARY_OPS.get(type(node.op))
        operand = _compile_fast_expr(node.operand)
        if op_fn is None or operand is None:
            return None
        return lambda r, _op=op_fn, _a=operand: _op(_a(r))
    if isinstance(node, ast.BinOp):
        op_fn = _BIN_OPS.get(type(node.op))
        left = _compile_fast_expr(node.left)
        right = _compile_fast_expr(node.right)
        if op_fn is None or left is None or right is None:
            return None
        return lambda r, _op=op_fn, _l=left, _ri=right: _op(_l(r), _ri(r))
    if isinstance(node, ast.Compare):
        left = _compile_fast_expr(node.left)
        if left is None:
            return None
        pairs = []
        for op, comp in zip(node.ops, node.comparators):
            op_fn = _CMP_OPS.get(type(op))
            c_fn = _compile_fast_expr(comp)
            if op_fn is None or c_fn is None:
                return None
            pairs.append((op_fn, c_fn))
        if len(pairs) == 1:
            op_fn, c_fn = pairs[0]
            return lambda r, _op=op_fn, _l=left, _c=c_fn: _op(_l(r), _c(r))

        def _chained(r, _l=left, _pairs=tuple(pairs)):
            lv = _l(r)
            for _op, _c in _pairs:
                rv = _c(r)
                if not _op(lv, rv):
                    return False
                lv = rv
            return True

        return _chained
    if isinstance(node, ast.BoolOp):
        vals = [_compile_fast_expr(v) for v in node.values]
        if any(v is None for v in vals):
            return None
        fns = tuple(vals)
        if isinstance(node.op, ast.And):
            if len(fns) == 2:
                f0, f1 = fns
                return lambda r, _a=f0, _b=f1: _a(r) and _b(r)

            def _and(r, _fns=fns):
                res = True
                for fn in _fns:
                    res = fn(r)
                    if not res:
                        return res
                return res

            return _and
        if isinstance(node.op, ast.Or):
            if len(fns) == 2:
                f0, f1 = fns
                return lambda r, _a=f0, _b=f1: _a(r) or _b(r)

            def _or(r, _fns=fns):
                res = False
                for fn in _fns:
                    res = fn(r)
                    if res:
                        return res
                return res

            return _or
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        func = _FAST_FUNCS.get(node.func.id)
        if func is None:
            return None
        arg_fns = [_compile_fast_expr(a) for a in node.args]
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


def _make_evaluator():
    try:
        from simpleeval import DEFAULT_FUNCTIONS, EvalWithCompoundTypes
        funcs = dict(DEFAULT_FUNCTIONS)
        funcs.update(_FAST_FUNCS)
        return EvalWithCompoundTypes, funcs
    except ImportError as exc:
        raise TransformError("simpleeval is required for filter transform") from exc


_EvalCls, _EVAL_FUNCS = _make_evaluator()

# One evaluator instance PER THREAD (issue #80 cost center 2).
_thread_local = threading.local()


def _thread_evaluator():
    evaluator = getattr(_thread_local, "evaluator", None)
    if evaluator is None:
        evaluator = _EvalCls(names={}, functions=_EVAL_FUNCS)
        _thread_local.evaluator = evaluator
    return evaluator


@register_transform("filter")
class FilterRowsTransform(BaseTransform):
    """Keep only rows where condition evaluates to truthy."""

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.condition: str = config["condition"]
        self._parsed = None
        self._parse_error: Exception | None = None
        self._fast_eval: Callable[[dict], object] | None = None
        try:
            self._parsed = _EvalCls.parse(self.condition)
            self._fast_eval = _compile_fast_expr(self._parsed)
        except Exception as exc:  # noqa: BLE001 — surfaced at apply time
            self._parse_error = exc

    def apply(self, records: list[dict]) -> list[dict]:
        if self._parse_error is not None:
            raise TransformError(
                f"Filter condition error: {self.condition!r} — {self._parse_error}"
            ) from self._parse_error

        fast_eval = self._fast_eval
        if fast_eval is not None:
            result = []
            append = result.append
            try:
                for record in records:
                    if fast_eval(record):
                        append(record)
                return result
            except Exception as exc:
                raise TransformError(
                    f"Filter condition error: {self.condition!r} — {exc}"
                ) from exc

        evaluator = _thread_evaluator()
        parsed = self._parsed
        cond = self.condition
        result = []
        append = result.append
        for record in records:
            evaluator.names = record
            try:
                if evaluator.eval(cond, previously_parsed=parsed):
                    append(record)
            except Exception as exc:
                raise TransformError(
                    f"Filter condition error: {cond!r} — {exc}"
                ) from exc
        return result
