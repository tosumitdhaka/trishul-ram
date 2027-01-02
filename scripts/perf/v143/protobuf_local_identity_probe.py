"""Actual local ordinary SDK and CLI probes; independent SDK oracle is a fresh process."""

from __future__ import annotations

import base64
import importlib
import importlib.metadata as md
import json
import subprocess
import sys
import traceback
from pathlib import Path

from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
from google.protobuf.internal import api_implementation
from grpc_tools import protoc
from guard import digest, need
from protobuf_local_identity_gate import (
    IMPORT_ROWS,
    IMPORT_SOURCES,
    LABELS,
    MODULES,
    RICH_EXPECT,
    RICH_INPUT,
    RICH_SCHEMA,
    RUNTIME,
    SDK,
    SIMPLE_ROWS,
    SIMPLE_WIRE,
    canon,
    cli_specs,
    fixture_root,
    physical_files,
    put,
    read,
    simple_schema,
    typed,
)

sha = digest


def j(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def source():
    return """syntax = "proto3";
package ordinary.a0801;
enum State { STATE_UNSPECIFIED = 0; READY = 1; DONE = 2; }
message Location { string display_name = 1; repeated sint32 sample_ticks = 2; }
message Record {
  uint32 row_id = 1; string event_name = 2; sint64 signed_value = 3;
  uint64 unsigned_value = 4; bytes payload_bytes = 5; State event_state = 6;
  Location home_site = 7; repeated string labels = 8; optional int32 retry_count = 9;
  oneof destination { string desk_label = 10; uint64 queue_num = 11; }
}
"""


def define(folder):
    d = descriptor_pb2.FileDescriptorSet.FromString((folder / "schema.desc").read_bytes())
    assert (
        len(d.file) == 1 and d.file[0].name == "ordinary_a0801.proto" and not d.file[0].dependency
    )
    pool = descriptor_pool.DescriptorPool()
    pool.Add(d.file[0])
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("ordinary.a0801.Record"))


def spec(i):
    signed = [
        -9223372036854775808,
        9223372036854775807,
        -9007199254740993,
        9007199254740993,
        -17,
        23,
    ][i % 6]
    unsigned = [18446744073709551615, 9007199254740995, 19][i % 3]
    return dict(
        i=i,
        signed=signed,
        unsigned=unsigned,
        payload=bytes((0, 255, i % 255, 2)),
        state=(i % 2) + 1,
        labels=["β", "first", str(i)],
        site=None if i % 4 == 3 else "Site café-" + str(i),
        ticks=[-7, 0, i],
        optional=[None, 0, 7, None][i % 4],
        one=["desk", "queue", "none", "desk"][i % 4],
        desk="" if i % 4 == 0 else "dept-" + str(i),
        queue=0 if i % 8 == 1 else unsigned,
    )


def single_typed(m):
    return [
        m.row_id,
        m.event_name,
        m.signed_value,
        m.unsigned_value,
        m.payload_bytes.hex(),
        m.event_state,
        [m.home_site.display_name, list(m.home_site.sample_ticks)]
        if m.HasField("home_site")
        else None,
        list(m.labels),
        m.retry_count if m.HasField("retry_count") else None,
        m.WhichOneof("destination"),
        m.desk_label
        if m.WhichOneof("destination") == "desk_label"
        else m.queue_num
        if m.WhichOneof("destination") == "queue_num"
        else None,
    ]


def expected(s):
    return [
        s["i"],
        "evt-" + str(s["i"]),
        s["signed"],
        s["unsigned"],
        s["payload"].hex(),
        s["state"],
        [s["site"], s["ticks"]] if s["site"] is not None else None,
        s["labels"],
        s["optional"],
        {"desk": "desk_label", "queue": "queue_num", "none": None}[s["one"]],
        s["desk"] if s["one"] == "desk" else s["queue"] if s["one"] == "queue" else None,
    ]


