"""Regression tests for Phase 5 Group C: Transform perf & parity (P3, P7, P8, P15, P16)."""

from __future__ import annotations

import copy
import json

import pytest

from tram.transforms.coalesce_fields import CoalesceFieldsTransform
from tram.transforms.counter_delta import CounterDeltaTransform
from tram.transforms.enrich import EnrichTransform
from tram.transforms.explode import ExplodeTransform
from tram.transforms.json_flatten import JsonFlattenTransform
from tram.transforms.path_patterns import CompiledPathPattern, path_matches_pattern
from tram.transforms.validate import ValidateTransform
from tram.transforms.window_aggregate import WindowAggregateTransform


class TestExplodeCowP3:
    def test_dotted_explode_preserves_input_and_isolates_siblings(self):
        rec = {
            "id": "r1",
            "payload": {"tags": ["a", "b"], "nested": {"keep": 1}},
            "extra": {"shared_blob": [1, 2, 3]},
        }
        snapshot = copy.deepcopy(rec)

        t = ExplodeTransform({"field": "payload.tags", "drop_source": False})
        out = t.apply([rec])

        assert rec == snapshot
        assert [row["payload"]["tags"] for row in out] == ["a", "b"]
        assert out[0]["payload"] is not out[1]["payload"]
        assert out[0]["payload"]["nested"]["keep"] == 1

    def test_dotted_explode_dict_elements_isolate_ancestor_chain(self):
        rec = {
            "id": "r1",
            "a": {"b": {"items": [{"k": 1}, {"k": 2}], "meta": "m"}},
        }
        snapshot = copy.deepcopy(rec)

        t = ExplodeTransform({"field": "a.b.items", "drop_source": True})
        out = t.apply([rec])

        assert rec == snapshot
        assert len(out) == 2
        assert [row["k"] for row in out] == [1, 2]
        assert out[0]["a"] is not out[1]["a"]
        assert out[0]["a"]["b"] is not out[1]["a"]["b"]
        out[0]["a"]["b"]["meta"] = "mutated"
        assert out[1]["a"]["b"]["meta"] == "m"


class TestWindowAggregatePerfP7:
    def test_state_roundtrip_and_no_op_ts_without_ordered_ops(self):
        t = WindowAggregateTransform(
            {
                "window_seconds": 60,
                "timestamp_field": "ts",
                "group_by": ["host"],
                "operations": {"total_bytes": {"op": "sum", "field": "bytes"}},
            }
        )
        t.apply(
            [
                {"ts": 1000, "host": "h1", "bytes": 10},
                {"ts": 1010, "host": "h1", "bytes": 25},
            ]
        )
        state = t.get_state()
        assert state["windows"]
        first_group = next(iter(state["windows"].values()))
        first_entry = next(iter(first_group.values()))
        assert "op_ts" not in first_entry

        # Mutating returned state snapshot must not corrupt live transform state
        first_entry["acc"]["total_bytes"]["value"] = 999999
        emitted = t.close(flush=True)
        assert len(emitted) == 1
        assert emitted[0]["total_bytes"] == 35.0


class TestCounterDeltaPerfP8:
    def test_mutates_existing_state_dict_in_place_and_handles_dotted_paths(self):
        t = CounterDeltaTransform(
            {
                "fields": ["metrics.octets"],
                "key_fields": ["meta.ifIndex"],
                "timestamp_field": "meta.ts",
                "state_ttl_seconds": 60.0,
            }
        )
        r1 = {"meta": {"ifIndex": 1, "ts": 1000.0}, "metrics": {"octets": 100}}
        r2 = {"meta": {"ifIndex": 1, "ts": 1010.0}, "metrics": {"octets": 250}}

        out1 = t.apply([r1])
        assert out1[0]["metrics"]["octets_delta"] is None
        state_dict_id = id(next(iter(t._state.values())))

        out2 = t.apply([r2])
        assert out2[0]["metrics"]["octets_delta"] == 150
        assert out2[0]["metrics"]["octets_rate"] == pytest.approx(15.0)
        # Same per-key dict object mutated in place (no per-record dict churn)
        assert id(next(iter(t._state.values()))) == state_dict_id


