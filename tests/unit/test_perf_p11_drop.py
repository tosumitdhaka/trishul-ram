"""P11: conditional drop must keep the public mutation, copy and equality contracts."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tram.pipeline.transform_fusion import FusedTransformStage, fuse_transforms
from tram.transforms.drop import DropTransform


@pytest.mark.parametrize("nvalues", [2, 16, 64, 256, 8193])
def test_flat_drop_preserves_rows_order_and_shallow_copies(nvalues):
    values = [f"v{i}" for i in range(nvalues)]
    t = DropTransform({"fields": {"status": values}})
    shared = []
    rows = [
        {"seq": i, "alias": shared, **({"status": value} if i % 7 else {})}
        for i, value in enumerate(([values[-1], "keep", values[0]]) * 128)
    ]
    out = t.apply(rows)
    assert len(out) == len(rows)
    for old, new in zip(rows, out):
        assert new == {k: v for k, v in old.items() if k != "status" or v not in values}
        assert list(new) == [k for k in old if k in new]
        assert new is not old and new["alias"] is old["alias"]


def test_live_membership_and_same_length_mutation_direct_and_fused():
    allowed = [f"v{i}" for i in range(256)]
    t = DropTransform({"fields": {"a": allowed}})
    stages = fuse_transforms([t, DropTransform({"fields": ["extra"]})])
    assert len(stages) == 1 and isinstance(stages[0], FusedTransformStage)
    rows = [{"a": "v80"}, {"a": "replacement"}] * 128
    assert stages[0].apply(rows) == t.apply(rows) == [{}, {"a": "replacement"}] * 128
    allowed[80] = "replacement"
    assert stages[0].apply(rows) == t.apply(rows) == [{"a": "v80"}, {}] * 128


def test_custom_equality_callback_can_mutate_live_list_mid_batch():
    allowed = [f"v{i}" for i in range(256)]

    class Mutate:
        __hash__ = None

        def __eq__(self, other):
            if other == "v0":
                allowed[90] = "added"
                return True
            return False

    t = DropTransform({"fields": {"a": allowed}})
    rows = [{"a": "v255"}] * 127 + [{"a": Mutate()}, {"a": "added"}, {"a": "v90"}]
    assert t.apply(rows) == [{}] * 129 + [{"a": "v90"}]


def test_mixed_values_str_and_mapping_subclasses_keep_original_contract():
    class Different(str):
        __hash__ = None

        def __eq__(self, other):
            return other == "match-me"

    class Contains(list):
        def __contains__(self, item):
            return item is None

    class Mapping(dict):
        pass

    large = ["v"] * 256 + ["match-me"]
    rows = [
        {"status": Different("else")},
        {"status": []},
        Mapping(status={}),
        {"status": None},
    ] * 40
    assert (
        DropTransform({"fields": {"status": large}}).apply(rows)
        == [{}, {"status": []}, {"status": {}}, {"status": None}] * 40
    )
    assert DropTransform({"fields": {"status": Contains(large)}}).apply(rows)[3] == {}
    mixed = [None, ["x"], {}, Different("else"), *large]
    assert (
        DropTransform({"fields": {"s": mixed}}).apply([{"s": ["x"]}, {"s": {}}] * 100) == [{}] * 200
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"a.b": ["yes"] * 128, "a": ["yes"] * 128},
        {"a": ["yes"] * 128, "a.b": ["yes"] * 128},
    ],
)
def test_dotted_del_preserves_deepcopy_literal_keys_and_order(fields):
    rows = [{"a": {"b": "yes", "rest": []}, "a.b": "literal"}] * 128
    out = DropTransform({"fields": fields}).apply(rows)
    assert out == [{"a": {"rest": []}, "a.b": "literal"}] * 128
    out[0]["a"]["rest"].append(1)
    assert rows[0]["a"] == {"b": "yes", "rest": []}


def test_real_tram_run_local_json(tmp_path):
    inp, out = tmp_path / "in", tmp_path / "out"
    inp.mkdir()
    out.mkdir()
    rows = [{"id": i, "status": "v255" if i % 2 else "keep"} for i in range(512)]
    (inp / "data.json").write_text(json.dumps(rows))
    cfg = {
        "name": "p11",
        "source": {"type": "local", "path": str(inp), "skip_processed": False},
        "serializer_in": {"type": "json"},
        "serializer_out": {"type": "json"},
        "transforms": [{"type": "drop", "fields": {"status": [f"v{i}" for i in range(256)]}}],
        "sinks": [
            {"type": "local", "path": str(out), "filename_template": "done.json", "overwrite": True}
        ],
    }
    config = tmp_path / "pipe.yaml"
    config.write_text(yaml.safe_dump(cfg))
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(
        [sys.executable, "-c", "from tram.cli.main import app; app()", "run", str(config)],
        env={**os.environ, "PYTHONPATH": str(root)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "512 records in, 512 out, 0 skipped" in r.stdout
    assert sorted(p.name for p in out.iterdir()) == ["done.json"]
    assert json.loads((out / "done.json").read_bytes()) == [
        {"id": i} if i % 2 else {"id": i, "status": "keep"} for i in range(512)
    ]


def test_guard_avoids_sparse_periodic_fields_and_single_expensive_probe():
    from tram.transforms.drop import _slow_membership_sample

    allowed = [f"v{i}" for i in range(256)]
    sparse = [{"id": i, **({"a": "keep"} if i % 128 == 0 else {})} for i in range(32768)]
    assert not _slow_membership_sample(sparse, "a", allowed)
    assert DropTransform({"fields": {"a": allowed}}).apply(sparse) == sparse
    mostly_early = [{"a": "v0"} for _ in range(512)]
    mostly_early[-1]["a"] = "keep"
    assert not _slow_membership_sample(mostly_early, "a", allowed)
    assert DropTransform({"fields": {"a": allowed}}).apply(mostly_early) == [
        {} for _ in range(511)
    ] + [{"a": "keep"}]
    prefix_hits = [{"a": allowed[i % 12]} for i in range(512)]
    assert not _slow_membership_sample(prefix_hits, "a", allowed)
    assert DropTransform({"fields": {"a": allowed}}).apply(prefix_hits) == [{}] * 512
    expensive = [{"a": "v255" if i % 2 else "keep"} for i in range(512)]
    assert _slow_membership_sample(expensive, "a", allowed)
    assert DropTransform({"fields": {"a": allowed}}).apply(expensive) == [
        {} if i % 2 else {"a": "keep"} for i in range(512)
    ]
