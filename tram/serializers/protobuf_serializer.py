"""Protobuf serializer — compiles .proto at runtime via grpcio-tools."""
from __future__ import annotations

import atexit
import hashlib
import os
import shutil
import struct
import sys
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterator

from tram.core.exceptions import SerializerError
from tram.interfaces.base_serializer import BaseSerializer
from tram.registry.registry import register_serializer

# Cache: content hash (sha256 over all .proto files in the schema dir) -> compiled module.
# Keyed by content hash (not mtime) so asset-sync mtime churn does not grow the
# cache unboundedly; bounded LRU caps memory in long-lived worker processes.
_MODULE_CACHE: OrderedDict[str, object] = OrderedDict()
_MODULE_CACHE_MAX = 32
_COMPILE_LOCK = threading.RLock()


def _proto_content_hash(schema_abs: str) -> str:
    """Content hash (sha256) of the schema file plus sibling .proto files.

    Compilation in _compile_proto processes every .proto in the directory, so
    the key covers all of them; identical content — even at a different path or
    mtime — maps to the same key and skips recompilation.
    """
    proto_dir = os.path.dirname(schema_abs)
    import glob as _glob
    all_protos = _glob.glob(os.path.join(proto_dir, "*.proto"))
    if not all_protos:
        all_protos = [schema_abs]
    hasher = hashlib.sha256()
    for path in sorted(all_protos):
        hasher.update(os.path.basename(path).encode("utf-8"))
        hasher.update(b"\x00")
        with open(path, "rb") as fh:
            hasher.update(fh.read())
    return hasher.hexdigest()

