"""Unit & parity tests for v1.10.0 Wave 1 (Executor Core P0 Wins).

Covers:
1. AST-compiled stateless transform fusion: fused vs. unfused byte-identical
   output, mutation safety, standalone fusion, error isolation, and DLQ parity.
2. Stateful batch protocol (``apply_batch``): error isolation & DLQ parity for
   ``counter_delta`` and ``window_aggregate``, callback exception propagation,
   gated eviction, and custom ``StatefulTransform`` fallback.
3. Generalized same-serializer byte passthrough: eligibility gate, zero-parse
   CSV/bytes/parquet, validate-only JSON/NDJSON, and fallback on quoted CSV /
   malformed JSON / single JSON object.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import tram.connectors  # noqa: F401
import tram.serializers  # noqa: F401
import tram.transforms  # noqa: F401
from tram.core.exceptions import TramError, TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.models.pipeline import PipelineConfig
from tram.pipeline.byte_passthrough import byte_passthrough_eligible
from tram.pipeline.executor import (
    PipelineExecutor,
    PipelineRunContext,
    RunStatus,
    _DLQDeliveryError,
)
from tram.pipeline.transform_fusion import FusedTransformStage, fuse_transforms
from tram.serializers.csv_serializer import CsvSerializer
from tram.serializers.json_serializer import JsonSerializer
from tram.serializers.ndjson_serializer import NdjsonSerializer
from tram.transforms.add_field import AddFieldTransform
from tram.transforms.cast import CastTransform
from tram.transforms.coalesce_fields import CoalesceFieldsTransform
from tram.transforms.counter_delta import CounterDeltaTransform
from tram.transforms.drop import DropTransform
from tram.transforms.filter_rows import FilterRowsTransform
from tram.transforms.project import ProjectTransform
from tram.transforms.rename import RenameTransform
from tram.transforms.stateful import StatefulTransform
from tram.transforms.value_map import ValueMapTransform
from tram.transforms.window_aggregate import WindowAggregateTransform

# ---------------------------------------------------------------------------
# 1. AST-Compiled Stateless Transform Fusion
# ---------------------------------------------------------------------------


class TestTransformFusion:
    def _build_full_chain(self) -> list[BaseTransform]:
        return [
            RenameTransform({"fields": {"msisdn": "subscriber_id", "charge": "amount"}}),
            CastTransform({"fields": {"amount": "float", "cell_id": "int", "active": "bool"}}),
            DropTransform({"fields": ["scratch"]}),
            DropTransform({"fields": {"noise": ["", "N/A"]}}),
            ValueMapTransform({"field": "rat", "mapping": {"4G": "LTE", "5G": "NR"}, "default": "OTHER"}),
            CoalesceFieldsTransform(
                {
                    "fields": {
                        "region": {
                            "sources": ["primary_region", "fallback_region"],
                            "default": "unknown",
                        }
                    }
                }
            ),
            AddFieldTransform(
                {
                    "fields": {
                        "total_bytes": "bytes_up + bytes_down",
                        "tag": "'wave1'",
                        "tier": "'high' if amount >= 10.0 else 'low'",
                    }
                }
            ),
            FilterRowsTransform({"condition": "duration_s > 60 and rat in ('LTE', 'NR')"}),
            ProjectTransform(
                {
                    "fields": {
                        "id": "record_id",
                        "sub": "subscriber_id",
                        "total_bytes": "total_bytes",
                        "amount": "amount",
                        "cell": "cell_id",
                        "active": "active",
                        "rat": "rat",
                        "region": "region",
                        "tag": "tag",
                        "tier": "tier",
                    }
                }
            ),
        ]

    def test_full_chain_fused_vs_unfused_byte_identical_and_mutation_safe(self):
        records = [
            {
                "record_id": f"r{i}",
                "msisdn": f"91900000{i:02d}",
                "charge": f"{i * 2.5}",
                "cell_id": str(100 + i),
                "active": "yes" if i % 2 == 0 else "false",
                "scratch": "drop_me",
                "noise": "N/A" if i % 2 == 0 else "keep",
                "rat": ["4G", "5G", "3G"][i % 3],
                "primary_region": "" if i % 2 == 0 else "ap-south",
                "fallback_region": "eu-west",
                "bytes_up": 100 * i,
                "bytes_down": 250 * i,
                "duration_s": 30 + i * 20,
            }
            for i in range(25)
        ]
        snapshot = copy.deepcopy(records)

        unfused_chain = self._build_full_chain()
        fused_chain = fuse_transforms(self._build_full_chain())
        assert len(fused_chain) == 1
        assert isinstance(fused_chain[0], FusedTransformStage)
        assert len(fused_chain[0].originals) == len(unfused_chain)

        expected = records
        for t in unfused_chain:
            expected = t.apply(expected)

        actual = fused_chain[0].apply(records)

        assert actual == expected
        assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
        # Input records must never be mutated.
        assert records == snapshot

    def test_standalone_filter_add_field_project_are_fused(self):
        records = [{"a": 1, "b": 2}, {"a": 10, "b": 20}]

        for t in [
            FilterRowsTransform({"condition": "a > 5"}),
            AddFieldTransform({"fields": {"c": "a + b", "k": "'const'"}}),
            ProjectTransform({"fields": {"x": "a", "y": "b"}}),
        ]:
            fused = fuse_transforms([t])
            assert len(fused) == 1
            assert isinstance(fused[0], FusedTransformStage)
            assert fused[0].apply(records) == t.apply(records)

    def test_non_fusible_transforms_split_runs(self):
        t_ren = RenameTransform({"fields": {"a": "x"}})
        t_dotted = RenameTransform({"fields": {"nested.k": "nested.m"}})
        t_proj = ProjectTransform({"fields": {"out": "x"}})

        fused = fuse_transforms([t_ren, t_dotted, t_proj])
        # t_ren alone is not standalone-fused; t_dotted is not fusible; t_proj IS standalone-fused.
        assert fused[0] is t_ren
        assert fused[1] is t_dotted
        assert isinstance(fused[2], FusedTransformStage)
        assert fused[2].originals == [t_proj]

    def test_fused_error_isolation_and_dlq_parity(self):
        """Mid-chain cast error under on_error='continue' matches unfused output & DLQ envelope."""
        records = [
            {"msisdn": "111", "charge": "12.5"},
            {"msisdn": "222", "charge": "NOT_A_FLOAT"},
            {"msisdn": "333", "charge": "7.25"},
        ]

        def _run(use_fusion: bool):
            executor = PipelineExecutor()
            chain = [
                RenameTransform({"fields": {"msisdn": "subscriber_id", "charge": "amount"}}),
                CastTransform({"fields": {"amount": "float"}}),
                ProjectTransform({"fields": {"sub": "subscriber_id", "amt": "amount"}}),
            ]
            transforms = fuse_transforms(chain) if use_fusion else chain
            ctx = PipelineRunContext(pipeline_name="fusion-dlq-test")
            dlq_envelopes: list[dict] = []

            class _MemDLQ:
                def write(self, data: bytes, meta: dict) -> None:
                    dlq_envelopes.append(json.loads(data.decode("utf-8")))

            out = executor._apply_global_transforms(
                records, transforms, {}, ctx, on_error="continue", dlq_sink=_MemDLQ()
            )
            return out, ctx.errors, ctx.dlq_count, dlq_envelopes

        unfused_out, unfused_errs, unfused_dlq_cnt, unfused_dlq = _run(use_fusion=False)
        fused_out, fused_errs, fused_dlq_cnt, fused_dlq = _run(use_fusion=True)

        assert fused_out == unfused_out == [
            {"sub": "111", "amt": 12.5},
            {"sub": "333", "amt": 7.25},
        ]
        assert fused_errs == unfused_errs
        assert fused_dlq_cnt == unfused_dlq_cnt == 1
        assert len(fused_dlq) == 1
        # DLQ record must reflect post-rename fields (exact stage where cast failed).
        assert fused_dlq[0]["record"] == unfused_dlq[0]["record"] == {
            "subscriber_id": "222",
            "amount": "NOT_A_FLOAT",
        }
        assert fused_dlq[0]["_error"] == unfused_dlq[0]["_error"] and fused_dlq[0]["_stage"] == unfused_dlq[0]["_stage"]

    def test_fused_abort_raises_tram_error(self):
        executor = PipelineExecutor()
        transforms = fuse_transforms(
            [
                RenameTransform({"fields": {"a": "b"}}),
                CastTransform({"fields": {"b": "int"}}),
            ]
        )
        ctx = PipelineRunContext(pipeline_name="fusion-abort")
        with pytest.raises(TramError, match="Transform error"):
            executor._apply_global_transforms(
                [{"a": "bad"}], transforms, {}, ctx, on_error="abort"
            )


# ---------------------------------------------------------------------------
# 2. Stateful Batch Protocol (apply_batch)
# ---------------------------------------------------------------------------


class TestStatefulApplyBatch:
    def test_counter_delta_apply_batch_error_isolation_and_dlq_parity(self):
        records = [
            {"cell_id": "c1", "_polled_at": "2026-12-09T10:00:00Z", "octets": 100},
            {"cell_id": "c1", "_polled_at": "2026-12-09T10:01:00Z", "octets": "bad_int"},
            {"cell_id": "c1", "_polled_at": "not-a-timestamp", "octets": 200},
            {"cell_id": "c1", "_polled_at": "2026-12-09T10:02:00Z", "octets": 400},
            {"cell_id": "c1", "_polled_at": "2026-12-09T10:02:00Z", "octets": 500},
        ]
        cfg = {
            "fields": ["octets"],
            "key_fields": ["cell_id"],
            "timestamp_field": "_polled_at",
            "on_error": "raise",
        }

        # Reference: per-record apply([r])
        ref_t = CounterDeltaTransform(cfg)
        ref_out: list[dict] = []
        ref_errs: list[tuple[dict, str]] = []
        for r in records:
            try:
                ref_out.extend(ref_t.apply([r]))
            except Exception as exc:
                ref_errs.append((r, str(exc)))

        # Executor path using apply_batch
        batch_t = CounterDeltaTransform(cfg)
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="cd-parity")
        dlq_payloads: list[dict] = []

        class _MemDLQ:
            def write(self, data: bytes, meta: dict) -> None:
                dlq_payloads.append(json.loads(data.decode("utf-8")))

        batch_out = executor._apply_global_transforms(
            records, [batch_t], {}, ctx, on_error="continue", dlq_sink=_MemDLQ()
        )

        assert batch_out == ref_out
        assert batch_t.get_state() == ref_t.get_state()
        assert len(dlq_payloads) == len(ref_errs) == 2
        assert [d["record"] for d in dlq_payloads] == [r for r, _ in ref_errs]
        assert ctx.dlq_count == 2

    def test_counter_delta_apply_batch_does_not_swallow_callback_errors(self):
        t = CounterDeltaTransform(
            {"fields": ["octets"], "key_fields": ["cell_id"], "timestamp_field": "_polled_at"}
        )

        def _boom_callback(_rec, _exc):
            raise _DLQDeliveryError("dlq down")

        with pytest.raises(_DLQDeliveryError, match="dlq down"):
            t.apply_batch(
                [{"cell_id": "c1", "_polled_at": "bad-ts", "octets": 1}],
                on_record_error=_boom_callback,
            )

    def test_counter_delta_gated_eviction_skips_when_under_max_keys_and_no_ttl(self):
        t = CounterDeltaTransform(
            {
                "fields": ["octets"],
                "key_fields": ["cell_id"],
                "timestamp_field": "_polled_at",
                "max_keys": 100,
            }
        )
        records = [
            {"cell_id": f"c{i}", "_polled_at": "2026-12-09T10:00:00Z", "octets": i * 10}
            for i in range(10)
        ]
        with patch.object(t, "_evict_state_locked", wraps=t._evict_state_locked) as spy:
            t.apply_batch(records)
            assert spy.call_count == 0

        # Exceeding max_keys triggers eviction.
        t_small = CounterDeltaTransform(
            {
                "fields": ["octets"],
                "key_fields": ["cell_id"],
                "timestamp_field": "_polled_at",
                "max_keys": 3,
            }
        )
        with patch.object(
            t_small, "_evict_state_locked", wraps=t_small._evict_state_locked
        ) as spy_small:
            t_small.apply_batch(records)
            assert spy_small.call_count > 0
            assert len(t_small.get_state()) == 3

    def test_window_aggregate_apply_batch_error_isolation_and_bool_exclusion(self):
        records = [
            {"_polled_at": "2026-12-09T10:00:00Z", "val": 10, "flag": True},
            {"_polled_at": "bad-ts", "val": 999, "flag": 1},
            {"_polled_at": "2026-12-09T10:00:00Z", "val": 20.5, "flag": False},
            {"_polled_at": "2026-12-09T12:00:00Z", "val": 5, "flag": 2},
        ]
        cfg = {
            "timestamp_field": "_polled_at",
            "group_by": [],
            "window_seconds": 3600,
            "allowed_lateness_seconds": 0,
            "operations": {
                "v_sum": "sum:val",
                "v_avg": "avg:val",
                "v_min": "min:val",
                "v_max": "max:val",
                "flag_sum": "sum:flag",
                "cnt": "count:val",
            },
        }

        ref_t = WindowAggregateTransform(cfg)
        ref_out: list[dict] = []
        ref_errs = 0
        for r in records:
            try:
                ref_out.extend(ref_t.apply([r]))
            except Exception:
                ref_errs += 1

        batch_t = WindowAggregateTransform(cfg)
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="wa-parity")
        batch_out = executor._apply_global_transforms(
            records, [batch_t], {}, ctx, on_error="continue"
        )

        assert batch_out == ref_out
        assert len(batch_out) == 1
        assert batch_out[0]["v_sum"] == 30.5
        assert batch_out[0]["v_avg"] == 15.25
        assert batch_out[0]["v_min"] == 10
        assert batch_out[0]["v_max"] == 20.5
        # Booleans must not be counted as numeric ints.
        assert batch_out[0]["flag_sum"] is None
        assert batch_out[0]["cnt"] == 2
        assert len(ctx.errors) == ref_errs == 1

    def test_window_aggregate_apply_batch_does_not_swallow_callback_errors(self):
        t = WindowAggregateTransform(
            {
                "timestamp_field": "_polled_at",
                "group_by": [],
                "window_seconds": 60,
                "operations": {"c": "count:v"},
            }
        )

        def _boom(_rec, _exc):
            raise TramError("callback boom")

        with pytest.raises(TramError, match="callback boom"):
            t.apply_batch([{"_polled_at": "invalid", "v": 1}], on_record_error=_boom)

    def test_custom_stateful_transform_without_apply_batch_falls_back_per_record(self):
        class _CustomStateful(BaseTransform, StatefulTransform):
            state_key = "custom"

            def __init__(self) -> None:
                super().__init__({})
                self.seen: list[int] = []

            def get_state(self) -> dict:
                return {"seen": list(self.seen)}

            def set_state(self, blob: dict) -> None:
                self.seen = list(blob.get("seen", []))

            def close(self, flush: bool) -> None:
                return None

            def apply(self, records: list[dict]) -> list[dict]:
                out = []
                for r in records:
                    if r["v"] < 0:
                        raise TransformError("negative")
                    self.seen.append(r["v"])
                    out.append(r)
                return out

        t = _CustomStateful()
        assert not hasattr(t, "apply_batch")
        executor = PipelineExecutor()
        ctx = PipelineRunContext(pipeline_name="custom-stateful")
        out = executor._apply_global_transforms(
            [{"v": 1}, {"v": -5}, {"v": 2}], [t], {}, ctx, on_error="continue"
        )
        assert out == [{"v": 1}, {"v": 2}]
        assert t.seen == [1, 2]
        assert len(ctx.errors) == 1


# ---------------------------------------------------------------------------
# 3. Generalized Same-Serializer Byte Passthrough
# ---------------------------------------------------------------------------


def _make_local_cfg(
    in_dir: Path,
    out_dir: Path,
    filename: str,
    ser_in: dict,
    ser_out: dict | None,
    **extra,
) -> PipelineConfig:
    return PipelineConfig(
        name="bp-test",
        source={
            "type": "local",
            "path": str(in_dir),
            "file_pattern": filename,
            "skip_processed": False,
        },
        serializer_in=ser_in,
        serializer_out=ser_out,
        sinks=[
            {
                "type": "local",
                "path": str(out_dir),
                "filename_template": f"out_{filename}",
                "overwrite": True,
            }
        ],
        **extra,
    )


class TestBytePassthrough:
    def test_eligibility_gate(self, tmp_path: Path):
        in_d, out_d = tmp_path / "in", tmp_path / "out"
        in_d.mkdir()
        out_d.mkdir()

        # Eligible formats
        for ser in [
            {"type": "csv"},
            {"type": "bytes"},
            {"type": "parquet"},
            {"type": "json"},
            {"type": "ndjson"},
        ]:
            cfg = _make_local_cfg(in_d, out_d, "f.dat", ser, ser)
            assert byte_passthrough_eligible(cfg) is True

        # Default serializer_out=None is json -> eligible when serializer_in is json
        assert byte_passthrough_eligible(
            _make_local_cfg(in_d, out_d, "f.json", {"type": "json"}, None)
        ) is True

        # Disqualifiers
        assert byte_passthrough_eligible(
            _make_local_cfg(in_d, out_d, "f.csv", {"type": "csv"}, {"type": "csv"}),
            record_chunk_size=100,
        ) is False
        assert byte_passthrough_eligible(
            _make_local_cfg(
                in_d, out_d, "f.json", {"type": "json"}, {"type": "json"},
                transforms=[{"type": "drop", "fields": ["a"]}],
            )
        ) is False
        assert byte_passthrough_eligible(
            _make_local_cfg(
                in_d, out_d, "f.json", {"type": "json"}, {"type": "json", "indent": 2}
            )
        ) is False
        assert byte_passthrough_eligible(
            _make_local_cfg(
                in_d, out_d, "f.csv", {"type": "csv", "delimiter": ","}, {"type": "csv", "delimiter": ";"}
            )
        ) is False
        assert byte_passthrough_eligible(
            _make_local_cfg(
                in_d, out_d, "f.bin", {"type": "bytes", "encoding": "none"}, {"type": "bytes", "encoding": "none"}
            )
        ) is False

    def test_csv_zero_parse_passthrough_and_quoted_fallback(self, tmp_path: Path):
        in_d, out_d = tmp_path / "in", tmp_path / "out"
        in_d.mkdir()
        out_d.mkdir()

        # 1. Clean unquoted CSV -> zero-parse passthrough (neither parse nor serialize called)
        clean_csv = b"id,name,val\r\n1,alice,10\r\n2,bob,20\r\n3,carol,30\r\n"
        (in_d / "clean.csv").write_bytes(clean_csv)
        cfg = _make_local_cfg(in_d, out_d, "clean.csv", {"type": "csv"}, {"type": "csv"})

        with (
            patch.object(CsvSerializer, "parse", side_effect=AssertionError("should not parse")),
            patch.object(CsvSerializer, "serialize", side_effect=AssertionError("should not serialize")),
        ):
            ctx = PipelineExecutor().batch_run(cfg)

        assert ctx.status == RunStatus.SUCCESS
        assert ctx.records_in == 3
        assert ctx.records_out == 3
        assert (out_d / "out_clean.csv").read_bytes() == clean_csv

        # 2. Quoted CSV with embedded newline -> falls back to normal path cleanly
        quoted_csv = b'id,note\r\n1,"hello\nworld"\r\n2,"a,b"\r\n'
        (in_d / "quoted.csv").write_bytes(quoted_csv)
        cfg_q = _make_local_cfg(in_d, out_d, "quoted.csv", {"type": "csv"}, {"type": "csv"})
        ctx_q = PipelineExecutor().batch_run(cfg_q)
        assert ctx_q.status == RunStatus.SUCCESS
        assert ctx_q.records_in == 2
        assert ctx_q.records_out == 2
        assert CsvSerializer({}).parse((out_d / "out_quoted.csv").read_bytes()) == [
            {"id": "1", "note": "hello\nworld"},
            {"id": "2", "note": "a,b"},
        ]

    def test_json_validate_only_passthrough_and_malformed_parity(self, tmp_path: Path):
        in_d, out_d = tmp_path / "in", tmp_path / "out"
        in_d.mkdir()
        out_d.mkdir()

        payload = b'[{"id":1,"v":"a"},{"id":2,"v":"b"}]'
        (in_d / "good.json").write_bytes(payload)
        cfg = _make_local_cfg(in_d, out_d, "good.json", {"type": "json"}, {"type": "json"})

        with patch.object(
            JsonSerializer, "serialize", side_effect=AssertionError("should not serialize")
        ):
            ctx = PipelineExecutor().batch_run(cfg)

        assert ctx.status == RunStatus.SUCCESS
        assert ctx.records_in == 2
        assert ctx.records_out == 2
        assert (out_d / "out_good.json").read_bytes() == payload

        # Single JSON object (not array) falls back cleanly to normal path.
        (in_d / "obj.json").write_bytes(b'{"id": 1}')
        cfg_obj = _make_local_cfg(in_d, out_d, "obj.json", {"type": "json"}, {"type": "json"})
        ctx_obj = PipelineExecutor().batch_run(cfg_obj)
        assert ctx_obj.status == RunStatus.SUCCESS
        assert ctx_obj.records_in == 1
        assert ctx_obj.records_out == 1
        assert json.loads((out_d / "out_obj.json").read_bytes()) == [{"id": 1}]

        # Malformed JSON array raises/fails identically under on_error=abort and continue.
        (in_d / "bad.json").write_bytes(b'[{"id": 1}, {bad}]')
        cfg_abort = _make_local_cfg(
            in_d, out_d, "bad.json", {"type": "json"}, {"type": "json"}, on_error="abort"
        )
        ctx_abort = PipelineExecutor().batch_run(cfg_abort)
        assert ctx_abort.status == RunStatus.FAILED

        cfg_cont = _make_local_cfg(
            in_d, out_d, "bad.json", {"type": "json"}, {"type": "json"}, on_error="continue"
        )
        ctx_cont = PipelineExecutor().batch_run(cfg_cont)
        assert ctx_cont.status == RunStatus.PARTIAL
        assert len(ctx_cont.errors) == 1
        assert "Parse error" in ctx_cont.errors[0]

    def test_ndjson_and_bytes_passthrough(self, tmp_path: Path):
        in_d, out_d = tmp_path / "in", tmp_path / "out"
        in_d.mkdir()
        out_d.mkdir()

        ndjson_raw = b'{"a":1}\n{"a":2}\n{"a":3}\n'
        (in_d / "data.ndjson").write_bytes(ndjson_raw)
        cfg_nd = _make_local_cfg(
            in_d, out_d, "data.ndjson", {"type": "ndjson"}, {"type": "ndjson"}
        )
        with patch.object(
            NdjsonSerializer, "serialize", side_effect=AssertionError("should not serialize")
        ):
            ctx_nd = PipelineExecutor().batch_run(cfg_nd)
        assert ctx_nd.status == RunStatus.SUCCESS
        assert ctx_nd.records_in == 3
        assert ctx_nd.records_out == 3
        assert (out_d / "out_data.ndjson").read_bytes() == ndjson_raw

        raw_bin = b"\x00\x01\x02\xffbinary-blob"
        (in_d / "blob.bin").write_bytes(raw_bin)
        cfg_bin = _make_local_cfg(
            in_d, out_d, "blob.bin", {"type": "bytes"}, {"type": "bytes"}
        )
        ctx_bin = PipelineExecutor().batch_run(cfg_bin)
        assert ctx_bin.status == RunStatus.SUCCESS
        assert ctx_bin.records_in == 1
        assert ctx_bin.records_out == 1
        assert (out_d / "out_blob.bin").read_bytes() == raw_bin