def rowspec(s, snake):
    def k(v):
        return v if snake else v.split("_")[0] + "".join(x.title() for x in v.split("_")[1:])

    z = {
        k("row_id"): s["i"],
        k("event_name"): "evt-" + str(s["i"]),
        k("signed_value"): str(s["signed"]),
        k("unsigned_value"): str(s["unsigned"]),
        k("payload_bytes"): base64.b64encode(s["payload"]).decode(),
        k("event_state"): ["READY", "DONE"][s["state"] - 1],
    }
    if s["site"] is not None:
        z[k("home_site")] = {k("display_name"): s["site"], k("sample_ticks"): s["ticks"]}
    z["labels"] = s["labels"]
    if s["optional"] is not None:
        z[k("retry_count")] = s["optional"]
    if s["one"] == "desk":
        z[k("desk_label")] = s["desk"]
    if s["one"] == "queue":
        z[k("queue_num")] = str(s["queue"])
    return z


def gen(s, M):
    m = M(
        row_id=s["i"],
        event_name="evt-" + str(s["i"]),
        signed_value=s["signed"],
        unsigned_value=s["unsigned"],
        payload_bytes=s["payload"],
        event_state=s["state"],
    )
    if s["site"] is not None:
        m.home_site.display_name = s["site"]
        m.home_site.sample_ticks.extend(s["ticks"])
    m.labels.extend(s["labels"])
    if s["optional"] is not None:
        m.retry_count = s["optional"]
    if s["one"] == "desk":
        m.desk_label = s["desk"]
    if s["one"] == "queue":
        m.queue_num = s["queue"]
    assert j(single_typed(m)) == j(expected(s))
    return m.SerializeToString(deterministic=True)


def unpack(b, framing):
    if framing == "none":
        return [b]
    i = 0
    out = []
    while i < len(b):
        assert i + 4 <= len(b)
        n = int.from_bytes(b[i : i + 4], "big")
        i += 4
        assert i + n <= len(b)
        out.append(b[i : i + n])
        i += n
    return out


def frame(ms, framing):
    return ms[0] if framing == "none" else b"".join(len(b).to_bytes(4, "big") + b for b in ms)


