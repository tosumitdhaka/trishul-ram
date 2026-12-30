"""Unit & parity tests for v1.10.3 Wave 4 performance optimizations.

Covers:
1. LocalSource newline-aligned ``mmap_chunk_bytes`` slicing & ``hashlib.file_digest``.
2. 3-stage pipelined I/O overlap (``pipelined_io=True``): strict ordering,
   stateful transform parity, and clean error propagation / thread teardown.
3. Multi-process sharded batch execution (``process_workers > 1``): validation
   rules, multi-file & byte-range shard parity vs ``process_workers=1``, and
   ineligible fallback.
4. Zero-dict ``pyarrow.compute`` columnar fast lane (``columnar_lane.py``):
   CSV/Parquet parity for ``project``/``rename``/``drop``/``cast``/``filter``/
   ``limit``, fast-lane verification (no ``.to_pylist()``), precedence behind
   ``byte_passthrough``, and transparent fallback on unsupported constructs.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import queue
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

try:
    import pyarrow as pa
    import pyarrow.parquet as pq

    HAS_PYARROW = True
except ImportError:
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]
    HAS_PYARROW = False

import tram.connectors  # noqa: F401
import tram.serializers  # noqa: F401
import tram.transforms  # noqa: F401
from tram.connectors.local.source import LocalSource
from tram.core.context import RunStatus
from tram.core.exceptions import SourceError, TramError
from tram.interfaces.base_sink import BaseSink, DeliveryTier, SinkCapability, SinkCommitReceipt
from tram.interfaces.base_source import BaseSource
from tram.models.pipeline import PipelineConfig
from tram.pipeline import pipelined_io
from tram.pipeline.columnar_lane import columnar_lane_eligible
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.process_sharding import merge_shard_outputs, split_newline_shards
from tram.serializers.csv_serializer import CsvSerializer
from tram.serializers.parquet_serializer import ParquetSerializer

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_csv_bytes(rows: list[dict]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _make_ndjson_bytes(rows: list[dict]) -> bytes:
    return "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")


def _make_parquet_bytes(rows: list[dict]) -> bytes:
    table = pa.Table.from_pylist(rows)
    buf = io.BytesIO()
    pq.write_table(table, buf)
    return buf.getvalue()


def _sample_cdrs(n: int = 120) -> list[dict]:
    events = ["voice", "sms", "data"]
    rats = ["4G", "5G", "3G"]
    return [
        {
            "record_id": f"cdr-{i:05d}",
            "msisdn": f"9198000{i:05d}",
            "event_type": events[i % 3],
            "duration_s": (i * 17) % 1500,
            "charge_amount": round(((i * 13) % 500) / 10.0, 2),
            "bytes_up": (i + 1) * 100,
            "bytes_down": (i + 1) * 250,
            "cell_id": 1000 + (i % 50),
            "rat": rats[i % 3],
            "roaming": (i % 4 == 0),
        }
        for i in range(n)
    ]


# ── 1. LocalSource mmap_chunk_bytes & file_digest ────────────────────────────


class TestLocalSourceMmapAndDigest:
    def test_mmap_chunk_bytes_newline_aligned_parity(self, tmp_path: Path):
        rows = [{"id": i, "payload": f"val-{i:04d}-" + ("x" * 30)} for i in range(60)]
        raw = _make_ndjson_bytes(rows)
        fp = tmp_path / "big.ndjson"
        fp.write_bytes(raw)

        src = LocalSource({"path": str(tmp_path), "file_pattern": "*.ndjson", "mmap_chunk_bytes": 512})
        chunks = list(src.read())

        assert len(chunks) > 2
        for idx, (chunk_bytes, meta) in enumerate(chunks):
            assert meta["chunk_index"] == idx
            assert meta["source_filename"] == "big.ndjson"
            assert meta["source_path"] == str(fp)
            if idx < len(chunks) - 1:
                assert chunk_bytes.endswith(b"\n")
            # Every chunk parses cleanly as complete NDJSON lines.
            for line in chunk_bytes.splitlines():
                assert "id" in json.loads(line)

        assert b"".join(c for c, _ in chunks) == raw

    def test_mmap_chunk_bytes_without_trailing_newline_and_small_file(self, tmp_path: Path):
        no_nl_raw = b'{"id":1}\n{"id":2}\n{"id":3}\n{"id":4}'
        (tmp_path / "a_nonl.ndjson").write_bytes(no_nl_raw)
        small_raw = b'{"id":99}\n'
        (tmp_path / "b_small.ndjson").write_bytes(small_raw)

        src = LocalSource({"path": str(tmp_path), "file_pattern": "*.ndjson", "mmap_chunk_bytes": 16})
        chunks = list(src.read())

        a_chunks = [c for c, m in chunks if m["source_filename"] == "a_nonl.ndjson"]
        b_chunks = [c for c, m in chunks if m["source_filename"] == "b_small.ndjson"]
        assert len(a_chunks) >= 2
        assert b"".join(a_chunks) == no_nl_raw
        assert len(b_chunks) == 1
        assert b_chunks[0] == small_raw

    def test_file_digest_parity_lazy_and_skip_processed(self, tmp_path: Path):
        raw = _make_ndjson_bytes([{"id": i, "s": "abc" * 20} for i in range(40)])
        fp = tmp_path / "data.ndjson"
        fp.write_bytes(raw)
        expected_sha = hashlib.sha256(raw).hexdigest()

        # Lazy source_unit_id (skip_processed=False)
        src_lazy = LocalSource(
            {"path": str(tmp_path), "file_pattern": "*.ndjson", "mmap_chunk_bytes": 256}
        )
        chunks_lazy = list(src_lazy.read())
        assert "source_fingerprint" not in chunks_lazy[0][1]
        unit_id = src_lazy.source_unit_id(chunks_lazy[0][1])
        assert unit_id == f"local:{tmp_path}:{expected_sha}:0"
        assert chunks_lazy[0][1]["source_fingerprint"] == expected_sha

        # Eager skip_processed=True with mmap
        src_eager = LocalSource(
            {
                "path": str(tmp_path),
                "file_pattern": "*.ndjson",
                "mmap_chunk_bytes": 256,
                "skip_processed": True,
            }
        )
        chunks_eager = list(src_eager.read())
        assert all(m["source_fingerprint"] == expected_sha for _, m in chunks_eager)

    def test_mmap_chunk_bytes_end_to_end_pipeline_parity(self, tmp_path: Path):
        in_dir = tmp_path / "in"
        out_std = tmp_path / "out_std"
        out_mmap = tmp_path / "out_mmap"
        in_dir.mkdir()
        out_std.mkdir()
        out_mmap.mkdir()

        rows = _sample_cdrs(100)
        (in_dir / "cdrs.ndjson").write_bytes(_make_ndjson_bytes(rows))

        def _cfg(out_dir: Path, mmap_bytes: int | None) -> PipelineConfig:
            src_cfg: dict = {"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"}
            if mmap_bytes is not None:
                src_cfg["mmap_chunk_bytes"] = mmap_bytes
            return PipelineConfig(
                name="mmap-parity",
                source=src_cfg,
                serializer_in={"type": "ndjson"},
                transforms=[{"type": "filter", "condition": "duration_s > 500"}],
                serializer_out={"type": "ndjson"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.ndjson"}],
            )

        res_std = PipelineExecutor().batch_run(_cfg(out_std, None))
        res_mmap = PipelineExecutor().batch_run(_cfg(out_mmap, 2048))

        assert res_std.status == RunStatus.SUCCESS
        assert res_mmap.status == RunStatus.SUCCESS
        assert res_mmap.records_in == res_std.records_in == 100
        assert res_mmap.records_out == res_std.records_out
        assert (out_mmap / "out.ndjson").read_bytes() == (out_std / "out.ndjson").read_bytes()


# ── 2. 3-Stage Pipelined I/O Overlap (pipelined_io=True) ─────────────────────


class TestPipelinedIoOverlap:
    def test_pipelined_io_strict_ordering_parity(self, tmp_path: Path):
        in_dir = tmp_path / "in"
        out_seq = tmp_path / "out_seq"
        out_pipe = tmp_path / "out_pipe"
        in_dir.mkdir()
        out_seq.mkdir()
        out_pipe.mkdir()

        for file_idx in range(6):
            batch = [
                {"seq": file_idx * 20 + j, "val": (file_idx * 20 + j) * 3}
                for j in range(20)
            ]
            (in_dir / f"part_{file_idx:02d}.ndjson").write_bytes(_make_ndjson_bytes(batch))

        def _cfg(out_dir: Path, pipelined: bool) -> PipelineConfig:
            return PipelineConfig(
                name="pipe-order",
                pipelined_io=pipelined,
                source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
                serializer_in={"type": "ndjson"},
                transforms=[
                    {"type": "add_field", "fields": {"doubled": "val * 2"}},
                    {"type": "filter", "condition": "seq % 2 == 0"},
                ],
                serializer_out={"type": "ndjson"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "merged.ndjson"}],
            )

        res_seq = PipelineExecutor().batch_run(_cfg(out_seq, False))
        res_pipe = PipelineExecutor().batch_run(_cfg(out_pipe, True))

        assert res_seq.status == RunStatus.SUCCESS
        assert res_pipe.status == RunStatus.SUCCESS
        assert res_pipe.records_in == res_seq.records_in == 120
        assert res_pipe.records_out == res_seq.records_out == 60
        assert (out_pipe / "merged.ndjson").read_bytes() == (out_seq / "merged.ndjson").read_bytes()

    @pytest.mark.parametrize("mode", ("normal", "batch-limit", "request-stop", "error"))
    def test_full_reader_queue_at_eof(self, tmp_path: Path, monkeypatch, mode):
        # Hold stage 2 while the last two inputs occupy q1. Observe a real
        # timed-out EOF put; do not modify the queue's FIFO or timeout behavior.
        eof_full = threading.Event()
        eof_queued = threading.Event()

        class ObservedInputQueue(queue.Queue):
            def put(self, item, block=True, timeout=None):
                try:
                    super().put(item, block, timeout)
                except queue.Full:
                    if not isinstance(item, tuple):
                        eof_full.set()
                    raise
                if not isinstance(item, tuple):
                    eof_queued.set()

        queues = iter((ObservedInputQueue, queue.Queue))
        monkeypatch.setattr(
            pipelined_io, "_queue", SimpleNamespace(
                Queue=lambda **kw: next(queues)(**kw), Full=queue.Full, Empty=queue.Empty,
            ),
        )
        in_dir, out_dir = tmp_path / "in", tmp_path / "out"
        in_dir.mkdir()
        for i in range(3):
            (in_dir / f"{i}.ndjson").write_bytes(_make_ndjson_bytes([{"seq": i}]))
        config = PipelineConfig(
            name="pipelined-reader-eof",
            pipelined_io=True,
            on_error="abort",
            batch_size=1 if mode == "batch-limit" else None,
            source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
            serializer_in={"type": "ndjson"},
            transforms=[{"type": "rename", "fields": {"seq": "id"}}],
            serializer_out={"type": "ndjson"},
            sinks=[{
                "type": "local", "path": str(out_dir), "filename_template": "{source_stem}.ndjson",
            }],
        )
        executor = PipelineExecutor()
        apply = executor._apply_global_transforms
        stages = iter((eof_full, eof_queued))
        stop = threading.Event()

        def paused_transform(*args, **kwargs):
            # Even if stage 2 wakes first on timeout, leave one queued input
            # until the EOF put succeeds. An evicting producer cannot pass.
            gate = next(stages, None)
            if gate is not None:
                assert gate.wait(10), "reader did not reach the expected EOF boundary"
            if mode == "error":
                raise TramError("aborted while consumer held admitted input")
            if mode == "request-stop":
                stop.set()
            return apply(*args, **kwargs)

        monkeypatch.setattr(executor, "_apply_global_transforms", paused_transform)
        result = executor.batch_run(config, stop_event=stop)
        assert not any(t.name.endswith("-pipelined-reader-eof") for t in threading.enumerate())
        delivered = [json.loads(p.read_bytes())["id"] for p in sorted(out_dir.glob("*.ndjson"))]
        if mode == "error":
            assert result.status == RunStatus.FAILED
            assert "aborted while consumer held admitted input" in (result.error or "")
            assert delivered == []
        elif mode == "request-stop":
            assert result.status == RunStatus.ABORTED, result.error
            assert (result.records_in, result.records_out, delivered) == (1, 1, [0])
        elif mode == "batch-limit":
            assert result.status == RunStatus.SUCCESS, result.error
            assert (result.records_in, result.records_out, delivered) == (1, 1, [0])
        else:
            assert result.status == RunStatus.SUCCESS, result.error
            assert (result.records_in, result.records_out, delivered) == (3, 3, [0, 1, 2])

    def test_final_output_queue_close_observes_late_writer_failure(self, tmp_path, monkeypatch):
        writer_started = threading.Event()
        closing_full_queue = threading.Event()
        watchdog_fired = []

        class Sources(BaseSource):
            def read(self):
                yield b'{"id":0}', {}
                assert writer_started.wait(5)
                yield b'{"id":1}', {}
                yield b'{"id":2}', {}

        class FailingSink(BaseSink):
            delivery_capability = SinkCapability(tier=DeliveryTier.FSYNCED_LOCAL, replay_safe=False)

            def write(self, data, meta):
                writer_started.set()
                assert closing_full_queue.wait(5), "processor never reached the full output queue at EOF"
                raise RuntimeError("late writer failure")

            def commit(self, *, deadline=None):
                return SinkCommitReceipt(sink_key="fail", tier=DeliveryTier.FSYNCED_LOCAL, confirmed=True)

        class ObservedOutputQueue(queue.Queue):
            def put(self, item, block=True, timeout=None):
                if not isinstance(item, tuple) and self.full():
                    closing_full_queue.set()
                    # A dead sole consumer cannot free a slot. Bound only an
                    # otherwise unbounded put, so regressions fail rather than
                    # hanging the entire test process.
                    if timeout is None:
                        try:
                            return super().put(item, block, 2.0)
                        except queue.Full:
                            watchdog_fired.append(True)
                            raise
                return super().put(item, block, timeout)

        queues = iter((queue.Queue, ObservedOutputQueue))
        monkeypatch.setattr(
            pipelined_io, "_queue", SimpleNamespace(
                Queue=lambda **kw: next(queues)(**kw), Full=queue.Full, Empty=queue.Empty,
            ),
        )
        cfg = PipelineConfig(
            name="eof-writer-failure", pipelined_io=True, on_error="abort",
            source={"type": "local", "path": str(tmp_path)},
            serializer_in={"type": "ndjson"}, serializer_out={"type": "ndjson"},
            transforms=[{"type": "rename", "fields": {"id": "seq"}}],
            sinks=[{"type": "local", "path": str(tmp_path / "out")}],
        )
        executor = PipelineExecutor()
        monkeypatch.setattr(executor, "_build_source", lambda *_: Sources({}))
        monkeypatch.setattr(
            executor, "_build_sinks", lambda *_: [(FailingSink({}), None, [], cfg.sinks[0], None)],
        )
        result = executor.batch_run(cfg)
        assert closing_full_queue.is_set()
        assert not watchdog_fired, "unbounded EOF enqueue stalled after the sole writer exited"
        assert result.status == RunStatus.FAILED
        assert "late writer failure" in (result.error or "")
        assert not any(t.name.endswith("-eof-writer-failure") for t in threading.enumerate())

    def test_pipelined_io_stateful_transform_parity(self, tmp_path: Path):
        in_dir = tmp_path / "in"
        out_seq = tmp_path / "out_seq"
        out_pipe = tmp_path / "out_pipe"
        in_dir.mkdir()
        out_seq.mkdir()
        out_pipe.mkdir()

        base_ts = 1_700_000_000
        for file_idx in range(4):
            batch = [
                {
                    "cell_id": "cell-1",
                    "_polled_at": base_ts + (file_idx * 10 + j) * 60,
                    "octets": 1000 + (file_idx * 10 + j) * 100,
                }
                for j in range(10)
            ]
            (in_dir / f"c_{file_idx:02d}.ndjson").write_bytes(_make_ndjson_bytes(batch))

        def _cfg(out_dir: Path, pipelined: bool) -> PipelineConfig:
            return PipelineConfig(
                name="pipe-stateful",
                pipelined_io=pipelined,
                source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
                serializer_in={"type": "ndjson"},
                transforms=[
                    {
                        "type": "counter_delta",
                        "fields": ["octets"],
                        "key_fields": ["cell_id"],
                        "timestamp_field": "_polled_at",
                    }
                ],
                serializer_out={"type": "ndjson"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.ndjson"}],
            )

        res_seq = PipelineExecutor().batch_run(_cfg(out_seq, False))
        res_pipe = PipelineExecutor().batch_run(_cfg(out_pipe, True))

        assert res_seq.status == RunStatus.SUCCESS
        assert res_pipe.status == RunStatus.SUCCESS
        assert res_pipe.records_in == res_seq.records_in == 40
        assert res_pipe.records_out == res_seq.records_out == 40
        assert (out_pipe / "out.ndjson").read_bytes() == (out_seq / "out.ndjson").read_bytes()

    def test_pipelined_io_error_propagation_and_thread_teardown(self, tmp_path: Path):
        class _ExplodingSource(BaseSource):
            def read(self):
                yield b'{"a": 1}\n', {"source_filename": "ok.ndjson"}
                raise SourceError("reader boom")

        class _ExplodingSink(BaseSink):
            delivery_capability = SinkCapability(tier=DeliveryTier.FSYNCED_LOCAL, replay_safe=False)

            def write(self, data: bytes, meta: dict) -> None:
                raise RuntimeError("writer boom")

            def commit(self, *, deadline=None) -> SinkCommitReceipt:
                return SinkCommitReceipt(
                    sink_key="boom", tier=DeliveryTier.FSYNCED_LOCAL, confirmed=True, notes=""
                )

        # 1. Reader error propagation
        cfg_r = PipelineConfig(
            name="pipe-err-reader",
            pipelined_io=True,
            on_error="abort",
            source={"type": "local", "path": str(tmp_path)},
            serializer_in={"type": "ndjson"},
            serializer_out={"type": "ndjson"},
            sinks=[{"type": "local", "path": str(tmp_path / "out_r")}],
        )
        ex_r = PipelineExecutor()
        with patch.object(ex_r, "_build_source", return_value=_ExplodingSource({})):
            res_r = ex_r.batch_run(cfg_r)
        assert res_r.status == RunStatus.FAILED
        assert "reader boom" in (res_r.error or "")

        # 2. Writer error propagation
        in_dir = tmp_path / "in_w"
        in_dir.mkdir()
        (in_dir / "f1.ndjson").write_bytes(b'{"a": 1}\n')
        (in_dir / "f2.ndjson").write_bytes(b'{"a": 2}\n')
        cfg_w = PipelineConfig(
            name="pipe-err-writer",
            pipelined_io=True,
            on_error="abort",
            source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
            serializer_in={"type": "ndjson"},
            serializer_out={"type": "ndjson"},
            sinks=[{"type": "local", "path": str(tmp_path / "out_w")}],
        )
        ex_w = PipelineExecutor()
        with patch.object(
            ex_w,
            "_build_sinks",
            return_value=[(_ExplodingSink({}), None, [], cfg_w.sinks[0], None)],
        ):
            res_w = ex_w.batch_run(cfg_w)
        assert res_w.status == RunStatus.FAILED
        assert "writer boom" in (res_w.error or "")

        # 3. Verify no leaked reader/writer threads remain alive
        leaked = [
            t.name
            for t in threading.enumerate()
            if t.name.startswith(("tram-reader-pipe-err", "tram-writer-pipe-err"))
        ]
        assert leaked == []


# ── 3. Multi-Process Sharded Batch Execution (process_workers) ───────────────


class TestProcessWorkersSharding:
    def test_validation_rejects_invalid_combinations(self, tmp_path: Path):
        base = {
            "name": "mp-val",
            "source": {"type": "local", "path": str(tmp_path)},
            "serializer_in": {"type": "ndjson"},
            "serializer_out": {"type": "ndjson"},
            "sinks": [{"type": "local", "path": str(tmp_path / "out")}],
        }

        # Bounds check (ge=1, le=32)
        with pytest.raises(ValidationError):
            PipelineConfig(**base, process_workers=0)
        with pytest.raises(ValidationError):
            PipelineConfig(**base, process_workers=33)

        # Rejected with thread_workers > 1
        with pytest.raises(ValidationError, match="thread_workers"):
            PipelineConfig(**base, process_workers=2, thread_workers=2)

        # Rejected with counter_delta
        with pytest.raises(ValidationError, match="process_workers"):
            PipelineConfig(
                **base,
                process_workers=2,
                transforms=[{"type": "counter_delta", "fields": ["octets"]}],
            )

        # Rejected with window_aggregate
        with pytest.raises(ValidationError, match="process_workers"):
            PipelineConfig(
                **base,
                process_workers=2,
                transforms=[
                    {
                        "type": "window_aggregate",
                        "operations": {"c": "count:id"},
                    }
                ],
            )

    def test_split_and_merge_helpers(self):
        ndjson = b"".join(f'{{"i":{i}}}\n'.encode() for i in range(10))
        hdr, slices = split_newline_shards(ndjson, 3, has_header=False)
        assert hdr is None
        assert len(slices) == 3
        assert b"".join(slices) == ndjson
        assert merge_shard_outputs(slices, "ndjson") == ndjson

        csv_raw = b"a,b\n" + b"".join(f"{i},{i*2}\n".encode() for i in range(10))
        chdr, cslices = split_newline_shards(csv_raw, 3, has_header=True)
        assert chdr == b"a,b\n"
        assert len(cslices) == 3
        assert chdr + b"".join(cslices) == csv_raw

    def test_multi_file_process_workers_parity(self, tmp_path: Path):
        in_dir = tmp_path / "in"
        out_p1 = tmp_path / "out_p1"
        out_p2 = tmp_path / "out_p2"
        in_dir.mkdir()
        out_p1.mkdir()
        out_p2.mkdir()

        all_rows = _sample_cdrs(200)
        for idx in range(4):
            chunk_rows = all_rows[idx * 50 : (idx + 1) * 50]
            (in_dir / f"shard_{idx:02d}.ndjson").write_bytes(_make_ndjson_bytes(chunk_rows))

        transforms = [
            {"type": "rename", "fields": {"msisdn": "subscriber_id", "charge_amount": "amount"}},
            {"type": "cast", "fields": {"amount": "float", "cell_id": "int"}},
            {"type": "add_field", "fields": {"total_bytes": "bytes_up + bytes_down", "tag": "'mp'"}},
            {"type": "filter", "condition": "duration_s >= 300"},
            {
                "type": "project",
                "fields": {
                    "id": "record_id",
                    "subscriber_id": "subscriber_id",
                    "total_bytes": "total_bytes",
                    "amount": "amount",
                    "tag": "tag",
                },
            },
        ]

        def _cfg(out_dir: Path, pw: int) -> PipelineConfig:
            return PipelineConfig(
                name="mp-multifile",
                process_workers=pw,
                source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
                serializer_in={"type": "ndjson"},
                transforms=transforms,
                serializer_out={"type": "ndjson"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.ndjson"}],
            )

        res1 = PipelineExecutor().batch_run(_cfg(out_p1, 1))
        res2 = PipelineExecutor().batch_run(_cfg(out_p2, 2))

        assert res1.status == RunStatus.SUCCESS
        assert res2.status == RunStatus.SUCCESS
        assert res2.records_in == res1.records_in == 200
        assert res2.records_out == res1.records_out
        assert res2.bytes_in == res1.bytes_in
        assert (out_p2 / "out.ndjson").read_bytes() == (out_p1 / "out.ndjson").read_bytes()

    def test_single_file_byte_range_shard_parity_ndjson_and_csv(self, tmp_path: Path):
        rows = _sample_cdrs(250)  # > 4096 bytes for both NDJSON and CSV

        # 1. NDJSON byte-range sharding
        in_nd = tmp_path / "in_nd"
        out_nd1 = tmp_path / "out_nd1"
        out_nd2 = tmp_path / "out_nd2"
        in_nd.mkdir()
        out_nd1.mkdir()
        out_nd2.mkdir()
        (in_nd / "single.ndjson").write_bytes(_make_ndjson_bytes(rows))

        def _nd_cfg(out_dir: Path, pw: int) -> PipelineConfig:
            return PipelineConfig(
                name="mp-byterange-nd",
                process_workers=pw,
                source={"type": "local", "path": str(in_nd), "file_pattern": "*.ndjson"},
                serializer_in={"type": "ndjson"},
                transforms=[
                    {"type": "filter", "condition": "duration_s > 400"},
                    {"type": "project", "fields": {"id": "record_id", "dur": "duration_s"}},
                ],
                serializer_out={"type": "ndjson"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.ndjson"}],
            )

        r_nd1 = PipelineExecutor().batch_run(_nd_cfg(out_nd1, 1))
        r_nd2 = PipelineExecutor().batch_run(_nd_cfg(out_nd2, 2))
        assert r_nd1.status == RunStatus.SUCCESS
        assert r_nd2.status == RunStatus.SUCCESS
        assert r_nd2.records_in == r_nd1.records_in == 250
        assert r_nd2.records_out == r_nd1.records_out
        assert (out_nd2 / "out.ndjson").read_bytes() == (out_nd1 / "out.ndjson").read_bytes()

        # 2. CSV byte-range sharding
        in_csv = tmp_path / "in_csv"
        out_csv1 = tmp_path / "out_csv1"
        out_csv2 = tmp_path / "out_csv2"
        in_csv.mkdir()
        out_csv1.mkdir()
        out_csv2.mkdir()
        (in_csv / "single.csv").write_bytes(_make_csv_bytes(rows))

        def _csv_cfg(out_dir: Path, pw: int) -> PipelineConfig:
            return PipelineConfig(
                name="mp-byterange-csv",
                process_workers=pw,
                source={"type": "local", "path": str(in_csv), "file_pattern": "*.csv"},
                serializer_in={"type": "csv"},
                transforms=[
                    {"type": "cast", "fields": {"duration_s": "int"}},
                    {"type": "filter", "condition": "duration_s > 400"},
                    {"type": "project", "fields": {"id": "record_id", "dur": "duration_s"}},
                ],
                serializer_out={"type": "csv"},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.csv"}],
            )

        r_csv1 = PipelineExecutor().batch_run(_csv_cfg(out_csv1, 1))
        r_csv2 = PipelineExecutor().batch_run(_csv_cfg(out_csv2, 2))
        assert r_csv1.status == RunStatus.SUCCESS
        assert r_csv2.status == RunStatus.SUCCESS
        assert r_csv2.records_in == r_csv1.records_in == 250
        assert r_csv2.records_out == r_csv1.records_out
        ser = CsvSerializer({})
        assert ser.parse((out_csv2 / "out.csv").read_bytes()) == ser.parse(
            (out_csv1 / "out.csv").read_bytes()
        )

    def test_ineligible_small_single_chunk_falls_back_cleanly(self, tmp_path: Path):
        in_dir = tmp_path / "in_small"
        out_dir = tmp_path / "out_small"
        in_dir.mkdir()
        out_dir.mkdir()
        (in_dir / "tiny.ndjson").write_bytes(b'{"a":1}\n{"a":2}\n')

        cfg = PipelineConfig(
            name="mp-small-fallback",
            process_workers=2,
            source={"type": "local", "path": str(in_dir), "file_pattern": "*.ndjson"},
            serializer_in={"type": "ndjson"},
            transforms=[{"type": "add_field", "fields": {"b": "a + 1"}}],
            serializer_out={"type": "ndjson"},
            sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.ndjson"}],
        )
        res = PipelineExecutor().batch_run(cfg)
        assert res.status == RunStatus.SUCCESS
        assert res.records_in == 2
        assert res.records_out == 2


# ── 4. Zero-Dict pyarrow.compute Columnar Fast Lane ──────────────────────────


class TestColumnarFastLane:
    def test_eligibility_gate(self, tmp_path: Path):
        base = {
            "name": "col-elig",
            "source": {"type": "local", "path": str(tmp_path)},
            "serializer_in": {"type": "csv"},
            "serializer_out": {"type": "parquet"},
            "transforms": [
                {"type": "cast", "fields": {"duration_s": "int"}},
                {"type": "filter", "condition": "duration_s > 100 and event_type == 'voice'"},
                {"type": "rename", "fields": {"msisdn": "sub"}},
                {"type": "drop", "fields": ["bytes_up"]},
                {"type": "project", "fields": {"id": "record_id", "sub": "sub", "dur": "duration_s"}},
                {"type": "limit", "count": 50},
            ],
            "sinks": [{"type": "local", "path": str(tmp_path / "out")}],
        }
        assert columnar_lane_eligible(PipelineConfig(**base)) is True

        # Rejects JSON / NDJSON
        assert columnar_lane_eligible(PipelineConfig(**{**base, "serializer_in": {"type": "json"}})) is False
        assert columnar_lane_eligible(PipelineConfig(**{**base, "serializer_out": {"type": "ndjson"}})) is False

        # Rejects DLQ
        assert (
            columnar_lane_eligible(
                PipelineConfig(**{**base, "dlq": {"type": "local", "path": str(tmp_path / "dlq")}})
            )
            is False
        )

        # Rejects sink condition / field template
        assert (
            columnar_lane_eligible(
                PipelineConfig(
                    **{
                        **base,
                        "sinks": [{"type": "local", "path": str(tmp_path / "out"), "condition": "dur > 0"}],
                    }
                )
            )
            is False
        )
        assert (
            columnar_lane_eligible(
                PipelineConfig(
                    **{
                        **base,
                        "sinks": [
                            {
                                "type": "local",
                                "path": str(tmp_path / "out"),
                                "filename_template": "{field.sub}.parquet",
                            }
                        ],
                    }
                )
            )
            is False
        )

        # Rejects unsupported transform (add_field)
        assert (
            columnar_lane_eligible(
                PipelineConfig(
                    **{
                        **base,
                        "transforms": [{"type": "add_field", "fields": {"x": "1 + 2"}}],
                    }
                )
            )
            is False
        )

    @pytest.mark.skipif(not HAS_PYARROW, reason="pyarrow not installed")
    def test_csv_to_csv_columnar_parity_and_bypasses_dict_parse(self, tmp_path: Path):
        in_dir = tmp_path / "in"
        out_col = tmp_path / "out_col"
        out_row = tmp_path / "out_row"
        in_dir.mkdir()
        out_col.mkdir()
        out_row.mkdir()

        rows = _sample_cdrs(150)
        (in_dir / "input.csv").write_bytes(_make_csv_bytes(rows))

        transforms = [
            {"type": "cast", "fields": {"duration_s": "int", "charge_amount": "float", "roaming": "bool"}},
            {"type": "filter", "condition": "duration_s > 400 and event_type in ('voice', 'data') and not (rat == '3G')"},
            {"type": "rename", "fields": {"msisdn": "subscriber_id"}},
            {"type": "drop", "fields": ["bytes_up", "bytes_down"]},
            {
                "type": "project",
                "fields": {
                    "id": "record_id",
                    "subscriber_id": "subscriber_id",
                    "event": "event_type",
                    "dur": "duration_s",
                    "charge": "charge_amount",
                    "roaming": "roaming",
                },
            },
            {"type": "limit", "count": 20},
        ]

        cfg_col = PipelineConfig(
            name="col-csv-csv",
            source={"type": "local", "path": str(in_dir), "file_pattern": "input.csv"},
            serializer_in={"type": "csv"},
            transforms=transforms,
            serializer_out={"type": "csv"},
            sinks=[{"type": "local", "path": str(out_col), "filename_template": "out.csv"}],
        )
        cfg_row = PipelineConfig(
            name="row-csv-csv",
            source={"type": "local", "path": str(in_dir), "file_pattern": "input.csv"},
            serializer_in={"type": "csv"},
            transforms=transforms,
            serializer_out={"type": "csv"},
            sinks=[{"type": "local", "path": str(out_row), "filename_template": "out.csv"}],
        )

        # Verify CsvSerializer.parse is NOT called on the columnar fast lane.
        with patch.object(CsvSerializer, "parse", side_effect=AssertionError("should bypass CsvSerializer.parse")):
            res_col = PipelineExecutor().batch_run(cfg_col)

        # Force row-based path by patching columnar_lane_eligible -> False.
        with patch("tram.pipeline.columnar_lane.columnar_lane_eligible", return_value=False):
            res_row = PipelineExecutor().batch_run(cfg_row)

        assert res_col.status == RunStatus.SUCCESS
        assert res_row.status == RunStatus.SUCCESS
        assert res_col.records_in == res_row.records_in == 150
        assert res_col.records_out == res_row.records_out == 20

        ser = CsvSerializer({})
        assert ser.parse((out_col / "out.csv").read_bytes()) == ser.parse(
            (out_row / "out.csv").read_bytes()
        )

    @pytest.mark.skipif(not HAS_PYARROW, reason="pyarrow not installed")
    def test_parquet_to_parquet_and_csv_columnar_parity(self, tmp_path: Path):
        in_dir = tmp_path / "in_pq"
        out_pq_col = tmp_path / "out_pq_col"
        out_pq_row = tmp_path / "out_pq_row"
        out_csv_col = tmp_path / "out_csv_col"
        out_csv_row = tmp_path / "out_csv_row"
        for d in (in_dir, out_pq_col, out_pq_row, out_csv_col, out_csv_row):
            d.mkdir()

        rows = _sample_cdrs(100)
        (in_dir / "input.parquet").write_bytes(_make_parquet_bytes(rows))

        transforms = [
            {"type": "filter", "condition": "duration_s >= 600 or charge_amount > 40.0"},
            {"type": "rename", "fields": {"msisdn": "sub_id"}},
            {"type": "drop", "fields": ["bytes_down"]},
            {"type": "cast", "fields": {"cell_id": "str"}},
            {
                "type": "project",
                "fields": {
                    "id": "record_id",
                    "sub_id": "sub_id",
                    "dur": "duration_s",
                    "cell": "cell_id",
                    "roaming": "roaming",
                },
            },
            {"type": "limit", "count": 35},
        ]

        def _cfg(out_dir: Path, out_type: str, fname: str) -> PipelineConfig:
            return PipelineConfig(
                name=f"col-pq-{out_type}",
                source={"type": "local", "path": str(in_dir), "file_pattern": "input.parquet"},
                serializer_in={"type": "parquet"},
                transforms=transforms,
                serializer_out={"type": out_type},
                sinks=[{"type": "local", "path": str(out_dir), "filename_template": fname}],
            )

        with patch.object(
            ParquetSerializer, "parse", side_effect=AssertionError("should bypass ParquetSerializer.parse")
        ):
            r_pq_col = PipelineExecutor().batch_run(_cfg(out_pq_col, "parquet", "out.parquet"))
            r_csv_col = PipelineExecutor().batch_run(_cfg(out_csv_col, "csv", "out.csv"))

        with patch("tram.pipeline.columnar_lane.columnar_lane_eligible", return_value=False):
            r_pq_row = PipelineExecutor().batch_run(_cfg(out_pq_row, "parquet", "out.parquet"))
            r_csv_row = PipelineExecutor().batch_run(_cfg(out_csv_row, "csv", "out.csv"))

        assert r_pq_col.status == r_pq_row.status == RunStatus.SUCCESS
        assert r_pq_col.records_out == r_pq_row.records_out == 35
        pq_ser = ParquetSerializer({})
        assert pq_ser.parse((out_pq_col / "out.parquet").read_bytes()) == pq_ser.parse(
            (out_pq_row / "out.parquet").read_bytes()
        )

        assert r_csv_col.status == r_csv_row.status == RunStatus.SUCCESS
        assert r_csv_col.records_out == r_csv_row.records_out == 35
        csv_ser = CsvSerializer({})
        assert csv_ser.parse((out_csv_col / "out.csv").read_bytes()) == csv_ser.parse(
            (out_csv_row / "out.csv").read_bytes()
        )

    def test_no_transform_csv_hits_byte_passthrough_before_columnar_lane(self, tmp_path: Path):
        in_dir = tmp_path / "in_bp"
        out_dir = tmp_path / "out_bp"
        in_dir.mkdir()
        out_dir.mkdir()
        raw = b"a,b\n1,2\n3,4\n"
        (in_dir / "plain.csv").write_bytes(raw)

        cfg = PipelineConfig(
            name="bp-precedence",
            source={"type": "local", "path": str(in_dir), "file_pattern": "plain.csv"},
            serializer_in={"type": "csv"},
            transforms=[],
            serializer_out={"type": "csv"},
            sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.csv"}],
        )
        with patch(
            "tram.pipeline.columnar_lane.try_process_chunk",
            side_effect=AssertionError("byte_passthrough should run before columnar_lane"),
        ):
            res = PipelineExecutor().batch_run(cfg)

        assert res.status == RunStatus.SUCCESS
        assert (out_dir / "out.csv").read_bytes() == raw

    def test_columnar_lane_transparent_fallback_on_type_mismatch(self, tmp_path: Path):
        in_dir = tmp_path / "in_fb"
        out_dir = tmp_path / "out_fb"
        in_dir.mkdir()
        out_dir.mkdir()
        # CSV without cast: duration_s is string, filter compares > 100 -> Python raises TypeError
        (in_dir / "bad.csv").write_bytes(b"id,duration_s\n1,200\n2,50\n")

        cfg = PipelineConfig(
            name="col-fallback",
            on_error="abort",
            source={"type": "local", "path": str(in_dir), "file_pattern": "bad.csv"},
            serializer_in={"type": "csv"},
            transforms=[{"type": "filter", "condition": "duration_s > 100"}],
            serializer_out={"type": "csv"},
            sinks=[{"type": "local", "path": str(out_dir), "filename_template": "out.csv"}],
        )
        # Should transparently fall back to row path and fail identically under on_error=abort.
        res = PipelineExecutor().batch_run(cfg)
        assert res.status == RunStatus.FAILED


# ── Review regression tests (v1.10 independent full-diff review) ────────────


def test_config_schema_has_local_mmap_chunk_bytes_description() -> None:
    """SCHEMA_FIELDS must import cleanly and document source/local/mmap_chunk_bytes."""
    from tram.api.config_schema import SCHEMA_FIELDS

    local_fields = {f["name"]: f for f in SCHEMA_FIELDS["source"]["local"]}
    assert "mmap_chunk_bytes" in local_fields
    assert local_fields["mmap_chunk_bytes"].get("description")


@pytest.mark.skipif(not HAS_PYARROW, reason="pyarrow not installed")
def test_columnar_lane_not_equal_with_nulls_matches_python_parity(tmp_path: Path) -> None:
    """In Python, None != 1 is True; columnar_lane must not turn it into False."""

    src_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()

    table = pa.table({"id": [1, 2, 3], "val": pa.array([1, None, 2], type=pa.int64())})
    pq.write_table(table, src_dir / "data.parquet")

    cfg = PipelineConfig.model_validate(
        {
            "name": "col-neq-null-parity",
            "source": {"type": "local", "path": str(src_dir), "file_pattern": "*.parquet"},
            "serializer_in": {"type": "parquet"},
            "transforms": [{"type": "filter", "condition": "val != 1"}],
            "serializer_out": {"type": "parquet"},
            "sinks": [{"type": "local", "path": str(out_dir), "filename_template": "out.parquet"}],
        }
    )
    res = PipelineExecutor().batch_run(cfg)
    assert res.status == RunStatus.SUCCESS
    # Both val=None (id=2) and val=2 (id=3) satisfy `val != 1` in Python.
    assert res.records_in == 3
    assert res.records_out == 2
    out_tbl = pq.read_table(out_dir / "out.parquet")
    assert out_tbl.column("id").to_pylist() == [2, 3]


def test_pipelined_io_batch_size_early_stop_finalizes_sink(tmp_path: Path) -> None:
    """When batch_size triggers early stop in pipelined_io, staged sink output must still publish."""
    src_dir = tmp_path / "in"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()

    lines = "\n".join(f'{{"id": {i}, "v": {i * 10}}}' for i in range(10)) + "\n"
    (src_dir / "a.ndjson").write_text(lines, encoding="utf-8")
    (src_dir / "b.ndjson").write_text(lines, encoding="utf-8")

    cfg = PipelineConfig.model_validate(
        {
            "name": "pio-batch-size-finalize",
            "pipelined_io": True,
            "batch_size": 10,
            "source": {"type": "local", "path": str(src_dir), "file_pattern": "*.ndjson"},
            "serializer_in": {"type": "ndjson"},
            "transforms": [{"type": "rename", "fields": {"v": "val"}}],
            "serializer_out": {"type": "ndjson"},
            "sinks": [
                {
                    "type": "local",
                    "path": str(out_dir),
                    "filename_template": "{source_stem}.out.ndjson",
                }
            ],
        }
    )
    res = PipelineExecutor().batch_run(cfg)
    assert res.status == RunStatus.SUCCESS
    assert res.records_in == 10
    assert res.records_out == 10
    published = sorted(p.name for p in out_dir.glob("*.ndjson"))
    assert published == ["a.out.ndjson"]
