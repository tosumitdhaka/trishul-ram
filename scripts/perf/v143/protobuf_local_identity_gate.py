"""Stdlib-only exact ordinary A0801 qualifier gate and frozen data oracle."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

from guard import PIN, TREE, digest, git, need
from recipes import PROTOBUF_LOCAL_IDENTITY as ADAPTER
from recipes import PROTOBUF_LOCAL_PACKET as PACKET
from recipes import PROTOBUF_LOCAL_SCOPE as SCOPE

LABEL = "protobuf-local-identity"
RECEIPT = LABEL + "-complete.json"
SOURCE = "tram/serializers/protobuf_serializer.py"
TEST = "tests/unit/test_protobuf_local_schema_identity.py"
OLD = "1bb42ebd10deed3d1ccc1522760f5e14b51208a5"
REVIEWED = {
    SOURCE: (
        "565039e00730acd19335d58579520f4f2660217c",
        "169223fb4a5cadf85022f29c8e92f3b6e9e90dd0b922d7a78956cfd2436e1a84",
    ),
    TEST: (
        "02d7e19ba2b1fc5cc65fca73cd683aec7e2c9207",
        "d210fb9646f424514e7dbda975bebe635b493650c772ac4303747f5b5ad5bcf1",
    ),
    "tests/unit/test_protobuf_serializer.py": (
        "1c986710f027ec9e64eb95bb3d0e4a4104b7c95a",
        "7dfcf6ef15fd96da70ac7b488bc69e82214acab637071bbb7ad413d871ac57d0",
    ),
}
RUNTIME = (
    SOURCE,
    "tram/pipeline/protobuf_passthrough.py",
    "tram/cli/main.py",
    "tram/pipeline/executor.py",
    "tram/models/pipeline.py",
    "tram/serializers/json_serializer.py",
    "tram/connectors/local/source.py",
    "tram/connectors/local/sink.py",
)
SDK = {
    "protobuf": "6.33.6",
    "grpcio-tools": "1.81.2",
    "grpcio": "1.86.1",
    "orjson": "3.13.0",
    "pyyaml": "6.0.5",
}
MODULES = (
    "google.protobuf",
    "google.protobuf.descriptor_pool",
    "google.protobuf.descriptor_pb2",
    "google.protobuf.message_factory",
    "google.protobuf.json_format",
    "google._upb._message",
    "grpc_tools.protoc",
    "grpc_tools._protoc_compiler",
    "grpc",
    "grpc._cython.cygrpc",
    "orjson",
    "orjson.orjson",
    "yaml",
    "yaml._yaml",
)
NODES = {
    "test_valid_same_basename_distinct_schema_direct[alpha-beta]",
    "test_valid_same_basename_distinct_schema_direct[beta-alpha]",
    "test_valid_same_basename_distinct_schema_cli[alpha-beta]",
    "test_valid_same_basename_distinct_schema_cli[beta-alpha]",
    "test_same_text_different_basename_keeps_descriptor_identity[same-other]",
    "test_same_text_different_basename_keeps_descriptor_identity[other-same]",
    "test_shared_bounded_lru_mode_and_mtime_identity",
    "test_valid_asset_revision_during_compile_does_not_publish_stale_identity",
    "test_context_discriminator_and_reserved_names_are_data_only",
    "test_all_registry_configuration_presence_modes_keep_legacy_context",
}
PAIRS = (
    ("A", "B"),
    ("B", "A"),
    ("A", "C"),
    ("C", "A"),
    ("A", "D"),
    ("D", "A"),
    ("B", "C"),
    ("C", "B"),
)
LABELS = {
    "A": ("record.proto", "a0801.alpha", [1, 2, 3, 4, 5]),
    "B": ("record.proto", "a0801.beta", [11, 12, 13, 14, 15]),
    "C": ("other_record.proto", "a0801.beta", [11, 12, 13, 14, 15]),
    "D": ("record.proto", "a0801.alpha", [1, 2, 3, 4, 5]),
}
SIMPLE_WIRE = {
    "A": "c021f2d3e00e0680dc0f352ce657ba59bc52596fa3ce41ef6eedca8d31f6ba6f",
    "B": "379c9ce2957ed61ced3ae4d7271619b5f1b4e9f80f677da2186a5cd45c61e0a2",
    "C": "379c9ce2957ed61ced3ae4d7271619b5f1b4e9f80f677da2186a5cd45c61e0a2",
    "D": "c021f2d3e00e0680dc0f352ce657ba59bc52596fa3ce41ef6eedca8d31f6ba6f",
}
SIMPLE_JSON = "879e50b8ff7b7a45c17c81edc042e3e435195a4be3e884ad13f1ec004b0bd187"
IMPORT_WIRE = "376c180fbe3b130efc778fedf50237414dfb7923251c1c333586628b59e75933"
IMPORT_JSON = "19993de602abe519049b8320d24cf24262d6656c6adc843cf2d0a9fa664f5d28"

# Frozen ordinary prior receipts and independent feature oracle (not product output-derived during qualification).
SINGLE_EXPECT = {
    "decode-length_delimited-k0-camel": {
        "direction": "decode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 10130,
                "rows": 37,
                "sha256": "23de6ccffac7da5d1866b261cd5bcf7412c0b7322b256b77b2ef7025816e08ef",
            }
        ],
        "actual_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
        "independent_expected_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
    },
    "encode-length_delimited-k0-camel": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "ordinary-roundtrip-length_delimited-k0-camel": {
        "direction": "ordinary-roundtrip",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "decode-length_delimited-k0-snake": {
        "direction": "decode",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 10483,
                "rows": 37,
                "sha256": "d698144817a2de4e3e2fce1f7c964092c46d58718e67b6212be1059dd3e86166",
            }
        ],
        "actual_hash": "a12a8e172fdfab80213081566f8517dfec531467de1b1281a1305193ed5abb77",
        "independent_expected_hash": "a12a8e172fdfab80213081566f8517dfec531467de1b1281a1305193ed5abb77",
    },
    "encode-length_delimited-k0-snake": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "ordinary-roundtrip-length_delimited-k0-snake": {
        "direction": "ordinary-roundtrip",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "decode-length_delimited-k8-camel": {
        "direction": "decode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 2146,
                "rows": 8,
                "sha256": "e09ad00d5a830e85504b9577f5fd6425823533a673c18af142af2eeb3a80d9c0",
            },
            {
                "filename": "part-00002.json",
                "bytes": 2194,
                "rows": 8,
                "sha256": "0d58a181b2fbff21503ce9d0e68b97dc4b3f8645ce92222d738e6c99e6df526c",
            },
            {
                "filename": "part-00003.json",
                "bytes": 2192,
                "rows": 8,
                "sha256": "64fd9c169a1bd62a3e72e7f81f6e3ce61c816f36bc6fa8261f902249022824f0",
            },
            {
                "filename": "part-00004.json",
                "bytes": 2184,
                "rows": 8,
                "sha256": "e49c3fbc628aee70a23e4536a88b0647d085807ad303743a9aa4ac7204c1999d",
            },
            {
                "filename": "part-00005.json",
                "bytes": 1414,
                "rows": 5,
                "sha256": "0783b9d77c46d5f0d435054b1d4cfaa2014ba45af1c5ef1e5afbdbb3d4e0c268",
            },
        ],
        "actual_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
        "independent_expected_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
    },
    "encode-length_delimited-k8-camel": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 557,
                "rows": 8,
                "sha256": "9cfbdb86f917c66b2151110ad643a033654eaaa5d2af9391bc437f1682f0ad98",
            },
            {
                "filename": "part-00002.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "aaedf4a24ad8fbe6cc2538732f1d7a50828d5213c4c219e3d9b93bca29d531de",
            },
            {
                "filename": "part-00003.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "0564b19a184c7d7be66d32573aa23a03d0d66e30d850524924c3ad41154900b9",
            },
            {
                "filename": "part-00004.pb",
                "bytes": 581,
                "rows": 8,
                "sha256": "89462cc55112cb98a6d441f4d4adf7bb02dc6ee4e73462967a7be0a9cdfad136",
            },
            {
                "filename": "part-00005.pb",
                "bytes": 378,
                "rows": 5,
                "sha256": "b3196c3861a3679695304c1cc22c9d61bb4fc4c9bb17178719f4394494badfd9",
            },
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "ordinary-roundtrip-length_delimited-k8-camel": {
        "direction": "ordinary-roundtrip",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 557,
                "rows": 8,
                "sha256": "9cfbdb86f917c66b2151110ad643a033654eaaa5d2af9391bc437f1682f0ad98",
            },
            {
                "filename": "part-00002.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "aaedf4a24ad8fbe6cc2538732f1d7a50828d5213c4c219e3d9b93bca29d531de",
            },
            {
                "filename": "part-00003.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "0564b19a184c7d7be66d32573aa23a03d0d66e30d850524924c3ad41154900b9",
            },
            {
                "filename": "part-00004.pb",
                "bytes": 581,
                "rows": 8,
                "sha256": "89462cc55112cb98a6d441f4d4adf7bb02dc6ee4e73462967a7be0a9cdfad136",
            },
            {
                "filename": "part-00005.pb",
                "bytes": 378,
                "rows": 5,
                "sha256": "b3196c3861a3679695304c1cc22c9d61bb4fc4c9bb17178719f4394494badfd9",
            },
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "decode-length_delimited-k8-snake": {
        "direction": "decode",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 2222,
                "rows": 8,
                "sha256": "ae78edd5d1f6a8bd9254481e8b658ec284ca803d60c95f4d63e42f26b5c4ce6e",
            },
            {
                "filename": "part-00002.json",
                "bytes": 2270,
                "rows": 8,
                "sha256": "b393f01c1ed40ae75ec8f0fee74aaad7f3a54e80294c086ff2d47106174d2d24",
            },
            {
                "filename": "part-00003.json",
                "bytes": 2268,
                "rows": 8,
                "sha256": "b2697d8dc78825e055a9a5898906f3ad5da9e42e028c23ae8eab9cc3c39f041d",
            },
            {
                "filename": "part-00004.json",
                "bytes": 2260,
                "rows": 8,
                "sha256": "dfc8d03466581de25a1f8124633198740a0f6b51371d32a05911d5a8be2d32ca",
            },
            {
                "filename": "part-00005.json",
                "bytes": 1463,
                "rows": 5,
                "sha256": "e54daa756526232a5c34feafc4919ed6b78f339d0e135c1bd5308bbbdb88ab4d",
            },
        ],
        "actual_hash": "a12a8e172fdfab80213081566f8517dfec531467de1b1281a1305193ed5abb77",
        "independent_expected_hash": "a12a8e172fdfab80213081566f8517dfec531467de1b1281a1305193ed5abb77",
    },
    "encode-length_delimited-k8-snake": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 557,
                "rows": 8,
                "sha256": "9cfbdb86f917c66b2151110ad643a033654eaaa5d2af9391bc437f1682f0ad98",
            },
            {
                "filename": "part-00002.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "aaedf4a24ad8fbe6cc2538732f1d7a50828d5213c4c219e3d9b93bca29d531de",
            },
            {
                "filename": "part-00003.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "0564b19a184c7d7be66d32573aa23a03d0d66e30d850524924c3ad41154900b9",
            },
            {
                "filename": "part-00004.pb",
                "bytes": 581,
                "rows": 8,
                "sha256": "89462cc55112cb98a6d441f4d4adf7bb02dc6ee4e73462967a7be0a9cdfad136",
            },
            {
                "filename": "part-00005.pb",
                "bytes": 378,
                "rows": 5,
                "sha256": "b3196c3861a3679695304c1cc22c9d61bb4fc4c9bb17178719f4394494badfd9",
            },
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "ordinary-roundtrip-length_delimited-k8-snake": {
        "direction": "ordinary-roundtrip",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 8,
        "actual_rows": 37,
        "part_rows": [8, 8, 8, 8, 5],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 557,
                "rows": 8,
                "sha256": "9cfbdb86f917c66b2151110ad643a033654eaaa5d2af9391bc437f1682f0ad98",
            },
            {
                "filename": "part-00002.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "aaedf4a24ad8fbe6cc2538732f1d7a50828d5213c4c219e3d9b93bca29d531de",
            },
            {
                "filename": "part-00003.pb",
                "bytes": 585,
                "rows": 8,
                "sha256": "0564b19a184c7d7be66d32573aa23a03d0d66e30d850524924c3ad41154900b9",
            },
            {
                "filename": "part-00004.pb",
                "bytes": 581,
                "rows": 8,
                "sha256": "89462cc55112cb98a6d441f4d4adf7bb02dc6ee4e73462967a7be0a9cdfad136",
            },
            {
                "filename": "part-00005.pb",
                "bytes": 378,
                "rows": 5,
                "sha256": "b3196c3861a3679695304c1cc22c9d61bb4fc4c9bb17178719f4394494badfd9",
            },
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
    },
    "decode-none-k0-camel": {
        "direction": "decode",
        "framing": "none",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 307,
                "rows": 1,
                "sha256": "b8439c312bc03229901a1b3859a0bed3a33553886ff7b1157cdb3af86d822b68",
            }
        ],
        "actual_hash": "2a4d480a2319f58250ccd89d7e1470cb1c9154e2a2ae0bfc64146175e685dfa3",
        "independent_expected_hash": "2a4d480a2319f58250ccd89d7e1470cb1c9154e2a2ae0bfc64146175e685dfa3",
    },
    "encode-none-k0-camel": {
        "direction": "encode",
        "framing": "none",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
    },
    "ordinary-roundtrip-none-k0-camel": {
        "direction": "ordinary-roundtrip",
        "framing": "none",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
    },
    "decode-none-k0-snake": {
        "direction": "decode",
        "framing": "none",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 318,
                "rows": 1,
                "sha256": "69ea2f62639b9190ad35e1b83a1cfa3eae0403e5440d9e5d952d94860cf16009",
            }
        ],
        "actual_hash": "2142b81b99f3573c4daf45a7e7354596b4f9eb53b30ae7d8839202dffd639f1f",
        "independent_expected_hash": "2142b81b99f3573c4daf45a7e7354596b4f9eb53b30ae7d8839202dffd639f1f",
    },
    "encode-none-k0-snake": {
        "direction": "encode",
        "framing": "none",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
    },
    "ordinary-roundtrip-none-k0-snake": {
        "direction": "ordinary-roundtrip",
        "framing": "none",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
    },
    "encode-cross-length_delimited-input-snake-config-camel": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "input_snake_override": True,
        "omit_defaults": False,
    },
    "encode-cross-length_delimited-input-camel-config-snake": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "input_snake_override": False,
        "omit_defaults": False,
    },
    "encode-cross-none-input-snake-config-camel": {
        "direction": "encode",
        "framing": "none",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "input_snake_override": True,
        "omit_defaults": False,
    },
    "encode-cross-none-input-camel-config-snake": {
        "direction": "encode",
        "framing": "none",
        "preserve_keys": True,
        "chunk": 0,
        "actual_rows": 1,
        "part_rows": [1],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 76,
                "rows": 1,
                "sha256": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
            }
        ],
        "actual_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "independent_expected_hash": "27aff686965258533c9311d8b3bffb36a07d40d0d4493d3361084affca537273",
        "input_snake_override": False,
        "omit_defaults": False,
    },
    "omitted-defaults-decode": {
        "direction": "decode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.json",
                "bytes": 10130,
                "rows": 37,
                "sha256": "23de6ccffac7da5d1866b261cd5bcf7412c0b7322b256b77b2ef7025816e08ef",
            }
        ],
        "actual_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
        "independent_expected_hash": "184fc12d3d2095c4fed9e7fdf8ab3bb4886ff1e96c579efb9e34f2601a67c982",
        "input_snake_override": False,
        "omit_defaults": True,
    },
    "omitted-defaults-encode": {
        "direction": "encode",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "input_snake_override": False,
        "omit_defaults": True,
    },
    "omitted-defaults-ordinary-roundtrip": {
        "direction": "ordinary-roundtrip",
        "framing": "length_delimited",
        "preserve_keys": False,
        "chunk": 0,
        "actual_rows": 37,
        "part_rows": [37],
        "physical_parts": [
            {
                "filename": "part-00001.pb",
                "bytes": 2686,
                "rows": 37,
                "sha256": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
            }
        ],
        "actual_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "independent_expected_hash": "f5f3d52674762a3d76123daec07570aea0811c159e9b9532a678c2848500a065",
        "input_snake_override": False,
        "omit_defaults": True,
    },
}

SINGLE_FIXTURE_HASHES = {
    "input-1-snake.json": "c6f265a25170219a349105f672276b14765c326e14e24d39e079b500b8deaa02",
    "schema.desc": "1dea946060802fa2f1ab8728e2a586e5c2ea5925c8656493930d8b38da8d3933",
    "input-37-snake.json": "6a9e5930bcf0822c371bd0c69b27a91a59518c2b9e1964d989009c0fa9a75c78",
    "input-1-camel.json": "be8114a750dedcbba188a5cff7ff99544944d3febaf32c7428001736ff22a5b3",
    "input-37-camel.json": "f2d6b0f82bf4753f8c08329509205a5e169af0f79c0201d4c644f71d24d96358",
    "input-1-none.pb": "ecdb715ab293bd0fe94cf7710c5c84dd51f3b64d8c69d2604f2146756d99d006",
    "ordinary_a0801.proto": "87bce505b5b876eb715153e53a1eb5a0ff47bb61429841dfe666deffb83068f1",
    "input-37-length_delimited.pb": "46990dc021df48cd761555a0d6978356a7c5bc071b79ba438e21644de776b341",
}

SIMPLE_ROWS = [
    {
        "row_id": 3,
        "display_name": "North café",
        "signed_value": -17,
        "enabled": True,
        "ticks": [-2, 0, 5],
    },
    {
        "row_id": 7,
        "display_name": "South β",
        "signed_value": 21,
        "enabled": True,
        "ticks": [12, -3],
    },
    {
        "row_id": 12,
        "display_name": "East",
        "signed_value": -1,
        "enabled": True,
        "ticks": [1, 2, 3, 0],
    },
]

RICH_EXPECT = {
    "Envelope-snake": [
        {
            "typed_json": {
                "counter": 0,
                "display_name": "café हिन्दी",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "ACTIVE",
                "amount": "-9876543210",
                "payload": "AAEC",
                "nested": {"city_name": "Delhi", "flags": [True, False]},
                "items": [{"city_name": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "f5ab0c0149663837a72922cb96abaf5e125aa65263d1f314faece94d2ea602e0",
        },
        {
            "typed_json": {
                "counter": 7,
                "display_name": "ordinary second",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "PAUSED",
                "amount": "42",
                "payload": "AAEC",
                "nested": {"city_name": "Delhi", "flags": [True, False]},
                "items": [{"city_name": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "62bebd381a86b66135b2ed18b021f9e19dfdd51953f4ce523f1834ced282f8f8",
        },
        {
            "typed_json": {
                "display_name": "café हिन्दी",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "ACTIVE",
                "note": "alternate choice",
                "payload": "AAEC",
                "nested": {"city_name": "Delhi", "flags": [True, False]},
                "items": [{"city_name": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "18155185eac2cd720e0e527fbe73e0ff1c2130cb505696759b8e42e4fdf6dacd",
        },
    ],
    "Envelope-camel": [
        {
            "typed_json": {
                "counter": 0,
                "displayNameAlt": "café हिन्दी",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "ACTIVE",
                "amount": "-9876543210",
                "payload": "AAEC",
                "nested": {"cityName": "Delhi", "flags": [True, False]},
                "items": [{"cityName": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "f5ab0c0149663837a72922cb96abaf5e125aa65263d1f314faece94d2ea602e0",
        },
        {
            "typed_json": {
                "counter": 7,
                "displayNameAlt": "ordinary second",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "PAUSED",
                "amount": "42",
                "payload": "AAEC",
                "nested": {"cityName": "Delhi", "flags": [True, False]},
                "items": [{"cityName": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "62bebd381a86b66135b2ed18b021f9e19dfdd51953f4ce523f1834ced282f8f8",
        },
        {
            "typed_json": {
                "displayNameAlt": "café हिन्दी",
                "ticks": [-7, 0, 11],
                "labels": {"beta": 11, "zeta": 5, "alpha": -2},
                "status": "ACTIVE",
                "note": "alternate choice",
                "payload": "AAEC",
                "nested": {"cityName": "Delhi", "flags": [True, False]},
                "items": [{"cityName": "Pune", "flags": [False, True]}],
            },
            "deterministic_sha": "18155185eac2cd720e0e527fbe73e0ff1c2130cb505696759b8e42e4fdf6dacd",
        },
    ],
    "Sibling-snake": [
        {
            "typed_json": {"row_id": "18446744073709551610", "labels": ["a", "b"]},
            "deterministic_sha": "3f67617cab435a0a1dd4d7cc943ae023b7229227a30f2f2b4bf877de2a42f419",
        },
        {
            "typed_json": {"row_id": "7", "labels": ["भारत"]},
            "deterministic_sha": "8bc2842320cfa081f85d9e3fe8e5e3dea39a932d736ec1d50156488b4d708afd",
        },
    ],
    "Sibling-camel": [
        {
            "typed_json": {"rowId": "18446744073709551610", "labels": ["a", "b"]},
            "deterministic_sha": "3f67617cab435a0a1dd4d7cc943ae023b7229227a30f2f2b4bf877de2a42f419",
        },
        {
            "typed_json": {"rowId": "7", "labels": ["भारत"]},
            "deterministic_sha": "8bc2842320cfa081f85d9e3fe8e5e3dea39a932d736ec1d50156488b4d708afd",
        },
    ],
}

RICH_SCHEMA = (
    'syntax = "proto3";\n'
    "package critic.a0801.valid;\n"
    "option optimize_for = SPEED;\n"
    "enum Stage { STAGE_UNSET = 0; ACTIVE = 1; PAUSED = 2; }\n"
    "message Envelope {\n"
    "  optional int32 counter = 1;\n"
    '  string display_name = 2 [json_name = "displayNameAlt"];\n'
    "  repeated sint32 ticks = 3 [packed=false];\n"
    "  map<string, int32> labels = 4;\n"
    "  Stage status = 5;\n"
    "  oneof choice { int64 amount = 6; string note = 7; }\n"
    "  bytes payload = 8;\n"
    "  message Nested { string city_name = 1; repeated bool flags = 2; }\n"
    "  Nested nested = 9;\n"
    "  repeated Nested items = 10;\n"
    "}\n"
    "message Sibling { uint64 row_id = 1; repeated string labels = 2; }\n"
)

RICH_INPUT = {
    "Envelope": [
        {
            "display_name": "café हिन्दी",
            "ticks": [-7, 0, 11],
            "labels": {"zeta": 5, "alpha": -2, "beta": 11},
            "status": "ACTIVE",
            "amount": "-9876543210",
            "payload": "AAEC",
            "nested": {"city_name": "Delhi", "flags": [True, False]},
            "items": [{"city_name": "Pune", "flags": [False, True]}],
            "counter": 0,
        },
        {
            "display_name": "ordinary second",
            "ticks": [-7, 0, 11],
            "labels": {"zeta": 5, "alpha": -2, "beta": 11},
            "status": "PAUSED",
            "amount": "42",
            "payload": "AAEC",
            "nested": {"city_name": "Delhi", "flags": [True, False]},
            "items": [{"city_name": "Pune", "flags": [False, True]}],
            "counter": 7,
        },
        {
            "display_name": "café हिन्दी",
            "ticks": [-7, 0, 11],
            "labels": {"zeta": 5, "alpha": -2, "beta": 11},
            "status": "ACTIVE",
            "payload": "AAEC",
            "nested": {"city_name": "Delhi", "flags": [True, False]},
            "items": [{"city_name": "Pune", "flags": [False, True]}],
            "note": "alternate choice",
        },
    ],
    "Sibling": [
        {"row_id": "18446744073709551610", "labels": ["a", "b"]},
        {"row_id": "7", "labels": ["भारत"]},
    ],
}

IMPORT_SOURCES = {
    "critic_a0801_dep.proto": 'syntax = "proto3"; package critic.a0801.imported; message Child { '
    "string city_name=1; repeated sint32 ticks=2; }\n",
    "critic_a0801_entry.proto": 'syntax = "proto3"; package critic.a0801.imported; import '
    '"critic_a0801_dep.proto"; message Entry { uint32 row_id=1; Child '
    "child=2; }\n",
}

IMPORT_ROWS = [
    {"row_id": 1, "child": {"city_name": "Pune", "ticks": [-1, 0, 7]}},
    {"row_id": 2, "child": {"city_name": "Delhi", "ticks": [3, -2]}},
]

DESCRIPTOR_HASHES = {
    "sibling/A/schema.desc": "7a1c13ca5cdd0c8ce164e06b71934ce22d9557ee1f5034e64e0ed81cb115cdd5",
    "sibling/B/schema.desc": "d050fa140a51e5ec1e43b392fea171755d996529970e8a9141f5d452076ef49c",
    "sibling/C/schema.desc": "119ad4b5e55ddaee21deab72da7f72fb1e84a0a016c3e4585bcf9f5c4320a340",
    "sibling/D/schema.desc": "7a1c13ca5cdd0c8ce164e06b71934ce22d9557ee1f5034e64e0ed81cb115cdd5",
    "rich/schema.desc": "3d3fe85d7a92cb6c3971152011095d7b9e517370709cfd52aedf4594215ca13a",
    "imported/schema.desc": "1187cad372d852293c1f971e604f400a667d4a497cf872571798357c0b0afe38",
}


def read(path):
    need(
        path.is_file() and not path.is_symlink(),
        "missing/nonregular Protobuf receipt: " + str(path),
    )
    return path.read_bytes()


def get(path):
    return json.loads(read(path))


def put(path, value):
    with path.open("x") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def canon(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def typed(value):
    if type(value) is dict:
        return "dict", [(key, typed(v)) for key, v in value.items()]
    if type(value) is list:
        return "list", [typed(v) for v in value]
    return type(value).__name__, value


def refs(root):
    need(
        Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root.resolve()
        and not git(root, "status", "--porcelain", "--untracked-files=all"),
        "dirty/wrong Protobuf source",
    )
    return [git(root, "rev-parse", n) for n in ("HEAD", "HEAD^{tree}")]


def provenance(d, baseline, candidate, anchor):
    roots = {"baseline": baseline, "candidate": candidate, "anchor": anchor}
    observed = {k: refs(p) for k, p in roots.items()}
    need(
        observed
        == {
            "baseline": [d["baseline"], d["baseline_tree"]],
            "candidate": [d["merge"], d["candidate_tree"]],
            "anchor": [PIN, TREE],
        },
        "Protobuf exact-tree context differs",
    )
    need(
        d["mode"] in ("child", "parent")
        and ADAPTER in d["active_adapters"]
        and d["packet_scopes"][ADAPTER] == {"packet": PACKET, "scope": SCOPE},
        "unselected Protobuf partial scope",
    )
    need(
        (d["registered_work"] == [PACKET] and d["baseline"] == d["base"])
        if d["mode"] == "child"
        else d["baseline"] == PIN,
        "wrong Protobuf registered baseline",
    )
    for path, (blob, sha) in REVIEWED.items():
        need(
            git(candidate, "rev-parse", "HEAD:" + path) == blob
            and digest(read(candidate / path)) == sha,
            "reviewed Protobuf source/test drift: " + path,
        )
    for root in (baseline, anchor):
        need(git(root, "rev-parse", "HEAD:" + SOURCE) == OLD, "old ordinary Protobuf source drift")
        need(
            git(root, "rev-parse", "HEAD:tram/pipeline/protobuf_passthrough.py")
            == git(candidate, "rev-parse", "HEAD:tram/pipeline/protobuf_passthrough.py"),
            "shared passthrough source drift",
        )
    return observed


def runtime_expected(root):
    return {
        path: {"file": str(root / path), "sha256": digest(read(root / path))} for path in RUNTIME
    }


def verify_sdk(record, venv):
    need(
        record["versions"] == SDK
        and record["compiler"] == "libprotoc 33.5"
        and record["backend"] == "upb"
        and record["python"].startswith("3.13.")
        and Path(record["prefix"]).resolve() == venv.resolve()
        and Path(record["executable"]).parent == venv / "bin",
        "wrong pinned Protobuf SDK/compiler/interpreter",
    )
    need(set(record["modules"]) == set(MODULES), "Protobuf SDK module inventory drift")
    for item in record["modules"].values():
        path = Path(item["file"])
        need(
            path.resolve().is_relative_to(venv.resolve()) and digest(read(path)) == item["sha256"],
            "Protobuf SDK module provenance drift",
        )
    return record


def verify_pip(ev, anchor):
    report = get(ev / (LABEL + "-pip.json"))
    instances = {}
    for item in report["install"]:
        name = item["metadata"]["name"].lower().replace("_", "-")
        need(name not in instances, "duplicate pip installation identity")
        instances[name] = item
    need(
        all(
            name in instances and instances[name]["metadata"]["version"] == version
            for name, version in SDK.items()
        ),
        "Protobuf pip report versions differ",
    )
    need(
        all(
            re.fullmatch(
                r"[0-9a-f]{64}",
                instances[name]["download_info"]["archive_info"]["hashes"]["sha256"],
            )
            for name in SDK
        ),
        "missing actual pinned SDK wheel hash",
    )
    tram = instances["tram"]
    package = ev.parent / (LABEL + "-pkg")
    url = urlparse(tram["download_info"]["url"])
    need(
        tram["metadata"]["version"] == "1.14.2"
        and url.scheme == "file"
        and Path(unquote(url.path)).resolve() == package.resolve()
        and read(package / "pyproject.toml") == read(anchor / "pyproject.toml")
        and read(package / SOURCE) == read(anchor / SOURCE),
        "Protobuf pinned release install provenance mismatch",
    )
    need(
        read(ev / (LABEL + "-pip-check.log")).decode().strip() == "No broken requirements found.",
        "Protobuf pip check did not pass",
    )
    return SDK


def verify_junit(path):
    root = ET.fromstring(read(path))
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    need(len(suites) == 1, "wrong Protobuf focused JUnit suites")
    suite = suites[0]
    need(
        int(suite.attrib["tests"]) == len(NODES)
        and all(int(suite.attrib[k]) == 0 for k in ("errors", "failures", "skipped")),
        "Protobuf focused JUnit skip/failure/count",
    )
    entries = suite.findall("testcase")
    need(
        len(entries) == len(NODES)
        and {n.attrib["name"] for n in entries} == NODES
        and all(
            n.attrib["classname"] == "tests.unit.test_protobuf_local_schema_identity"
            and not list(n)
            for n in entries
        ),
        "Protobuf focused exact JUnit identity mismatch",
    )
    return sorted(NODES)


def fixture_root(raw, name):
    return raw / "fixtures" / name


def simple_schema(label):
    filename, package, nums = LABELS[label]
    fields = (
        ("uint32", "row_id"),
        ("string", "display_name"),
        ("sint32", "signed_value"),
        ("bool", "enabled"),
        ("repeated sint32", "ticks"),
    )
    return (
        'syntax = "proto3";\npackage '
        + package
        + ";\nmessage Record {\n"
        + "".join(f"  {typ} {field} = {n};\n" for (typ, field), n in zip(fields, nums, strict=True))
        + "}\n"
    )


def proto_schema(path, *, message="Record", framing="length_delimited", snake=True, omit=False):
    config = {"type": "protobuf", "schema_file": str(path), "message_class": message}
    if not omit:
        config.update(framing=framing, preserve_keys=snake)
    return config


def cli_specs(raw):
    """Exact actual workload inventory; no dynamic receipt-discovered case selection."""
    result = {}

    def add(
        key,
        side,
        infile,
        sin,
        sout,
        ext,
        rows,
        *,
        chunk=0,
        template=None,
        outputs=None,
        oracle_hash=None,
        decode=None,
        expected_rc=0,
    ):
        case = raw / "cli" / key
        pipeline = {
            "name": "ordinary-a0801",
            "enabled": False,
            "schedule": {"type": "manual"},
            "source": {"type": "local", "path": str(infile.parent), "file_pattern": infile.name},
            "serializer_in": sin,
            "serializer_out": sout,
            "sinks": [
                {
                    "type": "local",
                    "path": str(case / "output"),
                    "file_mode": "single",
                    "filename_template": template or ("part-{part}." + ext),
                }
            ],
            "on_error": "abort",
            "protobuf_passthrough": False,
        }
        if chunk:
            pipeline["record_chunk_size"] = chunk
        result[key] = {
            "side": side,
            "config": {"version": "1", "pipeline": pipeline},
            "rows": rows,
            "rc": expected_rc,
            "outputs": outputs,
            "oracle_hash": oracle_hash,
            "decode": decode,
            "input": str(infile),
        }

    single = fixture_root(raw, "single")
    for side in ("anchor", "candidate"):
        for label, case in SINGLE_EXPECT.items():
            direction, framing, snake = case["direction"], case["framing"], case["preserve_keys"]
            n = case["actual_rows"]
            input_snake = case.get("input_snake_override", snake)
            in_json = direction == "encode"
            out_json = direction == "decode"
            infile = single / (
                f"input-{n}-{'snake' if input_snake else 'camel'}.json"
                if in_json
                else f"input-{n}-{framing}.pb"
            )
            proto = proto_schema(
                single / "ordinary_a0801.proto",
                framing=framing,
                snake=snake,
                omit=case.get("omit_defaults", False),
            )
            add(
                f"single/{side}/{label}",
                side,
                infile,
                {"type": "json"} if in_json else proto,
                {"type": "json"} if out_json else proto,
                "json" if out_json else "pb",
                n,
                chunk=case["chunk"],
                outputs=case["physical_parts"],
                oracle_hash=case["actual_hash"],
                decode={"kind": "single", "format": "json" if out_json else framing},
            )

    sibling = fixture_root(raw, "sibling")
    for side in ("anchor", "baseline", "candidate"):
        for a, b in PAIRS if side == "candidate" else PAIRS[:6]:
            primary = f"sibling/{side}/{a}-to-{b}"
            red = side != "candidate" and (a, b) in PAIRS[:2]
            ar, br = sibling / a, sibling / b
            c1, c2 = proto_schema(ar / LABELS[a][0]), proto_schema(br / LABELS[b][0])
            add(
                primary,
                side,
                ar / "input.pb",
                c1,
                c2,
                "pb",
                3,
                expected_rc=int(red),
                outputs=[]
                if red
                else [
                    {"filename": "part-00001.pb", "bytes": 74, "rows": 3, "sha256": SIMPLE_WIRE[b]}
                ],
                oracle_hash=digest(canon([] if red else SIMPLE_ROWS)),
                decode={"kind": "sibling", "label": b, "format": "length_delimited"},
            )
            if not red:
                add(
                    primary + "-json",
                    side,
                    raw / "cli" / primary / "output/part-00001.pb",
                    c2,
                    {"type": "json", "ensure_ascii": False},
                    "json",
                    3,
                    outputs=[
                        {
                            "filename": "part-00001.json",
                            "bytes": 269,
                            "rows": 3,
                            "sha256": SIMPLE_JSON,
                        }
                    ],
                    oracle_hash=digest(canon(SIMPLE_ROWS)),
                    decode={"kind": "sibling", "label": b, "format": "json"},
                )

    rich = fixture_root(raw, "rich")
    for key, expected in RICH_EXPECT.items():
        message, mode = key.split("-")
        proto = proto_schema(
            rich / "review_sibling_local_features.proto", message=message, snake=mode == "snake"
        )
        label = "rich/candidate/" + key
        mh = digest(canon([r["typed_json"] for r in expected]))
        add(
            label + "-encode",
            "candidate",
            rich / (message + ".json"),
            {"type": "json"},
            proto,
            "pb",
            len(expected),
            template="part.pb",
            oracle_hash=mh,
            decode={"kind": "rich", "key": key, "format": "length_delimited"},
        )
        add(
            label + "-json",
            "candidate",
            raw / "cli" / (label + "-encode") / "output/part.pb",
            proto,
            {"type": "json"},
            "json",
            len(expected),
            template="part.json",
            oracle_hash=mh,
            decode={"kind": "rich", "key": key, "format": "json"},
        )

    imp = fixture_root(raw, "imported")
    proto = proto_schema(imp / "critic_a0801_entry.proto", message="Entry")
    for side in ("baseline", "candidate"):
        label = "imported/" + side
        mh = digest(canon(IMPORT_ROWS))
        add(
            label + "-encode",
            side,
            imp / "input.json",
            {"type": "json"},
            proto,
            "pb",
            2,
            template="part.pb",
            outputs=[{"filename": "part.pb", "bytes": 38, "rows": 2, "sha256": IMPORT_WIRE}],
            oracle_hash=mh,
            decode={"kind": "imported", "format": "length_delimited"},
        )
        add(
            label + "-json",
            side,
            raw / "cli" / (label + "-encode") / "output/part.pb",
            proto,
            {"type": "json"},
            "json",
            2,
            template="part.json",
            outputs=[{"filename": "part.json", "bytes": 118, "rows": 2, "sha256": IMPORT_JSON}],
            oracle_hash=mh,
            decode={"kind": "imported", "format": "json"},
        )
    need(len(result) == 98, "Protobuf real CLI case census drift")
    return result


def physical_files(case):
    output = case / "output"
    need(
        output.is_dir() and not output.is_symlink(), "missing ordinary Protobuf physical directory"
    )
    result = []
    for p in sorted(output.iterdir()):
        content = read(p)
        result.append({"filename": p.name, "bytes": len(content), "sha256": digest(content)})
    return result


def validate_cli_receipt(case, spec, record, files, text, root, venv):
    expected = (
        [
            {"filename": r["filename"], "bytes": r["bytes"], "sha256": r["sha256"]}
            for r in spec["outputs"]
        ]
        if spec["outputs"] is not None
        else None
    )
    if expected is not None:
        need(files == expected, "Protobuf physical file/census/hash mismatch")
    else:
        ext = "json" if spec["decode"]["format"] == "json" else "pb"
        need(
            len(files) == 1 and files[0]["filename"] == "part." + ext and files[0]["bytes"] > 0,
            "missing rich Protobuf actual output",
        )
    argv = [str(venv / "bin/tram"), "run", str(case / "pipeline.json")]
    need(
        record
        == {
            "argv": argv,
            "source": str(root),
            "exit_status": spec["rc"],
            "files": files,
            "input_sha256": digest(read(Path(spec["input"]))),
        },
        "Protobuf actual command/receipt mismatch",
    )
    if spec["rc"]:
        need(
            not files
            and "duplicate file name" in text
            and "record.proto" in text
            and "_compile_proto" in text
            and "AddSerializedFile" in text
            # Rich tracebacks can show the unexecuted success-branch source.
            # Reject only a printed numeric completion summary, including 0/0/0.
            and not re.search(
                r"^[ \t]*(?:✓[ \t]+)?Completed:[ \t]+([0-9]+)[ \t]+records in,[ \t]+([0-9]+)[ \t]+out,[ \t]+([0-9]+)[ \t]+skipped[ \t]*\r?$",
                text,
                flags=re.M,
            ),
            "old valid Protobuf red witness drift",
        )
    else:
        summary = f"{spec['rows']} records in, {spec['rows']} out, 0 skipped"
        need(summary in " ".join(text.split()), "Protobuf real CLI counters drift")


def check_oracle(key, spec, record, files, case=None):
    need(
        record["files"] == files
        and record["typed_sha256"] == spec["oracle_hash"]
        and record["rows"] == (0 if spec["rc"] else spec["rows"])
        and len(record["typed_rows"]) == record["rows"]
        and digest(canon(record["typed_rows"])) == spec["oracle_hash"],
        "independent oracle row/file/type mismatch: " + key,
    )
    expected_counts = (
        [r["rows"] for r in spec.get("outputs", [])]
        if spec.get("outputs") is not None
        else [spec["rows"]]
    )
    need(record["file_rows"] == expected_counts, "Protobuf independent per-part row count drift")
    if spec["decode"]["format"] == "json" and case is not None:
        rows = []
        for file in files:
            rows.extend(get(case / "output" / file["filename"]))
        need(
            typed(rows) == typed(record["typed_rows"]),
            "independent Protobuf JSON physical typed readback mismatch",
        )
    if spec["decode"]["kind"] == "rich" and spec["decode"]["format"] != "json":
        expected = [r["deterministic_sha"] for r in RICH_EXPECT[spec["decode"]["key"]]]
        need(
            record.get("deterministic_sha256") == expected,
            "rich Protobuf deterministic wire identity drift",
        )
    else:
        need(
            record.get("deterministic_sha256") is None, "unexpected Protobuf deterministic receipt"
        )


def validate_direct(raw, side, a, b, obj):
    need(obj["pair"] == [a, b] and obj["side"] == side, "Protobuf direct pair drift")
    arms = obj["arms"]
    need(
        len(arms) == 3 and [r["label"] for r in arms] == [a, b, a],
        "Protobuf direct arm order drift",
    )
    red = side != "candidate" and (a, b) in PAIRS[:2]
    need(
        [r["status"] for r in arms] == ["OK", "ERROR" if red else "OK", "OK"],
        "Protobuf direct observed status drift",
    )
    for i, (entry, label) in enumerate(zip(arms, (a, b, a), strict=True)):
        if entry["status"] == "ERROR":
            need(
                entry["error_class"] == "TypeError"
                and "duplicate file name record.proto" in entry["message"]
                and "AddSerializedFile" in entry["traceback"]
                and entry["cache_count"] == 1,
                "old direct valid Protobuf failure drift",
            )
            continue
        name, pkg, ids = LABELS[label]
        need(
            entry["name"] == pkg + ".Record"
            and entry["file"] == name
            and entry["fields"] == ids
            and typed(entry["rows"]) == typed(SIMPLE_ROWS)
            and digest(read(raw / "direct" / side / (a + "-to-" + b) / f"{i}.pb"))
            == SIMPLE_WIRE[label],
            "Protobuf direct file/class/field/typed identity drift",
        )
        if side == "candidate":
            need(
                entry["default_pool"] is False and entry["registered_default"] is False,
                "isolated Protobuf descriptor registered globally",
            )
    need(arms[0]["pool"] == arms[2]["pool"], "Protobuf first serializer identity changed")
    if not red:
        same = (a, b) in (("A", "D"), ("D", "A"))
        if side == "candidate":
            need(
                (arms[0]["pool"] == arms[1]["pool"]) == same,
                "Protobuf distinct/equal pool identity drift",
            )
        need(arms[-1]["cache_count"] == (1 if same else 2), "Protobuf cache identity count drift")


def validate_rich(raw, record, oracle):
    expected = {(key, i) for key, values in RICH_EXPECT.items() for i in range(len(values))}
    need(
        len(record) == 10
        and {(r["key"], r["index"]) for r in record} == expected
        and len(oracle) == 10
        and {(r["key"], r["index"]) for r in oracle} == expected,
        "rich Protobuf arm census drift",
    )
    for r in record:
        key, i = r["key"], r["index"]
        exp = RICH_EXPECT[key][i]
        directory = raw / "rich-direct"
        generated = read(directory / f"{key}-{i}-generated.pb")
        candidate = read(directory / f"{key}-{i}-candidate.pb")
        need(
            generated == candidate
            and r["default_sha256"] == digest(generated)
            and typed(r["generated_decoded"]) == typed(r["candidate_decoded"])
            and canon(r["candidate_decoded"]) == canon(exp["typed_json"]),
            "rich Protobuf default wire/decoded typed/order parity drift",
        )
        observed = next(x for x in oracle if x["key"] == key and x["index"] == i)
        need(
            observed
            == {
                "key": key,
                "index": i,
                "sha256": digest(candidate),
                "deterministic_sha256": exp["deterministic_sha"],
                "typed_sha256": digest(canon(exp["typed_json"])),
            },
            "rich independent direct oracle mismatch",
        )


def verify_raw(ev, d, baseline, candidate, anchor):
    observed = provenance(d, baseline, candidate, anchor)
    roots = {"baseline": baseline, "candidate": candidate, "anchor": anchor}
    raw = ev / LABEL
    venv = ev.parent / (LABEL + "-venv")
    verify_pip(ev, anchor)
    nodes = verify_junit(raw / "focused.xml")
    need(read(raw / "pytest.log"), "empty Protobuf focused actual log")
    identity = get(raw / "identities.json")
    need(set(identity) == set(roots), "Protobuf source import census drift")
    for side, root in roots.items():
        need(
            get(raw / (side + "-imports.json")) == identity[side],
            "Protobuf individual source identity receipt drift",
        )
        read(raw / (side + "-imports.log"))
        need(
            identity[side]["imports"] == runtime_expected(root),
            "Protobuf actual runtime import/source identity drift",
        )
        verify_sdk(identity[side]["sdk"], venv)
    focused = get(raw / "focused-imports.json")
    need(focused == identity["candidate"], "Protobuf focused import identity drift")
    for name, sha in SINGLE_FIXTURE_HASHES.items():
        need(
            digest(read(fixture_root(raw, "single") / name)) == sha,
            "frozen single-schema fixture drift",
        )
    for path, sha in DESCRIPTOR_HASHES.items():
        need(
            digest(read(raw / "fixtures" / path)) == sha,
            "frozen compiler descriptor fixture drift: " + path,
        )
    for label in LABELS:
        folder = fixture_root(raw, "sibling") / label
        need(
            read(folder / LABELS[label][0]).decode() == simple_schema(label)
            and digest(read(folder / "input.pb")) == SIMPLE_WIRE[label],
            "valid sibling fixture drift",
        )
    rich = fixture_root(raw, "rich")
    need(
        read(rich / "review_sibling_local_features.proto").decode() == RICH_SCHEMA,
        "rich fixture schema drift",
    )
    for message, rows in RICH_INPUT.items():
        need(typed(get(rich / (message + ".json"))) == typed(rows), "rich fixture rows drift")
    imp = fixture_root(raw, "imported")
    for name, src in IMPORT_SOURCES.items():
        need(read(imp / name).decode() == src, "imported fixture source drift")
    need(
        typed(get(imp / "input.json")) == typed(IMPORT_ROWS)
        and digest(read(imp / "expected.pb")) == IMPORT_WIRE,
        "imported fixture input drift",
    )
    specs = cli_specs(raw)
    oracle = get(raw / "oracle.json")
    verify_sdk(oracle["sdk"], venv)
    need(
        "Fresh SDK-only oracle actual CLI case census 98 rich direct 10"
        in read(raw / "oracle.log").decode()
        and set(oracle["cases"]) == set(specs),
        "independent actual oracle census missing",
    )
    # Require exact known case directory inventory, not only reported successes.
    expected_cli = {str(raw / "cli" / k / "receipt.json") for k in specs}
    need(
        {str(p) for p in (raw / "cli").rglob("receipt.json")} == expected_cli,
        "actual Protobuf CLI case census drift",
    )
    for key, spec in specs.items():
        case = raw / "cli" / key
        need(get(case / "pipeline.json") == spec["config"], "Protobuf exact config drift")
        files = physical_files(case)
        text = (read(case / "stdout.log") + read(case / "stderr.log")).decode()
        validate_cli_receipt(
            case, spec, get(case / "receipt.json"), files, text, roots[spec["side"]], venv
        )
        check_oracle(key, spec, oracle["cases"][key], files, case)
    expected_direct = {
        str(raw / "direct" / side / (a + "-to-" + b) / "receipt.json")
        for side in roots
        for a, b in (PAIRS if side == "candidate" else PAIRS[:6])
    }
    need(
        {str(p) for p in (raw / "direct").rglob("receipt.json")} == expected_direct,
        "actual Protobuf direct case census drift",
    )
    for side in roots:
        for a, b in PAIRS if side == "candidate" else PAIRS[:6]:
            folder = raw / "direct" / side / (a + "-to-" + b)
            need(read(folder / "log.txt"), "empty actual Protobuf direct log")
            validate_direct(raw, side, a, b, get(folder / "receipt.json"))
    need(read(raw / "rich-direct" / "log.txt"), "empty actual rich direct log")
    validate_rich(raw, get(raw / "rich-direct" / "receipt.json"), oracle["rich_direct"])
    result = {
        "status": "actual ordinary Protobuf local identity partial correctness only; no speed or full CODEC",
        "refs": observed,
        "packet": PACKET,
        "scope": SCOPE,
        "sdk": SDK,
        "focused_nodes": nodes,
        "prior_single_schema_cli": 50,
        "prior_single_schema_files": 98,
        "prior_single_schema_repeated_rows": 1274,
        "sibling_cli": 36,
        "sibling_old_valid_red": 4,
        "sibling_candidate_cli": 16,
        "sibling_direct_observations": 60,
        "rich_direct": 10,
        "rich_candidate_cli": 8,
        "imported_cli": 4,
        "cli_total": 98,
    }
    return result


def verify_protobuf_local_identity(ev, d, baseline, candidate, anchor):
    result = verify_raw(ev, d, baseline, candidate, anchor)
    need(get(ev / RECEIPT) == result, "Protobuf local identity receipt drift")
    return result
