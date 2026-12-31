from __future__ import annotations

from dataclasses import asdict

import pytest

from tram.connectors.file_sink_common import PublicationManifest, StagedFileTarget, source_unit_key
from tram.connectors.local.sink import LocalSink


def test_ordered_pair_identity_and_mutable_restored_manifest(tmp_path, monkeypatch):
    sink = LocalSink({"path": str(tmp_path)})
    writer = sink._writer
    key = ("x", "y", "z")
    targets = [
        StagedFileTarget((("n", "1"),), "t", "f"),
        StagedFileTarget((("n", "2"),), "t", "f"),  # same pair, different state key
        StagedFileTarget((), "t", "g"),
        StagedFileTarget((), "u", "f"),  # same final, different temp
    ]
    for target in targets:
        writer._add_staged_target(key, target)
    published = []

    def record(backend, handle, target):
        published.append(target)
        if target.final_path == "g":
            raise OSError("interrupted")

    monkeypatch.setattr("tram.connectors.file_sink_common._publish_staged_target", record)
    assert not sink.commit().confirmed
    retained = writer._manifests[key]
    assert retained.ordered_targets == [targets[0], targets[2], targets[3]]
    assert retained.confirmed == {"f"}
    assert published == [targets[0], targets[2]]

    # A separately reconstructed ordinary manifest retains aliases and fields;
    # direct external list mutation must not leave a stale companion index.
    raw = asdict(retained)
    assert list(raw) == ["source_key", "targets", "confirmed"]
    restored_targets = [StagedFileTarget(**r) for r in raw["targets"]]
    restored = PublicationManifest(raw["source_key"], restored_targets, raw["confirmed"])
    writer._manifests[key] = restored
    restored_targets[1:2] = [StagedFileTarget((), "u", "h")]
    writer._add_staged_target(key, targets[2])
    writer._add_staged_target(key, targets[1])
    assert restored.ordered_targets == [targets[0], restored_targets[1], targets[3], targets[2]]
    published.clear()
    monkeypatch.setattr(
        "tram.connectors.file_sink_common._publish_staged_target",
        lambda backend, handle, target: published.append(target),
    )
    assert sink.commit().confirmed
    assert published == [StagedFileTarget((), "u", "h"), targets[2]]
    assert not writer.has_staged_targets(key)


@pytest.mark.parametrize("discard", [True, False])
def test_local_staging_publication_or_discard_preserves_files(tmp_path, monkeypatch, discard):
    sink = LocalSink(
        {"path": str(tmp_path), "max_records": 1, "filename_template": "{part}.ndjson"}
    )
    meta = {
        "source_path": "src/in",
        "source_filename": "in",
        "run_id": "r",
        "serializer_type": "ndjson",
        "output_record_count": 1,
        "enable_safe_finalize": True,
    }
    ops = []
    for method in ("fsync", "replace", "fsync_dir"):
        orig = getattr(sink._backend, method)

        def wrapped(handle, *args, _f=orig, _m=method):
            _f(handle, *args)
            ops.append(_m)

        monkeypatch.setattr(sink._backend, method, wrapped)
    try:
        for seq in range(3):
            sink.write(str(seq).encode(), meta)
        assert not list(tmp_path.glob("*.ndjson"))
        if discard:
            sink.finalize_source(meta, success=False)
            assert not list(tmp_path.iterdir())
            assert not ops
        else:
            r = sink.commit()
            assert r.confirmed and r.tier.value == "fsynced_local"
            assert ops == ["fsync", "replace", "fsync_dir"] * 3
            assert [p.read_bytes() for p in sorted(tmp_path.iterdir())] == [b"0\n", b"1\n", b"2\n"]
        assert not sink._writer.has_staged_targets(source_unit_key(meta))
    finally:
        sink.close()
