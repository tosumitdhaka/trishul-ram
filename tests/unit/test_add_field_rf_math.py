"""Unit tests for add_field RF math helpers (log10 and bounded pow)."""

from __future__ import annotations

import math

import pytest

from tram.core.exceptions import TransformError
from tram.transforms.add_field import AddFieldTransform


class TestAddFieldRfMathHelpers:
    def test_log10_and_pow_fast_path(self):
        t = AddFieldTransform({
            "fields": {
                "rsrp_mw": "pow(10, rsrp_dbm / 10)",
                "rsrp_back_dbm": "10 * log10(rsrp_mw)",
            }
        })
        assert t._fast_plan is not None
        out = t.apply([{"rsrp_dbm": -80.0}])
        assert math.isclose(out[0]["rsrp_mw"], 1e-8, rel_tol=1e-9)
        assert math.isclose(out[0]["rsrp_back_dbm"], -80.0, rel_tol=1e-9)

    def test_log10_and_pow_simpleeval_path(self):
        t = AddFieldTransform({
            "fields": {
                "dbm": "10 * log10(record['mw'])",
                "mw_back": "pow(10, record['dbm'] / 10)",
            }
        })
        assert t._fast_plan is None
        out = t.apply([{"mw": 100.0}])
        assert math.isclose(out[0]["dbm"], 20.0, rel_tol=1e-9)
        assert math.isclose(out[0]["mw_back"], 100.0, rel_tol=1e-9)

    @pytest.mark.parametrize("expr", ["pow(2, 1001)", "pow(2, -1001)", "pow(10, 1000000)"])
    def test_pow_rejects_excessive_exponent(self, expr):
        t = AddFieldTransform({"fields": {"x": expr}})
        with pytest.raises(TransformError, match="exceeds safe limit"):
            t.apply([{}])

    def test_pow_rejects_non_numeric_arguments(self):
        t = AddFieldTransform({"fields": {"x": "pow(True, 2)"}})
        with pytest.raises(TransformError, match="numeric"):
            t.apply([{}])
