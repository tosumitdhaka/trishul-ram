"""Phase 8 backend contract tests (U1 in-memory runs count & U6 legacy UI gate)."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.api.app import create_app
from tram.api.routers.runs import router as runs_router
from tram.core.config import AppConfig
from tram.core.context import RunResult, RunStatus
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml


def _make_config(tmp_path, **overrides) -> AppConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    defaults = dict(
        host="127.0.0.1",
        port=8765,
        pipeline_dir=str(tmp_path / "pipelines"),
        state_dir=None,
        api_url="http://127.0.0.1:8765",
        log_level="INFO",
        log_format="json",
        workers=1,
        reload_on_start=False,
        node_id="test-node",
        db_url=f"sqlite:///{tmp_path / 'tram.db'}",
        shutdown_timeout=5,
        api_key="",
        rate_limit=0,
        rate_limit_window=60,
        tls_certfile="",
        tls_keyfile="",
        otel_endpoint="",
        otel_service="tram",
        watch_pipelines=False,
        mib_dir=str(tmp_path / "mibs"),
        schema_dir=str(tmp_path / "schemas"),
        schema_registry_url="",
        schema_registry_username="",
        schema_registry_password="",
        ui_dir="",
        ui_next_dir="",
        ui_default="next",
        auth_users="",
        templates_dir=str(tmp_path / "templates"),
        tram_mode="standalone",
        manager_url="http://127.0.0.1:8765",
        stats_interval=30,
        worker_urls="",
        worker_replicas=0,
        worker_service="tram-worker",
        worker_namespace="default",
        worker_port=8766,
        worker_ingress_port=8767,
        ha_enabled=False,
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


def _sample_yaml(name: str) -> str:
    return (
        f"name: {name}\n"
        f"enabled: true\n"
        f"schedule:\n"
        f"  type: manual\n"
        f"source:\n"
        f"  type: local\n"
        f"  path: /tmp/in.json\n"
        f"serializer_in:\n"
        f"  type: json\n"
        f"sinks:\n"
        f"  - type: local\n"
        f"    path: /tmp/out.json\n"
        f"    serializer_out:\n"
        f"      type: json\n"
    )


def test_in_memory_runs_count_returns_filtered_total():
    """U1: /api/runs/count returns exact in-memory count when db is None and manager is real."""
    app = FastAPI()
    app.include_router(runs_router)
    controller = PipelineController(db=None)
    manager = controller.manager
    app.state.db = None
    app.state.manager = manager
    app.state.controller = controller

    for pipe in ("alpha", "beta"):
        yml = _sample_yaml(pipe)
        controller.register(load_pipeline_from_yaml(yml), yaml_text=yml, source="api")

    now = datetime.now(UTC)
    manager._pipelines["alpha"].run_history.append(
        RunResult(run_id="r1", pipeline_name="alpha", status=RunStatus.SUCCESS, started_at=now, finished_at=now, records_in=1, records_out=1, records_skipped=0)
    )
    manager._pipelines["alpha"].run_history.append(
        RunResult(run_id="r2", pipeline_name="alpha", status=RunStatus.FAILED, started_at=now, finished_at=now, records_in=1, records_out=1, records_skipped=0)
    )
    manager._pipelines["beta"].run_history.append(
        RunResult(run_id="r3", pipeline_name="beta", status=RunStatus.SUCCESS, started_at=now, finished_at=now, records_in=1, records_out=1, records_skipped=0)
    )

    client = TestClient(app)
    assert client.get("/api/runs/count").json() == {"total": 3}
    assert client.get("/api/runs/count?pipeline=alpha").json() == {"total": 2}
    assert client.get("/api/runs/count?pipeline=alpha&status=failed").json() == {"total": 1}
    assert client.get("/api/runs/count?pipeline=beta&status=failed").json() == {"total": 0}


def test_legacy_ui_gate_default_off_and_opt_in(tmp_path, monkeypatch):
    """U6: /ui-legacy/ is disabled by default (404) and enabled when TRAM_ENABLE_LEGACY_UI=true."""
    legacy_dir = tmp_path / "ui-legacy"
    next_dir = tmp_path / "ui-next"
    legacy_dir.mkdir()
    next_dir.mkdir()
    (legacy_dir / "index.html").write_text("<html>legacy</html>", encoding="utf-8")
    (next_dir / "index.html").write_text("<html>next</html>", encoding="utf-8")

    monkeypatch.delenv("TRAM_ENABLE_LEGACY_UI", raising=False)
    app_default = create_app(
        _make_config(tmp_path, ui_dir=str(legacy_dir), ui_next_dir=str(next_dir), ui_default="next")
    )
    assert app_default.state.legacy_ui_enabled is False
    client_default = TestClient(app_default)
    assert client_default.get("/ui-legacy/").status_code == 404
    meta_default = client_default.get("/api/meta")
    assert meta_default.status_code == 200
    assert meta_default.json()["legacy_ui_enabled"] is False

    monkeypatch.setenv("TRAM_ENABLE_LEGACY_UI", "true")
    app_enabled = create_app(
        _make_config(tmp_path, ui_dir=str(legacy_dir), ui_next_dir=str(next_dir), ui_default="next")
    )
    assert app_enabled.state.legacy_ui_enabled is True
    client_enabled = TestClient(app_enabled)
    assert client_enabled.get("/ui-legacy/").status_code == 200
    assert "legacy" in client_enabled.get("/ui-legacy/").text
    meta_enabled = client_enabled.get("/api/meta")
    assert meta_enabled.status_code == 200
    assert meta_enabled.json()["legacy_ui_enabled"] is True
