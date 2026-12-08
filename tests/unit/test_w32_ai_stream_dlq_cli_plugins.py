"""Unit tests for Wave 3 PR 3.2:
- AI SSE streaming (POST /api/ai/suggest/stream)
- Cluster Drain / Resume endpoints (worker + manager)
- DLQ spool browser, secret masking, path-traversal containment, replay, delete
- CLI ergonomics (flat pipeline init, validate --json, --json / --yes flags)
- Plugin discovery via importlib.metadata.entry_points
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tram.agent.server import create_worker_app
from tram.api.routers import ai as ai_router_mod
from tram.api.routers import dlq as dlq_router_mod
from tram.api.routers import health as health_router_mod
from tram.cli import main as cli_mod
from tram.interfaces.base_source import BaseSource
from tram.interfaces.base_transform import BaseTransform
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.registry import registry as reg_mod

runner = CliRunner()


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.strip().split("\n\n"):
        ev_name = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


# ── 1. AI SSE Streaming ──────────────────────────────────────────────────────


class TestAiSuggestStream:
    def _client(self, *, db=None) -> TestClient:
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router_mod.router)
        return TestClient(app)

    def test_stream_503_when_unconfigured(self, monkeypatch):
        monkeypatch.delenv("TRAM_AI_API_KEY", raising=False)
        monkeypatch.delenv("TRAM_AI_BASE_URL", raising=False)
        client = self._client()
        resp = client.post("/api/ai/suggest/stream", json={"mode": "generate", "prompt": "hi"})
        assert resp.status_code == 503

    def test_stream_400_on_unknown_mode_and_unparseable_yaml(self, monkeypatch):
        monkeypatch.setenv("TRAM_AI_API_KEY", "sk-test")
        client = self._client()
        r1 = client.post("/api/ai/suggest/stream", json={"mode": "bogus"})
        assert r1.status_code == 400
        r2 = client.post(
            "/api/ai/suggest/stream",
            json={"mode": "modify", "yaml": "not: valid: {{{", "instruction": "x"},
        )
        assert r2.status_code == 400

    def test_stream_emits_status_chunks_result_and_done(self, monkeypatch):
        monkeypatch.delenv("TRAM_AI_API_KEY", raising=False)
        # Local Ollama HTTP endpoint works without api_key
        monkeypatch.setenv("TRAM_AI_BASE_URL", "http://127.0.0.1:11434")
        monkeypatch.setenv("TRAM_AI_PROVIDER", "openai")
        sample_yaml = (
            "name: stream-pipe\n"
            "source:\n  type: local\n  path: /in\n"
            "serializer_in:\n  type: json\n"
            "sinks:\n  - type: local\n    path: /out\n"
        )
        fake_res = ai_router_mod._AiResult(text=sample_yaml, tokens_in=10, tokens_out=20)
        client = self._client()
        with patch.object(ai_router_mod, "_call_ai", return_value=fake_res):
            resp = client.post(
                "/api/ai/suggest/stream",
                json={"mode": "generate", "prompt": "local json pipeline"},
            )
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        events = _parse_sse(resp.text)
        names = [name for name, _ in events]
        assert names[0] == "status"
        assert "chunk" in names
        assert "result" in names
        assert names[-1] == "done"
        result_payload = next(data for name, data in events if name == "result")
        assert "stream-pipe" in result_payload["yaml"]
        assert result_payload["valid"] is True


# ── 2. Cluster Drain / Resume ────────────────────────────────────────────────


class TestClusterDrainResume:
    def test_worker_drain_then_resume_transitions_admission_state(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_DATA_DIR", str(tmp_path))
        app = create_worker_app(worker_id="w-0")
        with TestClient(app) as client:
            r_drain = client.post("/agent/drain")
            assert r_drain.status_code == 202
            assert r_drain.json()["admission_state"] == "draining"

            r_resume = client.post("/agent/resume")
            assert r_resume.status_code == 200
            body = r_resume.json()
            assert body["resumed"] is True
            assert body["was_draining"] is True
            assert body["admission_state"] == "admitting"

    def test_manager_cluster_drain_and_resume_endpoints(self):
        app = FastAPI()
        app.include_router(health_router_mod.router)

        # Standalone mode (no worker_pool) -> 503
        app.state.worker_pool = None
        client = TestClient(app)
        assert client.post("/api/cluster/nodes/drain", json={"worker_url": "http://w0:8766"}).status_code == 503
        assert client.post("/api/cluster/nodes/resume", json={"worker_url": "http://w0:8766"}).status_code == 503

        # Manager mode with mock pool
        pool = MagicMock()
        pool.drain_worker.side_effect = lambda u: (
            {"draining": True} if u == "http://w0:8766" else (_ for _ in ()).throw(KeyError("Unknown"))
        )
        pool.resume_worker.return_value = {"resumed": True, "admission_state": "admitting"}
        app.state.worker_pool = pool

        assert client.post("/api/cluster/nodes/drain", json={"worker_url": "http://evil:8766"}).status_code == 404
        r_ok = client.post("/api/cluster/nodes/drain", json={"worker_url": "http://w0:8766"})
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True

        r_res = client.post("/api/cluster/nodes/resume", json={"worker_url": "http://w0:8766"})
        assert r_res.status_code == 200
        assert r_res.json()["result"]["resumed"] is True


# ── 3. DLQ Spool API ─────────────────────────────────────────────────────────


class TestDlqSpoolApi:
    def _client(self, controller=None) -> TestClient:
        app = FastAPI()
        app.state.controller = controller
        app.include_router(dlq_router_mod.router)
        return TestClient(app)

    def test_list_inspect_masks_secrets_and_blocks_traversal(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_DLQ_SPOOL_DIR", str(tmp_path))
        env_file = tmp_path / "pipe1-run1-20261208.json"
        env_file.write_text(json.dumps({
            "_pipeline": "pipe1",
            "_run_id": "run1",
            "_stage": "sink",
            "_error": "boom",
            "_timestamp": "2026-12-08T12:00:00Z",
            "record": {"user": "alice", "password": "super-secret-value", "api_key": "k-123"},
        }))
        client = self._client()

        r_list = client.get("/api/dlq")
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 1
        assert r_list.json()["items"][0]["id"] == env_file.name

        r_filter = client.get("/api/dlq?pipeline=other")
        assert r_filter.json()["count"] == 0

        r_get = client.get(f"/api/dlq/{env_file.name}")
        assert r_get.status_code == 200
        rec = r_get.json()["envelope"]["record"]
        assert rec["user"] == "alice"
        assert rec["password"] == "***redacted***"
        assert rec["api_key"] == "***redacted***"

        # Path traversal & invalid extension rejected
        assert client.get("/api/dlq/..%2Fsecret.json").status_code in (400, 404)
        assert client.get("/api/dlq/..secret.json").status_code == 400
        assert client.get("/api/dlq/not-json.txt").status_code == 400

    def test_replay_and_delete(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_DLQ_SPOOL_DIR", str(tmp_path))
        dlq_out = tmp_path / "replayed_dlq"
        dlq_out.mkdir()
        env_file = tmp_path / "pipe1-run2-20261208.json"
        env_file.write_text(json.dumps({
            "_pipeline": "pipe1",
            "_run_id": "run2",
            "_stage": "sink",
            "_error": "timeout",
            "_dlq_sink_error": "down",
            "record": {"k": 1},
        }))

        cfg = load_pipeline_from_yaml(f"""
