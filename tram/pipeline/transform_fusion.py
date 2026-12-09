"""AST-compiled stateless transform fusion (v1.10.0 Wave 1).

Compiles contiguous runs of fusible stateless flat-key transforms
(``rename``, ``cast``, ``drop``, ``add_field``, ``filter``, ``project``,
``value_map``, ``coalesce_fields``) — plus standalone ``filter``,
``add_field``, and ``project`` — into a single flat AST-compiled Python batch
function (``ast.Module`` + ``compile()``).

Benefits:
- Eliminates N-1 intermediate list allocations and dict copies across a chain.
- Inlines safe ``filter`` and ``add_field`` expressions directly into Python
  bytecode (no nested lambda trees).
- Emits literal dict displays (``BUILD_CONST_KEY_MAP``) for flat ``project``.
- Retains ``originals`` on ``FusedTransformStage`` so the executor can fall
  back to per-record execution of the original transforms under
  ``on_error != "abort"`` with 100% error/DLQ parity.
"""

from __future__ import annotations

import ast
from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.transforms.add_field import (
    _FAST_FUNCS as _ADD_FAST_FUNCS,
)
from tram.transforms.add_field import (
    _RESERVED_NAMES as _ADD_RESERVED_NAMES,
)
from tram.transforms.add_field import (
    AddFieldTransform,
)
from tram.transforms.cast import CastTransform
from tram.transforms.coalesce_fields import CoalesceFieldsTransform
from tram.transforms.drop import DropTransform
from tram.transforms.filter_rows import (
    _FAST_FUNCS as _FILTER_FAST_FUNCS,
)
from tram.transforms.filter_rows import (
    FilterRowsTransform,
)
from tram.transforms.path_utils import _MISSING
from tram.transforms.project import ProjectTransform
from tram.transforms.rename import RenameTransform
from tram.transforms.value_map import _SENTINEL as _VM_SENTINEL
from tram.transforms.value_map import ValueMapTransform

_ALLOWED_BIN_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod)
_ALLOWED_UNARY_OPS = (ast.Not, ast.UAdd, ast.USub)
_ALLOWED_CMP_OPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
)
_ALLOWED_BOOL_OPS = (ast.And, ast.Or)

_STANDALONE_FUSIBLE_TYPES = (FilterRowsTransform, AddFieldTransform, ProjectTransform)


class _AstBinder:
    """Binds runtime objects as default arguments on the compiled batch function
    so they are accessed via ``LOAD_FAST`` inside the hot record loop."""

    def __init__(self) -> None:
        self._bindings: dict[str, Any] = {
            "_dict": dict,
            "_str": str,
            "_type": type,
            "_MISSING": _MISSING,
            "_TransformError": TransformError,
            "_CAST_ERRORS": (TransformError, ValueError, TypeError),
        }
        self._counter = 0

    def bind(self, prefix: str, value: Any) -> ast.Name:
        name = f"_{prefix}_{self._counter}"
        self._counter += 1
        self._bindings[name] = value
        return ast.Name(id=name, ctx=ast.Load())

    def bind_named(self, name: str, value: Any) -> ast.Name:
        if name not in self._bindings:
            self._bindings[name] = value
        return ast.Name(id=name, ctx=ast.Load())

    @property
    def bindings(self) -> dict[str, Any]:
        return self._bindings


