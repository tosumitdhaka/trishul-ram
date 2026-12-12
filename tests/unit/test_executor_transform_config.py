"""Phase 2 transform config regression tests (Q6).

Verifies that ``model_dump(exclude_unset=True)`` in ``PipelineExecutor._build_transforms``
and ``_build_sinks`` prevents Pydantic optional ``None`` defaults from overriding
sentinel defaults in ``ValueMapTransform`` and fallback defaults in ``EnrichTransform``.
"""

from __future__ import annotations

import json
import textwrap

from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.transforms.enrich import EnrichTransform
from tram.transforms.value_map import ValueMapTransform


def test_q6_value_map_omitted_default_preserves_unmapped_value():
    """Q6: Omitting `default` in pipeline YAML must preserve unmapped values, not replace with None."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-q6-valuemap-omit
          source:
            type: local
            path: /tmp/unused
          serializer_in:
            type: json
          serializer_out:
            type: json
          transforms:
            - type: value_map
              field: status
              mapping:
                "1": active
                "2": inactive
          sinks:
            - type: local
              path: /tmp/unused_out
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    transforms = executor._build_transforms(cfg)
    assert len(transforms) == 1
    assert isinstance(transforms[0], ValueMapTransform)

    records = [{"status": "1"}, {"status": "99"}]
    out = transforms[0].apply(records)
    assert out[0]["status"] == "active"
    assert out[1]["status"] == "99"


def test_q6_value_map_explicit_null_default_maps_unmapped_to_none():
    """Q6: Explicitly setting `default: null` in pipeline YAML maps unmapped values to None."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-q6-valuemap-explicit-null
          source:
            type: local
            path: /tmp/unused
          serializer_in:
            type: json
          serializer_out:
            type: json
          transforms:
            - type: value_map
              field: status
              mapping:
                "1": active
              default: null
          sinks:
            - type: local
              path: /tmp/unused_out
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    transforms = executor._build_transforms(cfg)
    out = transforms[0].apply([{"status": "1"}, {"status": "99"}])
    assert out[0]["status"] == "active"
    assert out[1]["status"] is None


def test_q6_per_sink_value_map_omitted_default_preserves_unmapped():
    """Q6: Per-sink transforms built in `_build_sinks()` also use `exclude_unset=True`."""
    yaml_text = textwrap.dedent("""
        pipeline:
          name: test-q6-sink-valuemap
          source:
            type: local
            path: /tmp/unused
          serializer_in:
            type: json
          serializer_out:
            type: json
          transforms: []
          sinks:
            - type: local
              path: /tmp/unused_out
              transforms:
                - type: value_map
                  field: code
                  mapping:
                    A: alpha
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    sinks = executor._build_sinks(cfg)
    assert len(sinks) == 1
    sink_transforms = sinks[0][2]
    assert len(sink_transforms) == 1
    out = sink_transforms[0].apply([{"code": "A"}, {"code": "Z"}])
    assert out[0]["code"] == "alpha"
    assert out[1]["code"] == "Z"


def test_q6_enrich_omitted_lookup_key_falls_back_to_join_key(tmp_path):
    """Q6: EnrichTransform built via executor without `lookup_key` uses `join_key`."""
    lookup_file = tmp_path / "users.json"
    lookup_file.write_text(json.dumps([{"user_id": "u1", "tier": "gold"}]))

    yaml_text = textwrap.dedent(f"""
        pipeline:
          name: test-q6-enrich
          source:
            type: local
            path: /tmp/unused
          serializer_in:
            type: json
          serializer_out:
            type: json
          transforms:
            - type: enrich
              lookup_file: "{lookup_file}"
              lookup_format: json
              join_key: user_id
              add_fields:
                - tier
          sinks:
            - type: local
              path: /tmp/unused_out
    """)
    cfg = load_pipeline_from_yaml(yaml_text)
    executor = PipelineExecutor()
    transforms = executor._build_transforms(cfg)
    assert len(transforms) == 1
    assert isinstance(transforms[0], EnrichTransform)
    assert transforms[0].lookup_key == "user_id"

    out = transforms[0].apply([{"user_id": "u1", "val": 10}])
    assert out[0]["tier"] == "gold"


def test_q6_enrich_direct_none_lookup_key_defensive_fallback(tmp_path):
    """Q6: Direct EnrichTransform({'lookup_key': None, ...}) defensively falls back to join_key."""
    lookup_file = tmp_path / "users.json"
    lookup_file.write_text(json.dumps([{"id": "42", "name": "Alice"}]))

    t = EnrichTransform(
        {
            "lookup_file": str(lookup_file),
            "lookup_format": "json",
            "join_key": "id",
            "lookup_key": None,
            "add_fields": ["name"],
        }
    )
    assert t.lookup_key == "id"
    out = t.apply([{"id": "42"}])
    assert out[0]["name"] == "Alice"
