"""Wire fidelity, lifecycle and allocation guards for validated Protobuf passthrough."""

from __future__ import annotations

import struct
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
    from typer.testing import CliRunner

    from tram.cli.main import app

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
    result = CliRunner().invoke(app, ["run", str(path)], color=False)
    if malformed:
        assert result.exit_code != 0, result.output
        assert "Protobuf parse error" in result.output
        assert not list(out.rglob("*"))
        assert (inp / "unit.pb").read_bytes() == raw
        assert not list(ack.rglob("*"))
    else:
        assert result.exit_code == 0, result.output
        assert "3 records in, 3 out, 0 skipped" in result.output
        assert (out / "out.pb").read_bytes() == raw
        assert (ack / "unit.pb").read_bytes() == raw
        assert not (inp / "unit.pb").exists()
