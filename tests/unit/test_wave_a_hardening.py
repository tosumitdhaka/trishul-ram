"""Regression tests for Wave A (v1.9.1) security, data-loss, and Helm hardening."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tram.agent.assets import _atomic_write_bytes, _safe_join, _sync_all_schemas, _sync_mib
from tram.api.routers.ai import _path_allowed
from tram.connectors.bridge import BoundedBridgeQueue
from tram.connectors.file_sink_common import LocalRollingBackend
from tram.connectors.prometheus_rw.source import PrometheusRWSource
from tram.core.exceptions import SourceError
from tram.core.mib_compiler import delete_mib_artifacts, mib_candidates, validate_mib_name


class TestMibPathTraversal:
    @pytest.mark.parametrize(
        "bad_name",
        [
            "../secret",
            "..%2Fsecret",
            "a/b",
            "a\\b",
            "/etc/passwd",
            ".hidden",
            "",
            "IF-MIB/../other",
        ],
    )
    def test_validate_mib_name_rejects_traversal(self, bad_name: str):
        with pytest.raises(ValueError):
            validate_mib_name(bad_name)

    def test_delete_mib_artifacts_rejects_traversal(self, tmp_path: Path):
        outside = tmp_path / "outside.py"
        outside.write_text("# sensitive", encoding="utf-8")
        mib_dir = tmp_path / "mibs"
        mib_dir.mkdir()
        with pytest.raises(ValueError):
            delete_mib_artifacts("../outside", str(mib_dir))
        assert outside.exists()

    def test_valid_mib_names_accepted(self):
        assert validate_mib_name("IF-MIB") == "IF-MIB"
        assert validate_mib_name("SNMPv2_MIB") == "SNMPv2_MIB"
        assert "IF_MIB" in mib_candidates("IF-MIB")


class TestPrometheusRwSnappyCap:
    def test_varint_length_precheck_blocks_bomb_before_decompress(self):
        src = PrometheusRWSource({"path": "prom", "max_decompressed_bytes": 1024})
        # Snappy varint encoding 2,097,152 bytes (2 MiB) -> 0x80 0x80 0x80 0x01
        fake_bomb = bytes([0x80, 0x80, 0x80, 0x01, 0x00])
        assert src._snappy_uncompressed_length(fake_bomb) == 2_097_152
        with pytest.raises(SourceError, match="exceeds limit"):
            src._decompress(fake_bomb)


class TestWorkerAssetSyncHardening:
    def test_safe_join_blocks_traversal_and_absolute(self, tmp_path: Path):
        assert _safe_join(tmp_path, "../escape.json") is None
        assert _safe_join(tmp_path, "/etc/passwd") is None
        assert _safe_join(tmp_path, "sub/../../escape.json") is None
        assert _safe_join(tmp_path, "a\\b.json") is None
        valid = _safe_join(tmp_path, "subdir/schema.avsc")
        assert valid == (tmp_path / "subdir" / "schema.avsc").resolve()

    def test_atomic_write_bytes_creates_and_replaces(self, tmp_path: Path):
        dest = tmp_path / "nested" / "file.bin"
        _atomic_write_bytes(dest, b"v1")
        assert dest.read_bytes() == b"v1"
        _atomic_write_bytes(dest, b"v2")
        assert dest.read_bytes() == b"v2"
        # No leftover .tmp files
        assert [p.name for p in dest.parent.iterdir()] == ["file.bin"]

    def test_sync_all_schemas_skips_traversal_entry(self, tmp_path: Path):
        client = MagicMock()
        list_resp = MagicMock()
        list_resp.json.return_value = [{"path": "../pwned.json"}]
        client.get.return_value = list_resp
        schema_dir = tmp_path / "schemas"
        schema_dir.mkdir()
        _sync_all_schemas(client, schema_dir)
        assert not (tmp_path / "pwned.json").exists()
        assert client.get.call_count == 1  # only /api/schemas, never fetched traversal path

    def test_sync_mib_rejects_traversal_name(self, tmp_path: Path):
        client = MagicMock()
        _sync_mib(client, "../escape", tmp_path)
        client.get.assert_not_called()


class TestAiPathAllowlistNormalization:
    def test_rejects_dot_dot_and_percent_encoded_traversal(self):
        assert _path_allowed("/v1/messages", "/v1") is True
        assert _path_allowed("/v1/../admin", "/v1") is False
        assert _path_allowed("/v1/%2e%2e/admin", "/v1") is False
        assert _path_allowed("/v1\\..\\admin", "/v1") is False
        assert _path_allowed("/v1anything", "/v1") is False


class TestBoundedBridgeQueueHardening:
    def test_single_oversized_payload_does_not_deadlock_empty_queue(self):
        q = BoundedBridgeQueue(max_count=4, max_bytes=10)
        # Payload is 100 bytes > max_bytes=10, but queue is empty -> must succeed
        q.put((b"x" * 100, {}), timeout=0.5)
        assert q.qsize() == 1
        # Second item must block/fail until oversized item is drained
        with pytest.raises(Exception):
            q.put_nowait((b"y", {}))
        got = q.get_nowait()
        assert len(got[0]) == 100

    def test_put_cooperative_respects_stop_event(self):
        q = BoundedBridgeQueue(max_count=1, max_bytes=1024)
        q.put_nowait((b"first", {}))
        stop = threading.Event()
        stop.set()
        assert q.put_cooperative((b"second", {}), poll_s=0.01, stop_event=stop) is False


class TestLocalRollingBackendAtomicity:
    def test_replace_overwrites_without_unlinking_first(self, tmp_path: Path):
        backend = LocalRollingBackend(str(tmp_path), overwrite=True)
        final = tmp_path / "out.json"
        temp = tmp_path / ".out.json.tmp"
        final.write_bytes(b"old")
        temp.write_bytes(b"new")
        backend.replace(None, str(temp), str(final))
        assert final.read_bytes() == b"new"
        assert not temp.exists()

    def test_write_bytes_atomic_no_temp_leftover(self, tmp_path: Path):
        backend = LocalRollingBackend(str(tmp_path), overwrite=True)
        target = tmp_path / "direct.json"
        backend.write_bytes(None, str(target), b"hello")
        assert target.read_bytes() == b"hello"
        assert [p.name for p in tmp_path.iterdir()] == ["direct.json"]


class TestHelmTemplatesWaveA:
    def test_worker_termination_grace_and_tls_manager_url(self):
        worker_tpl = Path("helm/templates/worker-statefulset.yaml").read_text(encoding="utf-8")
        # terminationGracePeriodSeconds must appear inside spec.template.spec (6-space indent),
        # never at StatefulSet.spec (2-space indent).
        assert "\n  terminationGracePeriodSeconds: 45" not in worker_tpl
        assert "\n      terminationGracePeriodSeconds: 45" in worker_tpl
        assert "{{ if and .Values.tls .Values.tls.enabled }}https{{ else }}http{{ end }}" in worker_tpl

        mgr_tpl = Path("helm/templates/manager-statefulset.yaml").read_text(encoding="utf-8")
        assert "{{ if and .Values.tls .Values.tls.enabled }}https{{ else }}http{{ end }}" in mgr_tpl