def sdk_identity():
    modules = {}
    for name in MODULES:
        path = Path(importlib.import_module(name).__file__)
        modules[name] = {"file": str(path), "sha256": digest(path.read_bytes())}
    compiler = subprocess.run(
        [sys.executable, "-m", "grpc_tools.protoc", "--version"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    record = {
        "versions": {name: md.version(name) for name in SDK},
        "compiler": compiler,
        "backend": api_implementation.Type(),
        "prefix": sys.prefix,
        "python": sys.version,
        "executable": sys.executable,
        "modules": modules,
    }
    need(
        record["versions"] == SDK and compiler == "libprotoc 33.5" and record["backend"] == "upb",
        "actual Protobuf SDK version/backend drift",
    )
    return record


def runtime_identity(root):
    imports = {}
    for rel in RUNTIME:
        mod = importlib.import_module(rel.removesuffix(".py").replace("/", "."))
        path = Path(mod.__file__).resolve()
        need(path == root / rel, "wrong actual Protobuf runtime source import: " + rel)
        imports[rel] = {"file": str(path), "sha256": digest(path.read_bytes())}
    return {"sdk": sdk_identity(), "imports": imports}


def compile_set(folder, names, generated=False):
    dest = folder / "schema.desc"
    args = ["", f"-I{folder}", f"--descriptor_set_out={dest}"]
    if generated:
        gen = folder / "generated"
        gen.mkdir()
        args.append(f"--python_out={gen}")
    need(
        protoc.main(args + [str(folder / n) for n in names]) == 0,
        "valid independent schema compilation failed",
    )
    return dest


def pool_class(folder, message):
    fs = descriptor_pb2.FileDescriptorSet.FromString(read(folder / "schema.desc"))
    pool = descriptor_pool.DescriptorPool()
    remaining = list(fs.file)
    while remaining:
        available = [
            f for f in remaining if all(n not in {x.name for x in remaining} for n in f.dependency)
        ]
        need(available, "known local descriptor dependency drift")
        for f in available:
            pool.AddSerializedFile(f.SerializeToString())
            remaining.remove(f)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName(message))


def fixtures(raw):
    f = fixture_root(raw, "single")
    f.mkdir(parents=True)
    (f / "ordinary_a0801.proto").write_text(source())
    compile_set(f, ["ordinary_a0801.proto"])
    M = define(f)
    rs = [spec(i) for i in range(1, 38)]
    wire = [gen(s, M) for s in rs]
    for n, framing in [(37, "length_delimited"), (1, "none")]:
        (f / f"input-{n}-{framing}.pb").write_bytes(frame(wire[:n], framing))
        for snake in (False, True):
            (f / f"input-{n}-{'snake' if snake else 'camel'}.json").write_bytes(
                j([rowspec(s, snake) for s in rs[:n]])
            )
    for lab, (name, pkg, ids) in LABELS.items():
        f = fixture_root(raw, "sibling") / lab
        f.mkdir(parents=True)
        (f / name).write_text(simple_schema(lab))
        compile_set(f, [name])
        cls = pool_class(f, pkg + ".Record")
        need(
            [d.number for d in cls.DESCRIPTOR.fields] == ids,
            "independent sibling descriptor field identity",
        )
        wire = frame(
            [cls(**r).SerializeToString(deterministic=True) for r in SIMPLE_ROWS],
            "length_delimited",
        )
        need(digest(wire) == SIMPLE_WIRE[lab], "exact known typed fixture wire drift")
        (f / "input.pb").write_bytes(wire)
    f = fixture_root(raw, "rich")
    f.mkdir(parents=True)
    (f / "review_sibling_local_features.proto").write_text(RICH_SCHEMA)
    compile_set(f, ["review_sibling_local_features.proto"], generated=True)
    for label, rows in RICH_INPUT.items():
        put(f / (label + ".json"), rows)
    f = fixture_root(raw, "imported")
    f.mkdir(parents=True)
    for name, src in IMPORT_SOURCES.items():
        (f / name).write_text(src)
    compile_set(f, sorted(IMPORT_SOURCES))
    cls = pool_class(f, "critic.a0801.imported.Entry")
    pieces = []
    for row in IMPORT_ROWS:
        msg = cls()
        json_format.ParseDict(row, msg)
        pieces.append(msg.SerializeToString(deterministic=True))
    (f / "expected.pb").write_bytes(frame(pieces, "length_delimited"))
    put(f / "input.json", IMPORT_ROWS)
    print("Independent actual compiler generated ordinary known fixture sets", flush=True)


def check_default_file(name):
    try:
        descriptor_pool.Default().FindFileByName(name)
        return True
    except KeyError:
        return False


def direct(root, raw, side, a, b):
    import tram.serializers.protobuf_serializer as runtime

    need(
        Path(runtime.__file__).resolve() == root / "tram/serializers/protobuf_serializer.py"
        and not runtime._MODULE_CACHE,
        "wrong initial direct actual source or cache",
    )
    out = raw / "direct" / side / (a + "-to-" + b)

    def ser(label):
        f = fixture_root(raw, "sibling") / label / LABELS[label][0]
        return runtime.ProtobufSerializer(
            {"schema_file": str(f), "message_class": "Record", "preserve_keys": True}
        )

    first, second = ser(a), ser(b)
    arms = []
    for idx, (label, obj) in enumerate(((a, first), (b, second), (a, first))):
        raw_wire = read(fixture_root(raw, "sibling") / label / "input.pb")
        entry = {"label": label}
        try:
            rows = obj.parse(raw_wire)
            cls = obj._get_message_class()
            encoded = obj.serialize(SIMPLE_ROWS)
            need(
                typed(rows) == typed(SIMPLE_ROWS)
                and encoded == raw_wire
                and typed(list(obj.parse_chunks(raw_wire, 2)))
                == typed([SIMPLE_ROWS[:2], SIMPLE_ROWS[2:]]),
                "actual direct ordinary typed/wire/chunk mismatch",
            )
            (out / f"{idx}.pb").write_bytes(encoded)
            entry.update(
                status="OK",
                rows=rows,
                name=cls.DESCRIPTOR.full_name,
                file=cls.DESCRIPTOR.file.name,
                fields=[f.number for f in cls.DESCRIPTOR.fields],
                pool=id(cls.DESCRIPTOR.file.pool),
                default_pool=cls.DESCRIPTOR.file.pool is descriptor_pool.Default(),
                registered_default=check_default_file(cls.DESCRIPTOR.file.name),
            )
        except TypeError as exc:
            if side == "candidate" or (a, b) not in (("A", "B"), ("B", "A")) or idx != 1:
                raise
            entry.update(
                status="ERROR",
                error_class=type(exc).__name__,
                message=str(exc),
                traceback=traceback.format_exc(),
            )
        entry["cache_count"] = len(runtime._MODULE_CACHE)
        arms.append(entry)
    put(out / "receipt.json", {"side": side, "pair": [a, b], "arms": arms})
    print(side, a, b, [r["status"] for r in arms], flush=True)


def rich_direct(root, raw):
    import tram.serializers.protobuf_serializer as runtime
    from tram.serializers.protobuf_serializer import ProtobufSerializer

    need(
        Path(runtime.__file__).resolve() == root / "tram/serializers/protobuf_serializer.py",
        "rich actual source import",
    )
    f = fixture_root(raw, "rich")
    dest = raw / "rich-direct"
    schema = f / "review_sibling_local_features.proto"

    def ser(name, snake):
        return ProtobufSerializer(
            {
                "schema_file": str(schema),
                "message_class": name,
                "framing": "length_delimited",
                "preserve_keys": snake,
            }
        )

    candidate = {key: ser(key.split("-")[0], key.endswith("-snake")) for key in RICH_EXPECT}
    classes = {key: v._get_message_class() for key, v in candidate.items()}
    need(
        all(c.DESCRIPTOR.file.pool is not descriptor_pool.Default() for c in classes.values())
        and not check_default_file(schema.name),
        "rich private file entered default occurrence",
    )
    sys.path.insert(0, str(f / "generated"))
    official = importlib.import_module("review_sibling_local_features_pb2")
    result = []
    for key, expected in RICH_EXPECT.items():
        name, mode = key.split("-")
        snake = mode == "snake"
        s = candidate[key]
        generated = getattr(official, name)
        for i, (row, known) in enumerate(zip(RICH_INPUT[name], expected, strict=True)):
            msg = generated()
            json_format.ParseDict(row, msg)
            baseline = msg.SerializeToString()
            raw_candidate = unpack(s.serialize([row]), "length_delimited")
            need(len(raw_candidate) == 1, "rich candidate output frames drift")
            actual = raw_candidate[0]
            expected_decoded = json_format.MessageToDict(
                generated.FromString(baseline), preserving_proto_field_name=snake
            )
            candidate_decoded = s.parse(frame([baseline], "length_delimited"))[0]
            need(
                actual == baseline
                and typed(candidate_decoded) == typed(expected_decoded)
                and typed(s.parse(frame([actual], "length_delimited"))) == typed([expected_decoded])
                and typed(list(s.parse_chunks(frame([actual], "length_delimited"), 1)))
                == typed([[expected_decoded]])
                and canon(expected_decoded) == canon(known["typed_json"])
                and digest(generated.FromString(actual).SerializeToString(deterministic=True))
                == known["deterministic_sha"],
                "actual rich ordinary default/deterministic/decoded typed parity drift",
            )
            (dest / f"{key}-{i}-generated.pb").write_bytes(baseline)
            (dest / f"{key}-{i}-candidate.pb").write_bytes(actual)
            result.append(
                {
                    "key": key,
                    "index": i,
                    "default_sha256": digest(actual),
                    "generated_decoded": expected_decoded,
                    "candidate_decoded": candidate_decoded,
                }
            )
    put(dest / "receipt.json", result)
    print("Actual candidate rich ordinary direct comparisons", len(result), flush=True)


def independent_oracle(raw):
    """Fresh optional SDK process; no TRAM serializer import or product-derived expected values."""
    import sys

    need(
        not any(n == "tram" or n.startswith("tram.") for n in sys.modules),
        "oracle loaded product runtime",
    )
    specs = cli_specs(raw)
    simple_classes = {
        label: pool_class(fixture_root(raw, "sibling") / label, pkg + ".Record")
        for label, (_, pkg, _) in LABELS.items()
    }
    single_cls = define(fixture_root(raw, "single"))
    rich_classes = {
        key: pool_class(fixture_root(raw, "rich"), "critic.a0801.valid." + key.split("-")[0])
        for key in RICH_EXPECT
    }
    imp_cls = pool_class(fixture_root(raw, "imported"), "critic.a0801.imported.Entry")
    result = {}
    for key, item in specs.items():
        case = raw / "cli" / key
        files = physical_files(case)
        rows = []
        file_rows = []
        deterministic = None
        use = item["decode"]
        kind, fmt = use["kind"], use["format"]
        if kind == "rich" and fmt != "json":
            deterministic = []
        for file in files:
            payload = read(case / "output" / file["filename"])
            if fmt == "json":
                decoded = json.loads(payload)
                rows.extend(decoded)
                file_rows.append(len(decoded))
                continue
            messages = unpack(payload, fmt)
            file_rows.append(len(messages))
            for message in messages:
                if kind == "single":
                    rows.append(single_typed(single_cls.FromString(message)))
                elif kind == "sibling":
                    msg = simple_classes[use["label"]].FromString(message)
                    rows.append(
                        {
                            "row_id": msg.row_id,
                            "display_name": msg.display_name,
                            "signed_value": msg.signed_value,
                            "enabled": msg.enabled,
                            "ticks": list(msg.ticks),
                        }
                    )
                elif kind == "imported":
                    rows.append(
                        json_format.MessageToDict(
                            imp_cls.FromString(message), preserving_proto_field_name=True
                        )
                    )
                else:
                    msg = rich_classes[use["key"]].FromString(message)
                    rows.append(
                        json_format.MessageToDict(
                            msg, preserving_proto_field_name=use["key"].endswith("-snake")
                        )
                    )
                    deterministic.append(digest(msg.SerializeToString(deterministic=True)))
        need(
            digest(canon(rows)) == item["oracle_hash"]
            and len(rows) == (0 if item["rc"] else item["rows"]),
            "independent typed oracle failed: " + key,
        )
        result[key] = {
            "files": files,
            "typed_sha256": digest(canon(rows)),
            "rows": len(rows),
            "typed_rows": rows,
            "file_rows": file_rows,
        }
        if deterministic is not None:
            expected = [r["deterministic_sha"] for r in RICH_EXPECT[use["key"]]]
            need(deterministic == expected, "rich independent CLI deterministic wire drift")
            result[key]["deterministic_sha256"] = deterministic
    rich = []
    for key, known in RICH_EXPECT.items():
        cls = rich_classes[key]
        snake = key.endswith("-snake")
        for i, item in enumerate(known):
            raw_wire = read(raw / "rich-direct" / f"{key}-{i}-candidate.pb")
            msg = cls.FromString(raw_wire)
            decoded = json_format.MessageToDict(msg, preserving_proto_field_name=snake)
            det = digest(msg.SerializeToString(deterministic=True))
            need(
                canon(decoded) == canon(item["typed_json"]) and det == item["deterministic_sha"],
                "independent rich direct typed/deterministic mismatch",
            )
            rich.append(
                {
                    "key": key,
                    "index": i,
                    "sha256": digest(raw_wire),
                    "deterministic_sha256": det,
                    "typed_sha256": digest(canon(decoded)),
                }
            )
    put(raw / "oracle.json", {"cases": result, "rich_direct": rich, "sdk": sdk_identity()})
    print(
        "Fresh SDK-only oracle actual CLI case census",
        len(result),
        "rich direct",
        len(rich),
        flush=True,
    )


if __name__ == "__main__":
    args = sys.argv[1:]
    mode = args[0]
    if mode == "identity":
        put(Path(args[2]), runtime_identity(Path(args[1])))
    elif mode == "fixtures":
        fixtures(Path(args[1]))
    elif mode == "direct":
        direct(Path(args[1]), Path(args[2]), *args[3:])
    elif mode == "rich":
        rich_direct(Path(args[1]), Path(args[2]))
    elif mode == "oracle":
        independent_oracle(Path(args[1]))
    else:
        raise ValueError("unknown local Protobuf fixture command")