@register_serializer("protobuf")
class ProtobufSerializer(BaseSerializer):
    """Serialize/deserialize Protobuf data using runtime .proto compilation.
    Requires protobuf>=4.25 and grpcio-tools>=1.64.
    Wire format: length-delimited framing [4-byte BE length][proto bytes] per record.

    Optional Schema Registry config:
        schema_registry_url (str): Base URL.
        schema_registry_subject (str): Subject for latest lookup.
        schema_registry_id (int): Specific schema ID.
        use_magic_bytes (bool): Strip/prepend Confluent framing. Default True.
        preserve_keys (bool): Keep original proto field names (snake_case) in
            decoded records instead of converting to lowerCamelCase. Default
            False (current wire convention: lowerCamelCase).
    """
    def __init__(self, config: dict) -> None:
        super().__init__(config)
        if "schema_file" not in config:
            raise SerializerError("Protobuf serializer requires 'schema_file' config")
        if "message_class" not in config:
            raise SerializerError("Protobuf serializer requires 'message_class' config")
        self.schema_file: str = os.path.abspath(config["schema_file"])
        self.message_class: str = config["message_class"]
        self.framing: str = config.get("framing", "length_delimited")
        self.registry_url: str | None = (
            config.get("schema_registry_url") or os.environ.get("TRAM_SCHEMA_REGISTRY_URL")
        )
        self.registry_username: str | None = (
            config.get("schema_registry_username") or os.environ.get("TRAM_SCHEMA_REGISTRY_USERNAME")
        )
        self.registry_password: str | None = (
            config.get("schema_registry_password") or os.environ.get("TRAM_SCHEMA_REGISTRY_PASSWORD")
        )
        self.registry_subject: str | None = config.get("schema_registry_subject")
        self.registry_id: int | None = config.get("schema_registry_id")
        self.use_magic_bytes: bool = config.get("use_magic_bytes", True)
        self.preserve_keys: bool = config.get("preserve_keys", False)
        self._tmpdir: str | None = None
        self._module = None
        self._msg_class = None
        self._registry_schema_id: int | None = None

    def _compile_proto(self):
        try:
            from grpc_tools import protoc
        except ImportError as exc:
            raise SerializerError(
                "Protobuf serializer requires grpcio-tools — install with: pip install tram[protobuf_ser]"
            ) from exc
        try:
            import google.protobuf  # noqa: F401
        except ImportError as exc:
            raise SerializerError(
                "Protobuf serializer requires protobuf — install with: pip install tram[protobuf_ser]"
            ) from exc

        schema_abs = self.schema_file
        if not os.path.isfile(schema_abs):
            raise SerializerError(f"Proto schema file not found: {schema_abs}")

        cache_key = _proto_content_hash(schema_abs)
        with _COMPILE_LOCK:
            try:
                _MODULE_CACHE.move_to_end(cache_key)
            except KeyError:
                pass  # evicted concurrently — fall through to the compile path
            else:
                return _MODULE_CACHE[cache_key]

            proto_dir = os.path.dirname(schema_abs)
            proto_filename = os.path.basename(schema_abs)

            tmpdir = tempfile.mkdtemp(prefix="tram_proto_")
            self._tmpdir = tmpdir
            atexit.register(shutil.rmtree, tmpdir, True)

            # Compile the entry-point schema AND all other .proto files in the same
            # directory so that import statements (e.g. import "Custom.proto") resolve
            # at Python import time.
            import glob as _glob
            all_protos = _glob.glob(os.path.join(proto_dir, "*.proto"))
            if not all_protos:
                all_protos = [schema_abs]

            ret = protoc.main([
                "",
                f"-I{proto_dir}",
                f"--python_out={tmpdir}",
            ] + all_protos)
            if ret != 0:
                raise SerializerError(f"protoc compilation failed (exit code {ret}) for {schema_abs}")

            if tmpdir not in sys.path:
                sys.path.insert(0, tmpdir)

            module_name = proto_filename.replace(".proto", "_pb2")
            import importlib
            # A prior compile may have imported the same module name from an older
            # tmpdir (stale schema content). Drop it so the fresh compile wins;
            # otherwise importlib would return the outdated module from sys.modules.
            if module_name in sys.modules:
                del sys.modules[module_name]
            try:
                module = importlib.import_module(module_name)
            except ImportError as exc:
                raise SerializerError(f"Failed to import compiled proto module '{module_name}': {exc}") from exc

            _MODULE_CACHE[cache_key] = module
            if len(_MODULE_CACHE) > _MODULE_CACHE_MAX:
                _MODULE_CACHE.popitem(last=False)
            return module

    def _get_message_class(self):
        if self._msg_class is not None:
            return self._msg_class
        if self._module is None:
            self._module = self._compile_proto()
        try:
            self._msg_class = getattr(self._module, self.message_class)
            return self._msg_class
        except AttributeError:
            raise SerializerError(
                f"Message class '{self.message_class}' not found in compiled proto module"
            )

    def _get_registry_schema_id(self) -> int | None:
        """Resolve registry schema ID if configured."""
        if not self.registry_url:
            return None
        if self._registry_schema_id is not None:
            return self._registry_schema_id

        from tram.schema_registry.client import SchemaRegistryClient
        client = SchemaRegistryClient(
            self.registry_url,
            username=self.registry_username,
            password=self.registry_password,
        )
        try:
            if self.registry_id is not None:
                # Just confirm it exists and cache it
                client.get_schema_by_id(self.registry_id)
                self._registry_schema_id = self.registry_id
            elif self.registry_subject:
                self._registry_schema_id, _ = client.get_latest_schema(self.registry_subject)
        finally:
            client.close()
        return self._registry_schema_id

    def parse(self, data: bytes) -> list[dict]:
        try:
            from google.protobuf.json_format import MessageToDict
        except ImportError as exc:
            raise SerializerError("Protobuf serializer requires protobuf") from exc

        # Strip magic bytes if applicable
        if self.use_magic_bytes and self.registry_url and len(data) >= 5 and data[0:1] == b"\x00":
            from tram.schema_registry.client import decode_magic
            _, data = decode_magic(data)

        MsgClass = self._get_message_class()

        # framing=none: entire file is a single serialized message (no length prefix)
        if self.framing == "none":
            try:
                msg = MsgClass()
                msg.ParseFromString(data)
                return [MessageToDict(msg, preserving_proto_field_name=self.preserve_keys)]
            except Exception as exc:
                raise SerializerError(f"Protobuf parse error: {exc}") from exc

        # framing=length_delimited (default): [4-byte BE length][proto bytes] per record.
        # Batch decode: all frame boundaries are split from the buffer in one pass
        # (no per-record BytesIO + read calls), then every frame is decoded into a
        # single reused message instance (ParseFromString clears prior state) instead
        # of constructing one message object per record.
        view = memoryview(data)
        frames = []
        offset = 0
        total = len(view)
        while offset < total:
            if offset + 4 > total:
                raise SerializerError("Truncated length prefix in protobuf stream")
            (length,) = struct.unpack_from(">I", view, offset)
            offset += 4
            end = offset + length
            if end > total:
                raise SerializerError("Truncated protobuf record")
            frames.append((offset, end))
            offset = end

        records = []
        msg = MsgClass()
        to_dict = MessageToDict
        preserve = self.preserve_keys
        for start, end in frames:
            try:
                msg.ParseFromString(view[start:end])
                records.append(to_dict(msg, preserving_proto_field_name=preserve))
            except Exception as exc:
                raise SerializerError(f"Protobuf parse error: {exc}") from exc
        return records

    def parse_chunks(self, data: bytes, record_chunk_size: int) -> Iterator[list[dict]]:
        """Stream length-delimited protobuf frames in bounded chunks."""
        if record_chunk_size <= 0:
            yield self.parse(data)
            return

        try:
            from google.protobuf.json_format import MessageToDict
        except ImportError as exc:
            raise SerializerError("Protobuf serializer requires protobuf") from exc

        if self.use_magic_bytes and self.registry_url and len(data) >= 5 and data[0:1] == b"\x00":
            from tram.schema_registry.client import decode_magic
            _, data = decode_magic(data)

        MsgClass = self._get_message_class()
        to_dict = MessageToDict
        preserve = self.preserve_keys

        if self.framing == "none":
            try:
                msg = MsgClass()
                msg.ParseFromString(data)
                yield [to_dict(msg, preserving_proto_field_name=preserve)]
                return
            except Exception as exc:
                raise SerializerError(f"Protobuf parse error: {exc}") from exc

        view = memoryview(data)
        offset = 0
        total = len(view)
        msg = MsgClass()
        batch: list[dict] = []

        while offset < total:
            if offset + 4 > total:
                raise SerializerError("Truncated length prefix in protobuf stream")
            (length,) = struct.unpack_from(">I", view, offset)
            offset += 4
            end = offset + length
            if end > total:
                raise SerializerError("Truncated protobuf record")
            try:
                msg.ParseFromString(view[offset:end])
                batch.append(to_dict(msg, preserving_proto_field_name=preserve))
            except Exception as exc:
                raise SerializerError(f"Protobuf parse error: {exc}") from exc
            offset = end
            if len(batch) >= record_chunk_size:
                yield batch
                batch = []

        if batch:
            yield batch

    def serialize(self, records: list[dict]) -> bytes:
        try:
            from google.protobuf.json_format import ParseDict
        except ImportError as exc:
            raise SerializerError("Protobuf serializer requires protobuf") from exc
        MsgClass = self._get_message_class()

        if self.framing == "none":
            if len(records) > 1:
                raise SerializerError(
                    "Protobuf serializer with framing='none' supports at most 1 record per payload"
                )
            if not records:
                payload = b""
            else:
                msg = MsgClass()
                try:
                    ParseDict(records[0], msg)
                    payload = msg.SerializeToString()
                except Exception as exc:
                    raise SerializerError(f"Protobuf serialize error: {exc}") from exc
        else:
            # Batch encode: one message instance is cleared and reused across the
            # whole batch (ParseDict merges, so Clear restores fresh-message state),
            # and the length-prefixed frames are joined once instead of written to a
            # BytesIO per record.
            chunks = []
            msg = MsgClass()
            for rec in records:
                try:
                    msg.Clear()
                    ParseDict(rec, msg)
                    proto_bytes = msg.SerializeToString()
                    chunks.append(struct.pack(">I", len(proto_bytes)))
                    chunks.append(proto_bytes)
                except Exception as exc:
                    raise SerializerError(f"Protobuf serialize error: {exc}") from exc

            payload = b"".join(chunks)

        # Add magic bytes if using registry
        if self.use_magic_bytes and self.registry_url:
            schema_id = self._get_registry_schema_id()
            if schema_id is not None:
                from tram.schema_registry.client import encode_with_magic
                payload = encode_with_magic(schema_id, payload)

        return payload
