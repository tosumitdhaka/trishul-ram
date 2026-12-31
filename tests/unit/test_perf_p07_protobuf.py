"""Wire fidelity, lifecycle and allocation guards for validated Protobuf passthrough."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from tram.core.context import PipelineRunContext
from tram.core.exceptions import TramError
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.protobuf_passthrough import process_chunk


def frame(msg):
    return struct.pack(">I", len(msg)) + msg


WIRE = frame(b"") + frame(b"\x08\x81\x00\x18\x07") + frame(b"\x08\x02")


def dispatch(raw, sink, ctx):
    from google.protobuf.wrappers_pb2 import UInt64Value

    ser = Mock(config={})
    ser._get_message_class.return_value = UInt64Value
    process_chunk(PipelineExecutor(), raw, {}, ser, ser, [(sink, None, [])], ctx, "abort")


def test_validated_immutable_buffer_and_exact_frame_count():
    pytest.importorskip("google.protobuf")
    out = Mock()
    ctx = PipelineRunContext(pipeline_name="p07")
    dispatch(WIRE, out, ctx)
    payload, meta = out.write.call_args.args
    assert payload is WIRE  # full stream reused, not reassembled after parsing
    assert meta["output_record_count"] == ctx.records_in == ctx.records_out == 3
    assert ctx.bytes_in == ctx.bytes_out == len(WIRE)


@pytest.mark.parametrize("buffer", [bytearray, lambda b: memoryview(bytearray(b)).toreadonly()])
def test_mutable_backing_never_escapes_to_sink(buffer):
    pytest.importorskip("google.protobuf")
    raw = buffer(WIRE)
    out = Mock()
    ctx = PipelineRunContext(pipeline_name="p07")
    dispatch(raw, out, ctx)
    payload, _ = out.write.call_args.args
    backing = raw.obj if isinstance(raw, memoryview) else raw
    backing[-1] = 3
    assert type(payload) is bytes
    assert payload == WIRE


@pytest.mark.parametrize(
    ("tail", "error"),
    [
        (b"\x00", "length prefix"),
        (b"\x00\x00\x00\x03\x08", "Truncated protobuf record"),
        (frame(b"\x08\x80"), "Protobuf parse error"),
    ],
)
def test_invalid_last_frame_never_writes_valid_prefix(tail, error):
    pytest.importorskip("google.protobuf")
    out = Mock()
    ctx = PipelineRunContext(pipeline_name="p07")
    with pytest.raises(TramError, match=error):
        dispatch(WIRE + tail, out, ctx)
    out.write.assert_not_called()
    assert ctx.records_in == ctx.records_out == ctx.bytes_out == 0


def test_empty_stream_is_not_one_empty_message():
    pytest.importorskip("google.protobuf")
    out = Mock()
    ctx = PipelineRunContext(pipeline_name="p07")
    dispatch(b"", out, ctx)
    out.write.assert_not_called()
    assert ctx.records_in == ctx.records_out == 0


@pytest.mark.parametrize("malformed", [False, True])
def test_real_cli_durability_and_ack(tmp_path, malformed):
    pytest.importorskip("grpc_tools.protoc")
    from tram.serializers.protobuf_serializer import _MODULE_CACHE

    inp, out, ack = (tmp_path / x for x in ("input", "output", "acked"))
    inp.mkdir()
    raw = WIRE + (frame(b"\x08\x80") if malformed else b"")
    (inp / "unit.pb").write_bytes(raw)
    schema = tmp_path / "p07smoke.proto"
    schema.write_text('syntax="proto3"; message P07Sample {uint64 value=1;}')
    ser = {
        "type": "protobuf",
        "schema_file": str(schema),
        "message_class": "P07Sample",
        "framing": "length_delimited",
    }
    cfg = {
        "name": "test-p07",
        "protobuf_passthrough": True,
        "on_error": "abort",
        "source": {
            "type": "local",
            "path": str(inp),
            "file_pattern": "*.pb",
            "skip_processed": False,
            "move_after_read": str(ack),
        },
        "serializer_in": ser,
        "serializer_out": ser,
        "sinks": [{"type": "local", "path": str(out), "filename_template": "out.pb"}],
    }
    path = tmp_path / "pipeline.yaml"
    path.write_text(yaml.safe_dump({"pipeline": cfg}))
    # Real protoc mutates a process-global module cache, sys.path, sys.modules
    # and the default protobuf descriptor pool. Run the actual CLI in a fresh
    # child process as operators do, not in the pytest controller's process.
    cache_before = tuple(_MODULE_CACHE.items())
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", "from tram.cli.main import app; app()", "run", str(path)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(root), "NO_COLOR": "1", "COLUMNS": "180"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=30,
    )
    assert tuple(_MODULE_CACHE.items()) == cache_before
    if malformed:
        assert result.returncode != 0, result.stdout
        assert "Protobuf parse error" in result.stdout
        assert not list(out.rglob("*"))
        assert (inp / "unit.pb").read_bytes() == raw
        assert not list(ack.rglob("*"))
    else:
        assert result.returncode == 0, result.stdout
        assert "3 records in, 3 out, 0 skipped" in result.stdout
        assert (out / "out.pb").read_bytes() == raw
        assert (ack / "unit.pb").read_bytes() == raw
        assert not (inp / "unit.pb").exists()