class TestPathPatternsAndJsonFlattenP15:
    def test_compiled_path_pattern_matches_legacy_helper(self):
        patterns = ["a.*.c", "*.b.*", "x.y.z", "*.*"]
        paths = ["a.1.c", "a.1.2.c", "p.b.q", "x.y.z", "x.y", "one.two"]
        for pat in patterns:
            compiled = CompiledPathPattern(pat)
            for path in paths:
                assert compiled.matches(path) == path_matches_pattern(path, pat)
                assert compiled.matches_tokens(path.split(".")) == path_matches_pattern(path, pat)

    def test_json_flatten_compiled_drops_and_dotted_explode(self):
        t = JsonFlattenTransform(
            {
                "explode_paths": ["metrics.items"],
                "drop_paths": ["meta.*.secret", "drop_me"],
                "choice_unwrap": {"paths": ["choice"], "mode": "value"},
            }
        )
        rec = {
            "id": 1,
            "drop_me": "bye",
            "meta": {"a": {"secret": "s1", "ok": "v1"}},
            "choice": {"type": "int", "value": 99},
            "metrics": {"items": [10, 20]},
        }
        out = t.apply([rec])
        assert len(out) == 2
        assert [row["metrics.items"] for row in out] == [10, 20]
        for row in out:
            assert "drop_me" not in row
            assert "meta.a.secret" not in row
            assert row["meta.a.ok"] == "v1"
            assert row["choice"] == 99


class TestValidateEnrichCoalesceP16:
    def test_validate_precompiled_rules_and_allowed_set(self):
        t = ValidateTransform(
            {
                "rules": {
                    "code": {"required": True, "type": "str", "regex": r"^[A-Z]{2}\d+$"},
                    "status": {"allowed": ["ok", "warn"]},
                    "score": {"type": "float", "min": 0, "max": 100},
                },
                "on_invalid": "drop",
            }
        )
        records = [
            {"code": "AB12", "status": "ok", "score": 50},
            {"code": "bad", "status": "ok", "score": 50},
            {"code": "AB12", "status": "fail", "score": 50},
            {"code": "AB12", "status": "warn", "score": 150},
        ]
        out = t.apply(records)
        assert out == [{"code": "AB12", "status": "ok", "score": 50}]

    def test_enrich_preserves_phase2_lookup_key_fallback_and_prefixed_pairs(self, tmp_path):
        lookup = tmp_path / "lookup.json"
        lookup.write_text(
            json.dumps([{"id": "1", "region": "us-east", "tier": "gold"}]),
            encoding="utf-8",
        )
        t = EnrichTransform(
            {
                "lookup_file": str(lookup),
                "lookup_format": "json",
                "join_key": "id",
                "lookup_key": None,  # Phase 2 L72 fallback to join_key
                "add_fields": ["region", "tier"],
                "prefix": "dim_",
                "on_miss": "null_fields",
            }
        )
        out = t.apply([{"id": 1}, {"id": 2}])
        assert out[0] == {"id": 1, "dim_region": "us-east", "dim_tier": "gold"}
        assert out[1] == {"id": 2, "dim_region": None, "dim_tier": None}

    def test_coalesce_fields_precompiled_dotted_sources_and_unhashable_empty(self):
        t = CoalesceFieldsTransform(
            {
                "fields": {
                    "host": {
                        "sources": ["a.b.host", "fallback_host"],
                        "empty_values": [None, "", []],
                        "default": "unknown",
                    }
                }
            }
        )
        out = t.apply(
            [
                {"a": {"b": {"host": []}}, "fallback_host": "node-2"},
                {"a": {"b": {"host": ""}}, "fallback_host": None},
            ]
        )
        assert [r["host"] for r in out] == ["node-2", "unknown"]