name: pipe1
source:
  type: local
  path: {tmp_path}
serializer_in:
  type: json
sinks:
  - type: local
    path: {tmp_path}
dlq:
  type: local
  path: {dlq_out}
""")
        controller = MagicMock()
        controller.get.return_value = SimpleNamespace(config=cfg)
        client = self._client(controller=controller)

        r_replay = client.post(f"/api/dlq/{env_file.name}/replay")
        assert r_replay.status_code == 200
        assert r_replay.json()["replayed"] is True
        assert not env_file.exists()

        # Delete endpoint
        env2 = tmp_path / "pipe1-run3-20261208.json"
        env2.write_text(json.dumps({"_pipeline": "pipe1"}))
        r_del = client.delete(f"/api/dlq/{env2.name}")
        assert r_del.status_code == 200
        assert not env2.exists()


# ── 4. CLI Ergonomics ────────────────────────────────────────────────────────


class TestCliErgonomicsW32:
    @pytest.fixture(autouse=True)
    def _patch_cli_console(self, monkeypatch, caplog):
        mock_console = MagicMock()
        monkeypatch.setattr(cli_mod, "console", mock_console)
        monkeypatch.setattr(cli_mod, "err_console", mock_console)
        with caplog.at_level(logging.WARNING):
            yield

    def test_pipeline_init_emits_valid_flat_yaml_and_validate_json(self, tmp_path):
        out_file = tmp_path / "starter.yaml"
        with patch.object(cli_mod.console, "print"):
            res_init = CliRunner().invoke(
                cli_mod.app, ["pipeline", "init", "starter-pipe", "-o", str(out_file), "--yes"]
            )
        assert res_init.exit_code == 0
        yaml_text = out_file.read_text()
        assert "name: starter-pipe" in yaml_text
        assert "sinks:" in yaml_text
        assert 'version: "1"' not in yaml_text

        # Validate the scaffolded YAML with --json
        captured: list[str] = []
        with patch.object(cli_mod.console, "print", side_effect=lambda *a, **k: captured.append(str(a[0]))):
            res_val = CliRunner().invoke(cli_mod.app, ["validate", str(out_file), "--json"])
        assert res_val.exit_code == 0
        parsed = json.loads(captured[-1])
        assert parsed["valid"] is True
        assert parsed["pipeline"] == "starter-pipe"

    def test_validate_json_failure_and_plugins_json(self, tmp_path):
        bad_file = tmp_path / "bad.yaml"
        bad_file.write_text("not: valid: {{{")
        captured: list[str] = []
        with patch.object(cli_mod.console, "print", side_effect=lambda *a, **k: captured.append(str(a[0]))):
            res = runner.invoke(cli_mod.app, ["validate", str(bad_file), "--json"])
        assert res.exit_code == 1
        parsed = json.loads(captured[-1])
        assert parsed["valid"] is False
        assert parsed["errors"]

        captured.clear()
        with patch.object(cli_mod.console, "print", side_effect=lambda *a, **k: captured.append(str(a[0]))):
            res_p = runner.invoke(cli_mod.app, ["plugins", "--json"])
        assert res_p.exit_code == 0
        pdata = json.loads(captured[-1])
        assert {"sources", "sinks", "transforms", "serializers"} <= set(pdata)

    def test_pipeline_remove_yes_json(self):
        captured: list[str] = []
        with (
            patch.object(cli_mod, "_api_delete"),
            patch.object(cli_mod.console, "print", side_effect=lambda *a, **k: captured.append(str(a[0]))),
        ):
            res = runner.invoke(cli_mod.app, ["pipeline", "remove", "demo", "--yes", "--json"])
        assert res.exit_code == 0
        assert json.loads(captured[-1]) == {"removed": True, "name": "demo"}


# ── 5. Plugin Entry-Point Discovery ──────────────────────────────────────────


class TestEntryPointPluginDiscovery:
    def test_loads_valid_entry_points_and_skips_broken_ones(self, caplog, monkeypatch):
        class DummySource(BaseSource):
            def read(self):
                return iter(())

        class DummyTransform(BaseTransform):
            def apply(self, records):
                return records

        class _FakeEP:
            def __init__(self, name, loader):
                self.name = name
                self._loader = loader

            def load(self):
                return self._loader()

        fake_groups = {
            "tram.sources": [
                _FakeEP("ext_dummy_src", lambda: DummySource),
                _FakeEP("broken_src", lambda: (_ for _ in ()).throw(ImportError("missing dep"))),
                _FakeEP("wrong_type_src", lambda: object),
            ],
            "tram.transforms": [
                _FakeEP("ext_dummy_tf", lambda: DummyTransform),
            ],
            "tram.sinks": [],
            "tram.serializers": [],
        }

        monkeypatch.setattr(
            "importlib.metadata.entry_points",
            lambda *, group: fake_groups.get(group, []),
        )
        try:
            with caplog.at_level(logging.WARNING, logger="tram.registry.registry"):
                loaded = reg_mod.load_entry_point_plugins(force=True)
            assert "ext_dummy_src" in loaded["sources"]
            assert "ext_dummy_tf" in loaded["transforms"]
            assert reg_mod.get_source("ext_dummy_src") is DummySource
            assert reg_mod.get_transform("ext_dummy_tf") is DummyTransform
            assert any("broken_src" in r.message for r in caplog.records)
            assert any("wrong_type_src" in r.message for r in caplog.records)
        finally:
            reg_mod._sources.pop("ext_dummy_src", None)
            reg_mod._transforms.pop("ext_dummy_tf", None)
