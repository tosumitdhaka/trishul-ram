"""Ordinary self-contained local Protobuf schema identity compatibility."""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tram.core.exceptions import SerializerError
from tram.serializers.protobuf_serializer import (
    _MODULE_CACHE,
    _MODULE_CACHE_MAX,
    ProtobufSerializer,
    _local_compile_cache_key,
    _proto_content_hash,
    _registry_configured,
    _reserved_descriptor_names,
    _single_local_source,
)

ROWS = [
    dict(row_id=3, display_name="North café", signed_value=-17, enabled=True, ticks=[-2, 0, 5]),
    dict(row_id=7, display_name="South β", signed_value=21, enabled=True, ticks=[12, -3]),
    dict(row_id=12, display_name="East", signed_value=-1, enabled=True, ticks=[1, 2, 3, 0]),
]
EXPECTED_JSON = json.dumps(ROWS, ensure_ascii=False, separators=(",", ":")).encode()
EXPECTED_SHA = {"alpha": "c021f2d3e00e0680dc0f352ce657ba59bc52596fa3ce41ef6eedca8d31f6ba6f",
                "beta": "379c9ce2957ed61ced3ae4d7271619b5f1b4e9f80f677da2186a5cd45c61e0a2"}


@pytest.fixture
def real_sdk():
    protoc = pytest.importorskip("grpc_tools.protoc")
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    with patch.dict(_MODULE_CACHE, clear=True):
        yield protoc, descriptor_pb2, descriptor_pool, message_factory


def _schema(folder, label, filename="record.proto"):
    folder.mkdir(parents=True)
    offset = 0 if label == "alpha" else 10
    path = folder / filename
    path.write_text(
        f'syntax = "proto3"; package a0801.{label}; message Record {{ '
        f"uint32 row_id={1+offset}; string display_name={2+offset}; "
        f"sint32 signed_value={3+offset}; bool enabled={4+offset}; "
        f"repeated sint32 ticks={5+offset}; }}"
    )
    return path


def _serializer(path):
    return ProtobufSerializer({"schema_file": str(path), "message_class": "Record",
                               "framing": "length_delimited", "preserve_keys": True})


def _config(path):
    return {"type": "protobuf", "schema_file": str(path), "message_class": "Record",
            "framing": "length_delimited", "preserve_keys": True}


def _oracle(path, label, sdk):
    protoc, descriptor_pb2, descriptor_pool, message_factory = sdk
    descriptor_path = path.parent / "oracle.desc"
    assert protoc.main(["", f"-I{path.parent}", f"--descriptor_set_out={descriptor_path}", str(path)]) == 0
    descriptors = descriptor_pb2.FileDescriptorSet.FromString(descriptor_path.read_bytes())
    assert len(descriptors.file) == 1
    pool = descriptor_pool.DescriptorPool()
    file_descriptor = pool.AddSerializedFile(descriptors.file[0].SerializeToString())
    assert file_descriptor.name == path.name
    cls = message_factory.GetMessageClass(file_descriptor.message_types_by_name["Record"])
    assert cls.DESCRIPTOR.full_name == f"a0801.{label}.Record"
    parts = [cls(**row).SerializeToString(deterministic=True) for row in ROWS]
    wire = b"".join(len(p).to_bytes(4, "big") + p for p in parts)
    assert len(wire) == 74 and hashlib.sha256(wire).hexdigest() == EXPECTED_SHA[label]
    return cls, wire


def _verify(ser, label, path, wire, oracle_cls):
    parsed = ser.parse(wire)
    assert parsed == ROWS and [list(r) for r in parsed] == [list(r) for r in ROWS]
    assert list(ser.parse_chunks(wire, 2)) == [ROWS[:2], ROWS[2:]]
    assert ser.serialize(ROWS) == wire
    cls = ser._get_message_class()
    assert cls.DESCRIPTOR.full_name == f"a0801.{label}.Record"
    assert cls.DESCRIPTOR.file.name == path.name
    assert [f.number for f in cls.DESCRIPTOR.fields] == [f.number for f in oracle_cls.DESCRIPTOR.fields]
    return cls