def _compile_expr_ast(
    node: ast.AST,
    *,
    allowed_funcs: dict[str, Any],
    reserved_names: frozenset[str],
    binder: _AstBinder | None,
    allow_boolop: bool = True,
    allow_containers: bool = True,
    allow_ifexp: bool = True,
    allow_chained_cmp: bool = True,
) -> ast.expr | None:
    """Translate a safe expression AST into a direct Python AST operating on ``_r``.

    When *binder* is ``None``, runs in dry-run validation mode (returns a dummy
    ``ast.Constant(None)`` or actual AST node if valid, ``None`` if unsupported).
    """
    if isinstance(node, ast.Expression):
        return _compile_expr_ast(
            node.body,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
    if isinstance(node, ast.Expr):
        return _compile_expr_ast(
            node.value,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
    if isinstance(node, ast.Constant):
        return ast.Constant(value=node.value)
    if isinstance(node, ast.Name):
        name = node.id
        if name in ("True", "False", "None"):
            return ast.Constant(value={"True": True, "False": False, "None": None}[name])
        if name in reserved_names or name in allowed_funcs:
            return None
        return ast.Subscript(
            value=ast.Name(id="_r", ctx=ast.Load()),
            slice=ast.Constant(value=name),
            ctx=ast.Load(),
        )
    if allow_containers and isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if all(isinstance(elt, ast.Constant) for elt in node.elts):
            if isinstance(node, ast.Set):
                val: Any = frozenset(e.value for e in node.elts)
                return binder.bind("cset", val) if binder is not None else ast.Constant(value=None)
            if isinstance(node, ast.Tuple):
                val = tuple(e.value for e in node.elts)
                return ast.Constant(value=val)
            # ast.List of constants
            return ast.List(
                elts=[ast.Constant(value=e.value) for e in node.elts],
                ctx=ast.Load(),
            )
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, _ALLOWED_UNARY_OPS):
        operand = _compile_expr_ast(
            node.operand,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        if operand is None:
            return None
        return ast.UnaryOp(op=type(node.op)(), operand=operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BIN_OPS):
        left = _compile_expr_ast(
            node.left,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        right = _compile_expr_ast(
            node.right,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        if left is None or right is None:
            return None
        return ast.BinOp(left=left, op=type(node.op)(), right=right)
    if isinstance(node, ast.Compare):
        if not allow_chained_cmp and len(node.ops) != 1:
            return None
        if not all(isinstance(op, _ALLOWED_CMP_OPS) for op in node.ops):
            return None
        left = _compile_expr_ast(
            node.left,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        if left is None:
            return None
        comps: list[ast.expr] = []
        for comp in node.comparators:
            c_ast = _compile_expr_ast(
                comp,
                allowed_funcs=allowed_funcs,
                reserved_names=reserved_names,
                binder=binder,
                allow_boolop=allow_boolop,
                allow_containers=allow_containers,
                allow_ifexp=allow_ifexp,
                allow_chained_cmp=allow_chained_cmp,
            )
            if c_ast is None:
                return None
            comps.append(c_ast)
        return ast.Compare(
            left=left,
            ops=[type(op)() for op in node.ops],
            comparators=comps,
        )
    if allow_boolop and isinstance(node, ast.BoolOp) and isinstance(node.op, _ALLOWED_BOOL_OPS):
        vals: list[ast.expr] = []
        for v in node.values:
            v_ast = _compile_expr_ast(
                v,
                allowed_funcs=allowed_funcs,
                reserved_names=reserved_names,
                binder=binder,
                allow_boolop=allow_boolop,
                allow_containers=allow_containers,
                allow_ifexp=allow_ifexp,
                allow_chained_cmp=allow_chained_cmp,
            )
            if v_ast is None:
                return None
            vals.append(v_ast)
        return ast.BoolOp(op=type(node.op)(), values=vals)
    if allow_ifexp and isinstance(node, ast.IfExp):
        test = _compile_expr_ast(
            node.test,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        body = _compile_expr_ast(
            node.body,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        orelse = _compile_expr_ast(
            node.orelse,
            allowed_funcs=allowed_funcs,
            reserved_names=reserved_names,
            binder=binder,
            allow_boolop=allow_boolop,
            allow_containers=allow_containers,
            allow_ifexp=allow_ifexp,
            allow_chained_cmp=allow_chained_cmp,
        )
        if test is None or body is None or orelse is None:
            return None
        return ast.IfExp(test=test, body=body, orelse=orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        func = allowed_funcs.get(node.func.id)
        if func is None:
            return None
        args: list[ast.expr] = []
        for a in node.args:
            a_ast = _compile_expr_ast(
                a,
                allowed_funcs=allowed_funcs,
                reserved_names=reserved_names,
                binder=binder,
                allow_boolop=allow_boolop,
                allow_containers=allow_containers,
                allow_ifexp=allow_ifexp,
                allow_chained_cmp=allow_chained_cmp,
            )
            if a_ast is None:
                return None
            args.append(a_ast)
        fn_node = (
            binder.bind_named(f"_fn_{node.func.id}", func)
            if binder is not None
            else ast.Name(id=f"_fn_{node.func.id}", ctx=ast.Load())
        )
        return ast.Call(func=fn_node, args=args, keywords=[])
    return None


def is_fusible_transform(t: Any) -> bool:
    """Return True if *t* is an exact stateless flat-key transform we can fuse."""
    cls = type(t)
    if cls is RenameTransform:
        return not t._needs_deepcopy
    if cls is CastTransform:
        return not t._needs_deepcopy
    if cls is DropTransform:
        return not t._needs_deepcopy
    if cls is ValueMapTransform:
        return not t._needs_deepcopy
    if cls is ProjectTransform:
        return t._flat_pairs is not None
    if cls is CoalesceFieldsTransform:
        for out_key, rule in t.fields.items():
            if "." in out_key:
                return False
            for src in rule.get("sources", []):
                if "." in src:
                    return False
        return True
    if cls is FilterRowsTransform:
        if t._parse_error is not None or t._fast_eval is None or t._parsed is None:
            return False
        return (
            _compile_expr_ast(
                t._parsed,
                allowed_funcs=_FILTER_FAST_FUNCS,
                reserved_names=frozenset(),
                binder=None,
                allow_boolop=True,
                allow_containers=True,
                allow_ifexp=False,
                allow_chained_cmp=True,
            )
            is not None
        )
    if cls is AddFieldTransform:
        if t._fast_plan is None:
            return False
        for field_name in t.fields:
            if field_name in _ADD_RESERVED_NAMES:
                return False
            parsed = t._parsed.get(field_name)
            if parsed is None:
                return False
            if (
                _compile_expr_ast(
                    parsed,
                    allowed_funcs=_ADD_FAST_FUNCS,
                    reserved_names=_ADD_RESERVED_NAMES,
                    binder=None,
                    allow_boolop=False,
                    allow_containers=False,
                    allow_ifexp=True,
                    allow_chained_cmp=False,
                )
                is None
            ):
                return False
        return True
    return False


def _name(ident: str, store: bool = False) -> ast.Name:
    return ast.Name(id=ident, ctx=ast.Store() if store else ast.Load())


def _r_get(key: str, default: ast.expr | None = None) -> ast.Call:
    args: list[ast.expr] = [ast.Constant(value=key)]
    if default is not None:
        args.append(default)
    return ast.Call(
        func=ast.Attribute(value=_name("_r"), attr="get", ctx=ast.Load()),
        args=args,
        keywords=[],
    )


def _r_sub(key: str, store: bool = False, delete: bool = False) -> ast.Subscript:
    ctx: ast.expr_context = ast.Del() if delete else (ast.Store() if store else ast.Load())
    return ast.Subscript(value=_name("_r"), slice=ast.Constant(value=key), ctx=ctx)


def _raise_transform_error(prefix: str, exc_name: str = "_exc") -> ast.Raise:
    msg = ast.BinOp(
        left=ast.Constant(value=prefix),
        op=ast.Add(),
        right=ast.Call(func=_name("_str"), args=[_name(exc_name)], keywords=[]),
    )
    return ast.Raise(
        exc=ast.Call(func=_name("_TransformError"), args=[msg], keywords=[]),
        cause=_name(exc_name),
    )


def _compile_fused_fn(transforms: list[BaseTransform]):
    """Compile *transforms* into a single flat Python batch function."""
    binder = _AstBinder()
    loop_body: list[ast.stmt] = []
    cloned = False
    emitted_append = False

    def _ensure_cloned() -> None:
        nonlocal cloned
        if not cloned:
            loop_body.append(
                ast.Assign(
                    targets=[_name("_r", store=True)],
                    value=ast.Call(func=_name("_dict"), args=[_name("_r")], keywords=[]),
                )
            )
            cloned = True

    last_idx = len(transforms) - 1

    for idx, t in enumerate(transforms):
        cls = type(t)
        is_last = idx == last_idx

        if cls is RenameTransform:
            if t._pairs:
                _ensure_cloned()
                for old_key, new_key in t._pairs:
                    if old_key == new_key:
                        continue
                    loop_body.append(
                        ast.Assign(
                            targets=[_name("_v", store=True)],
                            value=_r_get(old_key, _name("_MISSING")),
                        )
                    )
                    loop_body.append(
                        ast.If(
                            test=ast.Compare(
                                left=_name("_v"),
                                ops=[ast.IsNot()],
                                comparators=[_name("_MISSING")],
                            ),
                            body=[
                                ast.Assign(targets=[_r_sub(new_key, store=True)], value=_name("_v")),
                                ast.Delete(targets=[_r_sub(old_key, delete=True)]),
                            ],
                            orelse=[],
                        )
                    )

        elif cls is CastTransform:
            if t._specs:
                _ensure_cloned()
                for field, target_type, caster in t._specs:
                    caster_node = binder.bind("caster", caster)
                    loop_body.append(
                        ast.Assign(
                            targets=[_name("_v", store=True)],
                            value=_r_get(field, _name("_MISSING")),
                        )
                    )
                    loop_body.append(
                        ast.If(
                            test=ast.Compare(
                                left=_name("_v"),
                                ops=[ast.IsNot()],
                                comparators=[_name("_MISSING")],
                            ),
                            body=[
                                ast.Try(
                                    body=[
                                        ast.Assign(
                                            targets=[_r_sub(field, store=True)],
                                            value=ast.Call(
                                                func=caster_node,
                                                args=[_name("_v")],
                                                keywords=[],
                                            ),
                                        )
                                    ],
                                    handlers=[
                                        ast.ExceptHandler(
                                            type=_name("_CAST_ERRORS"),
                                            name="_exc",
                                            body=[
                                                _raise_transform_error(
                                                    f"Failed to cast field '{field}' to {target_type}: "
                                                )
                                            ],
                                        )
                                    ],
                                    orelse=[],
                                    finalbody=[],
                                )
                            ],
                            orelse=[],
                        )
                    )

        elif cls is DropTransform:
            if t._fields_tuple or t._cond_items:
                _ensure_cloned()
                for field in t._fields_tuple:
                    loop_body.append(
                        ast.Expr(
                            value=ast.Call(
                                func=ast.Attribute(value=_name("_r"), attr="pop", ctx=ast.Load()),
                                args=[ast.Constant(value=field), ast.Constant(value=None)],
                                keywords=[],
                            )
                        )
                    )
                for field, drop_values in t._cond_items:
                    dv_node = binder.bind("dropvals", drop_values)
                    loop_body.append(
                        ast.Assign(
                            targets=[_name("_v", store=True)],
                            value=_r_get(field, _name("_MISSING")),
                        )
                    )
                    loop_body.append(
                        ast.If(
                            test=ast.BoolOp(
                                op=ast.And(),
                                values=[
                                    ast.Compare(
                                        left=_name("_v"),
                                        ops=[ast.IsNot()],
                                        comparators=[_name("_MISSING")],
                                    ),
                                    ast.Compare(
                                        left=_name("_v"),
                                        ops=[ast.In()],
                                        comparators=[dv_node],
                                    ),
                                ],
                            ),
                            body=[ast.Delete(targets=[_r_sub(field, delete=True)])],
                            orelse=[],
                        )
                    )

        elif cls is ValueMapTransform:
            _ensure_cloned()
            field = t.field
            map_node = binder.bind("vm_map", t.mapping)
            has_default = t.default is not _VM_SENTINEL
            else_body: list[ast.stmt] = []
            if has_default:
                def_node = binder.bind("vm_def", t.default)
                else_body = [ast.Assign(targets=[_r_sub(field, store=True)], value=def_node)]
            loop_body.append(
                ast.Assign(
                    targets=[_name("_v", store=True)],
                    value=_r_get(field, _name("_MISSING")),
                )
            )
            loop_body.append(
                ast.If(
                    test=ast.Compare(
                        left=_name("_v"),
                        ops=[ast.IsNot()],
                        comparators=[_name("_MISSING")],
                    ),
                    body=[
                        ast.Assign(
                            targets=[_name("_k", store=True)],
                            value=ast.IfExp(
                                test=ast.Compare(
                                    left=ast.Call(
                                        func=_name("_type"), args=[_name("_v")], keywords=[]
                                    ),
                                    ops=[ast.Is()],
                                    comparators=[_name("_str")],
                                ),
                                body=_name("_v"),
                                orelse=ast.Call(
                                    func=_name("_str"), args=[_name("_v")], keywords=[]
                                ),
                            ),
                        ),
                        ast.Assign(
                            targets=[_name("_mv", store=True)],
                            value=ast.Call(
                                func=ast.Attribute(value=map_node, attr="get", ctx=ast.Load()),
                                args=[_name("_k"), _name("_MISSING")],
                                keywords=[],
                            ),
                        ),
                        ast.If(
                            test=ast.Compare(
                                left=_name("_mv"),
                                ops=[ast.IsNot()],
                                comparators=[_name("_MISSING")],
                            ),
                            body=[
                                ast.Assign(targets=[_r_sub(field, store=True)], value=_name("_mv"))
                            ],
                            orelse=else_body,
                        ),
                    ],
                    orelse=[],
                )
            )

        elif cls is CoalesceFieldsTransform:
            if t.fields:
                _ensure_cloned()
                for out_field, rule in t.fields.items():
                    def_node = binder.bind("c_def", rule.get("default"))
                    emp_node = binder.bind("c_emp", list(rule.get("empty_values", [None, ""])))
                    sources = list(rule.get("sources", []))
                    loop_body.append(
                        ast.Assign(targets=[_name("_ch", store=True)], value=def_node)
                    )
                    # Build nested if/else chain from last source backwards
                    chain: list[ast.stmt] = []
                    for src in reversed(sources):
                        chain = [
                            ast.Assign(
                                targets=[_name("_v", store=True)],
                                value=_r_get(src, _name("_MISSING")),
                            ),
                            ast.If(
                                test=ast.BoolOp(
                                    op=ast.And(),
                                    values=[
                                        ast.Compare(
                                            left=_name("_v"),
                                            ops=[ast.IsNot()],
                                            comparators=[_name("_MISSING")],
                                        ),
                                        ast.Compare(
                                            left=_name("_v"),
                                            ops=[ast.NotIn()],
                                            comparators=[emp_node],
                                        ),
                                    ],
                                ),
                                body=[
                                    ast.Assign(
                                        targets=[_name("_ch", store=True)], value=_name("_v")
                                    )
                                ],
                                orelse=chain,
                            ),
                        ]
                    loop_body.extend(chain)
                    loop_body.append(
                        ast.Assign(targets=[_r_sub(out_field, store=True)], value=_name("_ch"))
                    )

        elif cls is AddFieldTransform:
            if t.fields:
                _ensure_cloned()
                for field_name, expression in t.fields.items():
                    expr_ast = _compile_expr_ast(
                        t._parsed[field_name],
                        allowed_funcs=_ADD_FAST_FUNCS,
                        reserved_names=_ADD_RESERVED_NAMES,
                        binder=binder,
                        allow_boolop=False,
                        allow_containers=False,
                        allow_ifexp=True,
                        allow_chained_cmp=False,
                    )
                    assert expr_ast is not None
                    assign_stmt = ast.Assign(
                        targets=[_r_sub(field_name, store=True)], value=expr_ast
                    )
                    if isinstance(expr_ast, ast.Constant):
                        loop_body.append(assign_stmt)
                    else:
                        loop_body.append(
                            ast.Try(
                                body=[assign_stmt],
                                handlers=[
                                    ast.ExceptHandler(
                                        type=ast.Name(id="Exception", ctx=ast.Load()),
                                        name="_exc",
                                        body=[
                                            _raise_transform_error(
                                                f"Expression error for field '{field_name}': "
                                                f"{expression!r} — "
                                            )
                                        ],
                                    )
                                ],
                                orelse=[],
                                finalbody=[],
                            )
                        )

        elif cls is FilterRowsTransform:
            cond_ast = _compile_expr_ast(
                t._parsed,
                allowed_funcs=_FILTER_FAST_FUNCS,
                reserved_names=frozenset(),
                binder=binder,
                allow_boolop=True,
                allow_containers=True,
                allow_ifexp=False,
                allow_chained_cmp=True,
            )
            assert cond_ast is not None
            loop_body.append(
                ast.Try(
                    body=[
                        ast.If(
                            test=ast.UnaryOp(op=ast.Not(), operand=cond_ast),
                            body=[ast.Continue()],
                            orelse=[],
                        )
                    ],
                    handlers=[
                        ast.ExceptHandler(
                            type=ast.Name(id="Exception", ctx=ast.Load()),
                            name="_exc",
                            body=[
                                _raise_transform_error(
                                    f"Filter condition error: {t.condition!r} — "
                                )
                            ],
                        )
                    ],
                    orelse=[],
                    finalbody=[],
                )
            )

        elif cls is ProjectTransform:
            flat_pairs = t._flat_pairs
            assert flat_pairs is not None
            if len(flat_pairs) >= 2:
                loop_body.append(
                    ast.Assign(
                        targets=[_name("_get", store=True)],
                        value=ast.Attribute(value=_name("_r"), attr="get", ctx=ast.Load()),
                    )
                )
                dict_expr = ast.Dict(
                    keys=[ast.Constant(value=out_k) for out_k, _src_k in flat_pairs],
                    values=[
                        ast.Call(
                            func=_name("_get"),
                            args=[ast.Constant(value=src_k)],
                            keywords=[],
                        )
                        for _out_k, src_k in flat_pairs
                    ],
                )
            else:
                dict_expr = ast.Dict(
                    keys=[ast.Constant(value=out_k) for out_k, _src_k in flat_pairs],
                    values=[_r_get(src_k) for _out_k, src_k in flat_pairs],
                )
            if is_last:
                loop_body.append(
                    ast.Expr(
                        value=ast.Call(func=_name("_append"), args=[dict_expr], keywords=[])
                    )
                )
                emitted_append = True
            else:
                loop_body.append(
                    ast.Assign(targets=[_name("_r", store=True)], value=dict_expr)
                )
                cloned = True

    if not emitted_append:
        loop_body.append(
            ast.Expr(value=ast.Call(func=_name("_append"), args=[_name("_r")], keywords=[]))
        )

    # Function signature: def _fused_batch(records, _dict=..., ...):
    binding_items = list(binder.bindings.items())
    fn_args = [ast.arg(arg="records")] + [ast.arg(arg=k) for k, _ in binding_items]
    # Defaults are injected via namespace lookup at def-evaluation time.
    fn_defaults: list[ast.expr] = [
        ast.Name(id=f"__init_{k}", ctx=ast.Load()) for k, _ in binding_items
    ]

    fn_body: list[ast.stmt] = [
        ast.Assign(targets=[_name("_res", store=True)], value=ast.List(elts=[], ctx=ast.Load())),
        ast.Assign(
            targets=[_name("_append", store=True)],
            value=ast.Attribute(value=_name("_res"), attr="append", ctx=ast.Load()),
        ),
        ast.For(
            target=_name("_r", store=True),
            iter=_name("records"),
            body=loop_body,
            orelse=[],
        ),
        ast.Return(value=_name("_res")),
    ]

    func_def = ast.FunctionDef(
        name="_fused_batch",
        args=ast.arguments(
            posonlyargs=[],
            args=fn_args,
            vararg=None,
            kwonlyargs=[],
            kw_defaults=[],
            kwarg=None,
            defaults=fn_defaults,
        ),
        body=fn_body,
        decorator_list=[],
    )
    mod = ast.Module(body=[func_def], type_ignores=[])
    ast.fix_missing_locations(mod)

    code = compile(mod, "<tram-fused-transform>", "exec")
    ns: dict[str, Any] = {f"__init_{k}": v for k, v in binding_items}
    exec(code, ns)  # noqa: S102 — AST built strictly from validated transform configs
    return ns["_fused_batch"]


class FusedTransformStage(BaseTransform):
    """A compiled stage executing one or more fusible stateless transforms in a single pass."""

    def __init__(self, originals: list[BaseTransform]) -> None:
        super().__init__({"type": "fused", "stages": len(originals)})
        self.originals: list[BaseTransform] = list(originals)
        self._compiled_fn = _compile_fused_fn(self.originals)

    def apply(self, records: list[dict]) -> list[dict]:
        if not records:
            return []
        return self._compiled_fn(records)


def fuse_transforms(transforms: list) -> list:
    """Compile contiguous runs of fusible stateless transforms into ``FusedTransformStage``s."""
    if not transforms:
        return []

    fused: list = []
    run: list[BaseTransform] = []

    def _flush_run() -> None:
        nonlocal run
        if not run:
            return
        if len(run) >= 2 or (len(run) == 1 and type(run[0]) in _STANDALONE_FUSIBLE_TYPES):
            fused.append(FusedTransformStage(run))
        else:
            fused.extend(run)
        run = []

    for t in transforms:
        if is_fusible_transform(t):
            run.append(t)
        else:
            _flush_run()
            fused.append(t)
    _flush_run()
    return fused
