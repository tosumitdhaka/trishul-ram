"""JMESPath extract transform — projects fields from records using JMESPath expressions."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

_SIMPLE_PATH_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")


def _make_dotted_getter(parts: tuple[str, ...]) -> Callable[[dict], Any]:
    if len(parts) == 2:
        k0, k1 = parts

        def _get2(rec: dict) -> Any:
            val = rec.get(k0)
            return val.get(k1) if type(val) is dict or isinstance(val, dict) else None

        return _get2

    if len(parts) == 3:
        k0, k1, k2 = parts

        def _get3(rec: dict) -> Any:
            val = rec.get(k0)
            if type(val) is not dict and not isinstance(val, dict):
                return None
            val = val.get(k1)
            return val.get(k2) if type(val) is dict or isinstance(val, dict) else None

        return _get3

    def _getn(rec: dict) -> Any:
        cur: Any = rec
        for part in parts:
            if type(cur) is dict or isinstance(cur, dict):
                cur = cur.get(part)
            else:
                return None
        return cur

    return _getn


def _make_jmespath_getter(expr: str, compiled: Any) -> Callable[[dict], Any]:
    search = compiled.search

    def _run(rec: dict) -> Any:
        try:
            return search(rec)
        except Exception as exc:
            raise TransformError(f"jmespath: expression '{expr}' failed: {exc}") from exc

    return _run


@register_transform("jmespath")
class JmesPathExtractTransform(BaseTransform):
    """Extract or reshape fields using JMESPath expressions.

    Optional dependency: jmespath>=1.0
    Install with: pip install tram[jmespath]

    Config keys:
        fields  (dict[str, str], required)  Mapping of output_field_name → JMESPath expression.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        fields = config.get("fields")
        if not fields:
            raise TransformError("jmespath: 'fields' dict is required and must not be empty")
        self.fields: dict[str, str] = fields
        # Compiled plan is built lazily on first apply() call
        self._compiled: dict[str, object] = {}
        self._plan: tuple[tuple[str, Callable[[dict], Any]], ...] | None = None
        self._flat_pairs: tuple[tuple[str, str], ...] | None = None

    def _build_plan(self) -> None:
        try:
            import jmespath as _jmespath
        except ImportError as exc:
            raise TransformError(
                "jmespath transform requires jmespath — install with: pip install tram[jmespath]"
            ) from exc

        plan: list[tuple[str, Callable[[dict], Any]]] = []
        flat_pairs: list[tuple[str, str]] = []
        all_flat = True

        for output_field, expr in self.fields.items():
            if isinstance(expr, str) and _SIMPLE_PATH_RE.match(expr) is not None:
                if "." not in expr:
                    k = expr
                    flat_pairs.append((output_field, k))
                    plan.append((output_field, lambda rec, _k=k: rec.get(_k)))
                else:
                    all_flat = False
                    parts = tuple(expr.split("."))
                    plan.append((output_field, _make_dotted_getter(parts)))
                continue

            all_flat = False
            compiled = self._compiled.get(expr)
            if compiled is None:
                try:
                    compiled = _jmespath.compile(expr)
                except Exception as exc:  # jmespath.exceptions.ParseError
                    raise TransformError(
                        f"jmespath: failed to compile expression '{expr}': {exc}"
                    ) from exc
                self._compiled[expr] = compiled
            plan.append((output_field, _make_jmespath_getter(expr, compiled)))

        self._plan = tuple(plan)
        self._flat_pairs = tuple(flat_pairs) if all_flat else None

    def apply(self, records: list[dict]) -> list[dict]:
        if self._plan is None:
            self._build_plan()

        flat_pairs = self._flat_pairs
        if flat_pairs is not None:
            return [{out_f: rec.get(src_k) for out_f, src_k in flat_pairs} for rec in records]

        plan = self._plan
        assert plan is not None
        return [{out_f: getter(rec) for out_f, getter in plan} for rec in records]