@pytest.mark.parametrize("reverse", [False, True], ids=["alpha-beta", "beta-alpha"])
def test_valid_same_basename_distinct_schema_direct(tmp_path, real_sdk, reverse):
    slots = [(label, _schema(tmp_path / label, label)) for label in ("alpha", "beta")]
    if reverse:
        slots.reverse()
    oracles = [_oracle(path, label, real_sdk) for label, path in slots]
    serializers = [_serializer(path) for _, path in slots]
    classes = [
        _verify(ser, label, path, wire, cls)
        for ser, (label, path), (cls, wire) in zip(serializers, slots, oracles)
    ]
    assert classes[0].DESCRIPTOR.file.pool is not classes[1].DESCRIPTOR.file.pool
    assert all(c.DESCRIPTOR.file.pool is not real_sdk[2].Default() for c in classes)
    assert _verify(serializers[0], *slots[0], oracles[0][1], oracles[0][0]) is classes[0]
    assert len(_MODULE_CACHE) == 2


@pytest.mark.parametrize("reverse", [False, True], ids=["alpha-beta", "beta-alpha"])
def test_valid_same_basename_distinct_schema_cli(tmp_path, real_sdk, reverse):
    slots = [(label, _schema(tmp_path / label, label)) for label in ("alpha", "beta")]
    if reverse:
        slots.reverse()
    (first_label, first), (second_label, second) = slots
    _, first_wire = _oracle(first, first_label, real_sdk)
    _, second_wire = _oracle(second, second_label, real_sdk)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "input.pb").write_bytes(first_wire)

    def run(src, sin, sout, folder, ext):
        folder.mkdir()
        output = folder / "output"
        output.mkdir()
        pipeline = {"name": "ordinary-a0801", "enabled": False, "schedule": {"type": "manual"},
                    "source": {"type": "local", "path": str(src), "file_pattern": "*.pb"},
                    "serializer_in": sin, "serializer_out": sout,
                    "sinks": [{"type": "local", "path": str(output), "file_mode": "single",
                               "filename_template": f"part.{ext}"}],
                    "protobuf_passthrough": False, "on_error": "abort"}
        config = folder / "pipeline.yaml"
        config.write_text(yaml.safe_dump({"version": "1", "pipeline": pipeline}))
        home = folder / "home"
        (home / "tmp").mkdir(parents=True)
        env = {"PATH": str(Path(sys.executable).parent) + ":/usr/bin:/bin",
               "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "HOME": str(home),
               "TMPDIR": str(home / "tmp"), "XDG_STATE_HOME": str(home / "state"),
               "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "TZ": "UTC", "LC_ALL": "C.UTF-8", "NO_COLOR": "1"}
        result = subprocess.run([sys.executable, "-c", "from tram.cli.main import app; app()", "run", str(config)],
                                cwd=folder, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "3 records in, 3 out, 0 skipped" in " ".join((result.stdout + result.stderr).split())
        assert len(list(output.iterdir())) == 1
        return output / f"part.{ext}"

    out = run(inputs, _config(first), _config(second), tmp_path / "wire", "pb")
    assert out.read_bytes() == second_wire
    readback = run(out.parent, _config(second), {"type": "json", "ensure_ascii": False},
                   tmp_path / "json", "json")
    assert readback.read_bytes() == EXPECTED_JSON
    assert json.loads(readback.read_bytes()) == ROWS


@pytest.mark.parametrize("reverse", [False, True], ids=["same-other", "other-same"])
def test_same_text_different_basename_keeps_descriptor_identity(tmp_path, real_sdk, reverse):
    paths = [_schema(tmp_path / label, "beta", filename) for label, filename in
             (("one", "record.proto"), ("two", "other_record.proto"))]
    if reverse:
        paths.reverse()
    assert paths[0].read_bytes() == paths[1].read_bytes()
    assert _proto_content_hash(str(paths[0])) != _proto_content_hash(str(paths[1]))
    classes = []
    for path in paths:
        oracle_cls, wire = _oracle(path, "beta", real_sdk)
        classes.append(_verify(_serializer(path), "beta", path, wire, oracle_cls))
    assert classes[0] is not classes[1]
    assert classes[0].DESCRIPTOR.file.pool is not classes[1].DESCRIPTOR.file.pool


def test_shared_bounded_lru_mode_and_mtime_identity(tmp_path, real_sdk):
    protoc, _, _, _ = real_sdk
    a = _schema(tmp_path / "first", "alpha")
    b = _schema(tmp_path / "copy", "alpha")
    digest = _proto_content_hash(str(a))
    key = _local_compile_cache_key(digest)
    assert _proto_content_hash(str(b)) == digest
    legacy = object()
    _MODULE_CACHE[digest] = legacy  # data-only distinct compile-context marker
    original = protoc.main
    with patch.object(protoc, "main", wraps=original) as compile_spy:
        held = _serializer(a)
        first = held._get_message_class()
        for time in (1000, 2000, 3000):
            os.utime(b, (time, time))
            assert _serializer(b)._get_message_class() is first
        assert compile_spy.call_count == 1
        assert _MODULE_CACHE[digest] is legacy and key in _MODULE_CACHE
        for n in range(_MODULE_CACHE_MAX):
            path = _schema(tmp_path / f"schema-{n}", "alpha", f"ordinary_{n}.proto")
            assert _serializer(path)._get_message_class().DESCRIPTOR.file.name == path.name
            assert len(_MODULE_CACHE) <= _MODULE_CACHE_MAX
        assert len(_MODULE_CACHE) == _MODULE_CACHE_MAX and key not in _MODULE_CACHE and digest not in _MODULE_CACHE
        assert held._get_message_class() is first and held.parse(held.serialize(ROWS)) == ROWS
        result = _serializer(a)._get_message_class()
        assert result is not first and result.DESCRIPTOR.full_name == first.DESCRIPTOR.full_name
        assert compile_spy.call_count == _MODULE_CACHE_MAX + 2
        assert len(_MODULE_CACHE) == _MODULE_CACHE_MAX


def test_valid_asset_revision_during_compile_does_not_publish_stale_identity(tmp_path, real_sdk):
    protoc, _, _, _ = real_sdk
    path = _schema(tmp_path / "revision", "alpha")
    old = _proto_content_hash(str(path))
    original = protoc.main

    def compile_then_normal_asset_update(args):
        ret = original(args)
        assert ret == 0
        # A normal replacement with another valid schema revision after
        # protoc compiled the immutable selected-source snapshot.
        path.write_text(path.read_text().replace("a0801.alpha", "a0801.beta"))
        return ret

    with patch.object(protoc, "main", side_effect=compile_then_normal_asset_update):
        with pytest.raises(SerializerError, match="Proto schema changed during compilation"):
            _serializer(path)._get_message_class()
    assert _local_compile_cache_key(old) not in _MODULE_CACHE
    cls = _serializer(path)._get_message_class()
    assert cls.DESCRIPTOR.full_name == "a0801.beta.Record"
    assert _local_compile_cache_key(_proto_content_hash(str(path))) in _MODULE_CACHE


def test_context_discriminator_and_reserved_names_are_data_only(tmp_path):
    from types import SimpleNamespace

    path = _schema(tmp_path / "local", "alpha")
    digest = _proto_content_hash(str(path))
    assert _single_local_source(str(path), False)
    assert not _single_local_source(str(path), True)
    assert _local_compile_cache_key(digest) != digest
    (path.parent / "normal_sibling.proto").write_text('syntax="proto3"; message Sibling { uint32 id=1; }')
    assert not _single_local_source(str(path), False)
    assert _reserved_descriptor_names("google.protobuf", [])
    assert _reserved_descriptor_names("google.protobuf.example", [])
    assert _reserved_descriptor_names("google", [SimpleNamespace(name="protobuf", nested_type=[])])
    assert not _reserved_descriptor_names("ordinary", [SimpleNamespace(name="Record", nested_type=[])])

def test_all_registry_configuration_presence_modes_keep_legacy_context(tmp_path):
    # Presence metadata only: not an actual registry config, ID, credential or client.
    path = _schema(tmp_path / "local", "alpha")
    digest = _proto_content_hash(str(path))
    fields = ("url_present", "subject_present", "id_present", "username_present", "password_present")
    for flags in itertools.product((False, True), repeat=len(fields)):
        configured = _registry_configured(**dict(zip(fields, flags)))
        assert configured == any(flags)
        isolated = _single_local_source(str(path), configured)
        assert isolated is (not any(flags))
        assert (_local_compile_cache_key(digest) if isolated else digest) == (
            digest if any(flags) else _local_compile_cache_key(digest)
        )
