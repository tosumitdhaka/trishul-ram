"""Wave 0 backend contract & dual-UI coexistence tests (TRAM v1.12.0)."""

from __future__ import annotations

import csv
import io
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tram.api.app import SPAStaticFiles, create_app
from tram.api.auth import (
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    create_token,
    create_ws_ticket,
    extract_pipeline_scope_target,
    generate_api_key,
    infer_audit_resource,
    required_role_for_request,
    verify_ws_ticket,
)
from tram.api.middleware import _redacted_audit_summary
from tram.api.routers import auth as auth_router
from tram.api.routers.pipelines import _sanitize_graph_target
from tram.api.routers.runs import _queued_run_to_dict
from tram.core.config import AppConfig
from tram.core.context import RunResult, RunStatus
from tram.persistence.db import TramDB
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


def _sample_yaml(
    name: str,
    *,
    source_type: str = "local",
    source_extra: str = "  path: /tmp/in.json\n",
    sink_type: str = "local",
    sink_extra: str = "  path: /tmp/out.json\n",
    schedule_type: str = "manual",
) -> str:
    return (
        f"name: {name}\n"
        f"enabled: true\n"
        f"schedule:\n"
        f"  type: {schedule_type}\n"
        f"source:\n"
        f"  type: {source_type}\n"
        f"{source_extra}"
        f"serializer_in:\n"
        f"  type: json\n"
        f"sinks:\n"
        f"  - type: {sink_type}\n"
        f"    serializer_out:\n"
        f"      type: json\n"
        f"  {sink_extra.replace(chr(10), chr(10) + '  ').rstrip()}\n"
    )


def _register_sample(app: FastAPI, name: str, yaml_text: str | None = None) -> None:
    yml = yaml_text or _sample_yaml(name)
    cfg = load_pipeline_from_yaml(yml)
    app.state.controller.register(cfg, yaml_text=yml, source="api")


# ── 1. Config & Dual-UI SPAStaticFiles ───────────────────────────────────────


def test_config_ui_defaults_and_env(monkeypatch):
    monkeypatch.delenv("TRAM_UI_NEXT_DIR", raising=False)
    monkeypatch.delenv("TRAM_UI_DEFAULT", raising=False)
    cfg = AppConfig.from_env()
    assert cfg.ui_next_dir == "/ui-next"
    assert cfg.ui_default == "next"

    # Explicit rollback to legacy via TRAM_UI_DEFAULT=legacy
    monkeypatch.setenv("TRAM_UI_NEXT_DIR", "/custom-next")
    monkeypatch.setenv("TRAM_UI_DEFAULT", "legacy")
    cfg2 = AppConfig.from_env()
    assert cfg2.ui_next_dir == "/custom-next"
    assert cfg2.ui_default == "legacy"

    # Explicit next mode
    monkeypatch.setenv("TRAM_UI_DEFAULT", "next")
    cfg3 = AppConfig.from_env()
    assert cfg3.ui_default == "next"

    # Invalid value falls back safely to "next"
    monkeypatch.setenv("TRAM_UI_DEFAULT", "invalid-value")
    cfg4 = AppConfig.from_env()
    assert cfg4.ui_default == "next"


def test_dual_ui_mounts_legacy_default_and_spa_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("TRAM_ENABLE_LEGACY_UI", raising=False)
    legacy_dir = tmp_path / "ui-legacy"
    next_dir = tmp_path / "ui-next"
    (legacy_dir).mkdir()
    (next_dir / "assets").mkdir(parents=True)
    (legacy_dir / "index.html").write_text("<html>legacy</html>", encoding="utf-8")
    (next_dir / "index.html").write_text("<html>next-spa</html>", encoding="utf-8")
    (next_dir / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")

    app = create_app(
        _make_config(
            tmp_path,
            ui_dir=str(legacy_dir),
            ui_next_dir=str(next_dir),
            ui_default="legacy",
            api_key="admin-key",
        )
    )
    client = TestClient(app)

    # Root redirects to /ui/
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/ui/"

    # /ui serves legacy when ui_default="legacy", /ui-legacy is disabled by default (404), /ui-next serves next
    assert "legacy" in client.get("/ui/").text
    assert client.get("/ui-legacy/").status_code == 404
    assert "next-spa" in client.get("/ui-next/").text

    # Opt-in TRAM_ENABLE_LEGACY_UI=true mounts /ui-legacy (200) in fallback branch too
    monkeypatch.setenv("TRAM_ENABLE_LEGACY_UI", "true")
    app_optin = create_app(
        _make_config(
            tmp_path,
            ui_dir=str(legacy_dir),
            ui_next_dir=str(next_dir),
            ui_default="legacy",
            api_key="admin-key",
        )
    )
    client_optin = TestClient(app_optin)
    assert client_optin.get("/ui-legacy/").status_code == 200
    assert "legacy" in client_optin.get("/ui-legacy/").text
    assert "console.log" in client.get("/ui-next/assets/app.js").text

    # Dotted client route falls back to index.html (200)
    r_dot = client.get("/ui-next/cluster/nodes/worker-1.example.com")
    assert r_dot.status_code == 200
    assert "next-spa" in r_dot.text

    # Missing asset under /assets/ or explicit static extension returns 404
    assert client.get("/ui-next/assets/missing.js").status_code == 404
    assert client.get("/ui-next/assets/anything").status_code == 404
    assert client.get("/ui-next/missing.css").status_code == 404
    assert client.get("/ui-next/data.json").status_code == 404
    assert client.get("/ui-next/mod.wasm").status_code == 404

    # Path traversal is rejected with 404 (never falls back to index.html)
    assert SPAStaticFiles._is_traversal_or_invalid("../secret.txt")
    assert SPAStaticFiles._is_traversal_or_invalid("a/../../secret.txt")
    r_trav = client.get("/ui-next/..%2fsecret.txt")
    assert r_trav.status_code == 404
    assert "top-secret" not in r_trav.text


def test_dual_ui_mounts_next_default_flip(tmp_path, monkeypatch):
    monkeypatch.delenv("TRAM_ENABLE_LEGACY_UI", raising=False)
    legacy_dir = tmp_path / "ui-legacy"
    next_dir = tmp_path / "ui-next"
    legacy_dir.mkdir()
    (next_dir / "assets").mkdir(parents=True)
    (legacy_dir / "index.html").write_text("<html>legacy</html>", encoding="utf-8")
    (next_dir / "index.html").write_text("<html>next-spa</html>", encoding="utf-8")

    # Default ui_default="next" serves ui-next at /ui/ and /ui-next/; /ui-legacy/ is 404 by default
    app = create_app(
        _make_config(
            tmp_path,
            ui_dir=str(legacy_dir),
            ui_next_dir=str(next_dir),
            api_key="admin-key",
        )
    )
    client = TestClient(app)

    assert client.get("/", follow_redirects=False).headers["location"] == "/ui/"
    assert "next-spa" in client.get("/ui/").text
    assert "next-spa" in client.get("/ui-next/").text
    assert client.get("/ui-legacy/").status_code == 404
    # SPA fallback and asset 404 behavior on default /ui mount
    assert "next-spa" in client.get("/ui/cluster/nodes/worker-1.example.com").text
    assert client.get("/ui/assets/missing.js").status_code == 404

    # Opt-in TRAM_ENABLE_LEGACY_UI=true serves legacy at /ui-legacy/ (200)
    monkeypatch.setenv("TRAM_ENABLE_LEGACY_UI", "true")
    app_optin = create_app(
        _make_config(
            tmp_path,
            ui_dir=str(legacy_dir),
            ui_next_dir=str(next_dir),
            api_key="admin-key",
        )
    )
    client_optin = TestClient(app_optin)
    r_legacy = client_optin.get("/ui-legacy/")
    assert r_legacy.status_code == 200
    assert "legacy" in r_legacy.text


# ── 2. Global StaleLeaderError → 503 Handler ─────────────────────────────────


def test_standby_returns_503_on_alerts_rollback_reload_and_bulk(tmp_path):
    app = create_app(_make_config(tmp_path))
    _register_sample(app, "pipe-a")

    # Simulate HA standby state on controller
    ctrl = app.state.controller
    ctrl._ha_enabled = True
    ctrl._is_leader = False
    ctrl._leader_id = "manager-leader-1"
    client = TestClient(app)

    # POST alert
    r1 = client.post(
        "/api/pipelines/pipe-a/alerts",
        json={"name": "high-errors", "condition": "records_failed > 0", "action": "webhook", "webhook_url": "https://hooks.example.com/alert"},
    )
    assert r1.status_code == 503
    assert r1.json()["role"] == "standby"
    assert r1.json()["leader_id"] == "manager-leader-1"

    # POST rollback
    r2 = client.post("/api/pipelines/pipe-a/rollback?version=1")
    assert r2.status_code == 503
    assert r2.json()["role"] == "standby"
    assert r2.json()["leader_id"] == "manager-leader-1"

    # POST reload
    r3 = client.post("/api/pipelines/reload")
    assert r3.status_code == 503
    assert r3.json()["role"] == "standby"
    assert r3.json()["leader_id"] == "manager-leader-1"

    # POST bulk
    r4 = client.post("/api/pipelines/bulk/stop", json={"names": ["pipe-a"]})
    assert r4.status_code == 503
    assert r4.json()["role"] == "standby"
    assert r4.json()["leader_id"] == "manager-leader-1"


# ── 3. GET /api/auth/session & Frozen GET /api/auth/me ───────────────────────


def test_auth_session_all_modes_and_frozen_auth_me(tmp_path):
    # (a) No-auth mode: /me returns 403, /session returns anonymous admin
    app_noauth = create_app(_make_config(tmp_path / "noauth"))
    c_noauth = TestClient(app_noauth)
    assert c_noauth.get("/api/auth/me").status_code == 403
    sess = c_noauth.get("/api/auth/session")
    assert sess.status_code == 200
    assert sess.json() == {
        "authenticated": False,
        "auth_mode": "anonymous",
        "actor": "anonymous",
        "username": None,
        "role": "admin",
        "allowed_pipelines": None,
        "browser_auth_enabled": False,
    }

    # (b) Legacy key + DB scoped key + Bearer mode
    app_auth = create_app(
        _make_config(
            tmp_path / "withauth",
            api_key="legacy-secret",
            auth_users="alice:secret123",
        )
    )
    raw_key, key_prefix, key_hash = generate_api_key()
    app_auth.state.db.create_api_key(
        name="viewer-scoped",
        key_hash=key_hash,
        key_prefix=key_prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["pipe-*"],
        created_by="test",
    )
    c_auth = TestClient(app_auth)

    # Legacy key
    r_leg = c_auth.get("/api/auth/session", headers={"X-API-Key": "legacy-secret"})
    assert r_leg.status_code == 200
    assert r_leg.json()["authenticated"] is True
    assert r_leg.json()["auth_mode"] == "legacy_key"
    assert r_leg.json()["role"] == "admin"
    assert r_leg.json()["username"] is None
    assert r_leg.json()["browser_auth_enabled"] is True

    # Scoped DB API key
    r_key = c_auth.get("/api/auth/session", headers={"X-API-Key": raw_key})
    assert r_key.status_code == 200
    assert r_key.json() == {
        "authenticated": True,
        "auth_mode": "api_key",
        "actor": "key:viewer-scoped",
        "username": None,
        "role": "viewer",
        "allowed_pipelines": ["pipe-*"],
        "browser_auth_enabled": True,
    }

    # Bearer token
    token = create_token("alice", role=ROLE_OPERATOR, allowed_pipelines=["ops-*"])
    r_bearer = c_auth.get("/api/auth/session", headers={"Authorization": f"Bearer {token}"})
    assert r_bearer.status_code == 200
    assert r_bearer.json() == {
        "authenticated": True,
        "auth_mode": "bearer",
        "actor": "user:alice",
        "username": "alice",
        "role": "operator",
        "allowed_pipelines": ["ops-*"],
        "browser_auth_enabled": True,
    }

    # (c) Isolated router without APIKeyMiddleware falls back safely
    isolated = FastAPI()
    isolated.state.config = _make_config(tmp_path / "iso")
    isolated.include_router(auth_router.router)
    c_iso = TestClient(isolated)
    r_iso = c_iso.get("/api/auth/session")
    assert r_iso.status_code == 200
    assert r_iso.json()["auth_mode"] == "anonymous"
    assert r_iso.json()["authenticated"] is False


# ── 4. WS Ticket Issuance, Replay, Pipeline Binding, Origin & Redaction ──────


def test_ws_ticket_auth_replay_binding_origin_and_audit_exclusion(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "pipe-a")
    _register_sample(app, "pipe-b")

    raw_viewer, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scoped-viewer",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["pipe-a"],
        created_by="test",
    )
    client = TestClient(app)

    # Scoped viewer rejected for wildcard '*' and out-of-scope 'pipe-b'
    assert (
        client.post("/api/auth/ws-ticket", json={"pipeline": "*"}, headers={"X-API-Key": raw_viewer}).status_code
        == 403
    )
    assert (
        client.post("/api/auth/ws-ticket", json={"pipeline": "pipe-b"}, headers={"X-API-Key": raw_viewer}).status_code
        == 403
    )

    # Scoped viewer succeeds for 'pipe-a'
    r_tkt = client.post("/api/auth/ws-ticket", json={"pipeline": "pipe-a"}, headers={"X-API-Key": raw_viewer})
    assert r_tkt.status_code == 200
    ticket = r_tkt.json()["ticket"]
    assert r_tkt.json()["pipeline"] == "pipe-a"
    assert r_tkt.json()["expires_in"] == 30

    # /api/auth/ws-ticket is excluded from audit_log noise
    audit_logs = app.state.db.get_audit_logs()["items"]
    assert all(item["path"] != "/api/auth/ws-ticket" for item in audit_logs)

    # Ticket bound to pipe-a fails on pipe-b with 1008 Forbidden
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/api/pipelines/pipe-b/logs/stream?ticket={ticket}&tail=0"):
            pass
    assert exc_info.value.code == 1008
    assert exc_info.value.reason == "Forbidden"

    # Re-mint fresh ticket for pipe-a (since previous verify consumed jti)
    ticket2 = client.post(
        "/api/auth/ws-ticket", json={"pipeline": "pipe-a"}, headers={"X-API-Key": raw_viewer}
    ).json()["ticket"]

    # Valid ticket + matching Origin succeeds in API-key-only mode
    with client.websocket_connect(
        f"/api/pipelines/pipe-a/logs/stream?ticket={ticket2}&tail=0",
        headers={"Origin": "http://testserver"},
    ):
        pass

    # Replay of same ticket fails with 1008 Unauthorized
    with pytest.raises(WebSocketDisconnect) as exc_replay:
        with client.websocket_connect(f"/api/pipelines/pipe-a/logs/stream?ticket={ticket2}&tail=0"):
            pass
    assert exc_replay.value.code == 1008
    assert exc_replay.value.reason == "Unauthorized"

    # Cross-origin Origin mismatch fails with 1008 Forbidden
    ticket3 = client.post(
        "/api/auth/ws-ticket", json={"pipeline": "pipe-a"}, headers={"X-API-Key": raw_viewer}
    ).json()["ticket"]
    with pytest.raises(WebSocketDisconnect) as exc_origin:
        with client.websocket_connect(
            f"/api/pipelines/pipe-a/logs/stream?ticket={ticket3}&tail=0",
            headers={"Origin": "https://evil.example.com"},
        ):
            pass
    assert exc_origin.value.code == 1008
    assert exc_origin.value.reason == "Forbidden"

    # Missing pipeline closes with 1008 "Pipeline not found"
    tkt_missing = client.post(
        "/api/auth/ws-ticket", json={"pipeline": "does-not-exist"}, headers={"X-API-Key": "master-key"}
    ).json()["ticket"]
    with pytest.raises(WebSocketDisconnect) as exc_missing:
        with client.websocket_connect(
            f"/api/pipelines/does-not-exist/logs/stream?ticket={tkt_missing}&tail=0"
        ):
            pass
    assert exc_missing.value.code == 1008
    assert exc_missing.value.reason == "Pipeline not found"

    # Expired ticket rejected
    expired_ticket = create_ws_ticket(
        actor="user:a", role=ROLE_VIEWER, allowed_pipelines=None, pipeline="pipe-a", ttl=-5
    )
    assert verify_ws_ticket(expired_ticket) is None


def test_ticket_query_param_redacted_in_audit_summary():
    fake_req = SimpleNamespace(
        query_params={"ticket": "secret-jwt-value", "limit": "10"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    summary = _redacted_audit_summary(fake_req)
    assert summary["query"]["ticket"] == "***redacted***"
    assert summary["query"]["limit"] == "10"


# ── 5. Pipeline Dependency Graph & Allowlist / URL Sanitization ──────────────


def test_pipeline_graph_allowlist_sanitization_and_scope(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(
        app,
        "producer",
        _sample_yaml(
            "producer",
            source_type="local",
            source_extra="  path: /tmp/in.json\n",
            sink_type="local",
            sink_extra="  path: /shared/stream.jsonl\n",
        ),
    )
    _register_sample(
        app,
        "consumer",
        _sample_yaml(
            "consumer",
            source_type="local",
            source_extra="  path: /shared/stream.jsonl\n",
            sink_type="local",
            sink_extra="  path: /tmp/final.jsonl\n",
        ),
    )
    _register_sample(
        app,
        "hidden-pipe",
        _sample_yaml(
            "hidden-pipe",
            source_type="local",
            source_extra="  path: /shared/stream.jsonl\n",
            sink_type="local",
            sink_extra="  path: /tmp/hidden.jsonl\n",
        ),
    )

    raw_viewer, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="graph-viewer",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["producer", "consumer"],
        created_by="test",
    )

    client = TestClient(app)
    r = client.get("/api/pipelines/graph", headers={"X-API-Key": raw_viewer})
    assert r.status_code == 200
    body = r.json()
    node_names = {n["name"] for n in body["nodes"]}
    assert node_names == {"producer", "consumer"}
    assert body["edges"] == [
        {
            "from": "producer",
            "to": "consumer",
            "via_type": "local",
            "target": "/shared/stream.jsonl",
        }
    ]

    # URL credential & query stripping
    assert (
        _sanitize_graph_target("https://user:supersecret@broker.local:8443/topics/pm?token=abc")
        == "https://broker.local:8443/topics/pm"
    )
    assert _sanitize_graph_target("/webhooks/ingest?api_key=xyz") == "/webhooks/ingest"

    # Reserved segment exclusions in auth.py
    assert extract_pipeline_scope_target("GET", "/api/pipelines/graph") is None
    assert extract_pipeline_scope_target("POST", "/api/pipelines/bulk/stop") is None
    assert infer_audit_resource("/api/pipelines/graph") == ("pipelines", None)
    assert infer_audit_resource("/api/pipelines/bulk/stop") == ("pipelines", None)


# ── 6. Bulk Pipeline Actions, RBAC & Per-Pipeline Audit ──────────────────────


def test_bulk_pipeline_actions_rbac_dedup_partial_failure_and_audit(tmp_path):
    assert required_role_for_request("POST", "/api/pipelines/bulk/start") == ROLE_OPERATOR
    assert required_role_for_request("POST", "/api/pipelines/bulk/stop") == ROLE_OPERATOR
    assert required_role_for_request("POST", "/api/pipelines/bulk/restart") == ROLE_OPERATOR
    assert required_role_for_request("POST", "/api/pipelines/bulk/delete") == ROLE_ADMIN
    assert required_role_for_request("POST", "/api/auth/ws-ticket") == ROLE_VIEWER
    assert required_role_for_request("POST", "/api/ai/suggest") == ROLE_OPERATOR
    assert required_role_for_request("POST", "/api/ai/suggest/stream") == ROLE_OPERATOR
    assert required_role_for_request("PUT", "/api/ai/config") == ROLE_ADMIN
    assert required_role_for_request("POST", "/api/ai/test") == ROLE_ADMIN

    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "pipe-1")
    _register_sample(app, "pipe-2")

    raw_op, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scoped-op",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_OPERATOR,
        allowed_pipelines=["pipe-1"],
        created_by="test",
    )

    client = TestClient(app)

    # Validation: 0 names -> 422, 51 unique names -> 422
    assert (
        client.post("/api/pipelines/bulk/stop", json={"names": []}, headers={"X-API-Key": "master-key"}).status_code
        == 422
    )
    assert (
        client.post(
            "/api/pipelines/bulk/stop",
            json={"names": [f"p-{i}" for i in range(51)]},
            headers={"X-API-Key": "master-key"},
        ).status_code
        == 422
    )

    # Operator cannot bulk delete -> 403
    assert (
        client.post(
            "/api/pipelines/bulk/delete",
            json={"names": ["pipe-1"]},
            headers={"X-API-Key": raw_op},
        ).status_code
        == 403
    )

    # Operator bulk stop with duplicates + out-of-scope pipe-2 -> 200 partial failure
    r = client.post(
        "/api/pipelines/bulk/stop",
        json={"names": ["pipe-1", "pipe-1", "pipe-2"]},
        headers={"X-API-Key": raw_op},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["action"] == "stop"
    assert body["succeeded"] == 1
    assert body["failed"] == 1
    assert len(body["results"]) == 2
    assert body["results"][0] == {"name": "pipe-1", "ok": True, "status": "stopped"}
    assert body["results"][1]["name"] == "pipe-2"
    assert body["results"][1]["ok"] is False
    assert "Forbidden" in body["results"][1]["detail"]

    # Per-pipeline audit entries written
    logs = app.state.db.get_audit_logs(resource_type="pipelines")["items"]
    bulk_logs = [entry for entry in logs if entry["path"] == "/api/pipelines/bulk/stop" and entry["resource_id"]]
    assert {entry["resource_id"] for entry in bulk_logs} == {"pipe-1", "pipe-2"}


# ── 7. Operations SQL Filter Pushdown ────────────────────────────────────────


def test_operations_sql_filter_before_limit(tmp_path):
    app = create_app(_make_config(tmp_path))
    _register_sample(app, "ops-pipe")
    ctrl = app.state.controller

    # Record an older 'trigger' op, then 5 newer 'stop' ops
    ctrl.record_completed_lifecycle_operation("ops-pipe", "trigger", detail="old trigger")
    time.sleep(0.01)
    for i in range(5):
        ctrl.record_completed_lifecycle_operation("ops-pipe", "stop", detail=f"stop-{i}")

    client = TestClient(app)
    # With limit=1 and op_kind=trigger, SQL pushdown must find the older trigger row
    r = client.get("/api/pipelines/ops-pipe/operations?limit=1&op_kind=trigger&state=complete")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1
    assert rows[0]["op_kind"] == "trigger"
    assert rows[0]["state"] == "complete"


# ── 8. Queued/Completed CSV Parity & Scope Filtering (runs, health, ai, stats)


def test_queued_run_schema_and_mixed_csv_export(tmp_path):
    now = datetime.now(UTC)
    q = _queued_run_to_dict({"run_id": "q-1", "pipeline_name": "p1", "requested_at": now})
    for key in ("records_failed", "dlq_succeeded", "dlq_failed", "disposition", "spool"):
        assert key in q

    app = create_app(_make_config(tmp_path))
    _register_sample(app, "p1")
    db: TramDB = app.state.db

    # Insert one completed run and one queued run
    completed = RunResult(
        run_id="c-1",
        pipeline_name="p1",
        status=RunStatus.SUCCESS,
        started_at=now - timedelta(seconds=10),
        finished_at=now - timedelta(seconds=5),
        records_in=10,
        records_out=10,
        records_skipped=0,
    )
    db.save_run(completed)
    db.save_queued_run(
        run_id="q-1",
        pipeline_name="p1",
        yaml_snapshot=_sample_yaml("p1"),
        requested_at=now,
        expires_at=now + timedelta(seconds=300),
    )

    client = TestClient(app)
    r = client.get("/api/runs?format=csv")
    assert r.status_code == 200
    parsed = list(csv.DictReader(io.StringIO(r.text)))
    assert len(parsed) == 2
    assert {row["run_id"] for row in parsed} == {"c-1", "q-1"}
    assert "records_failed" in parsed[0]
    assert "disposition" in parsed[0]


def test_daemon_status_and_cluster_nodes_scope_filtering(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    raw_viewer, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scope-v",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["allowed-*"],
        created_by="test",
    )

    # Mock scheduler status
    app.state.scheduler = SimpleNamespace(
        get_scheduler_status=lambda: {
            "scheduler_running": True,
            "active_streams": ["allowed-stream", "secret-stream"],
            "scheduled_jobs": [
                {"pipeline": "allowed-batch", "next_run": None},
                {"pipeline": "secret-batch", "next_run": None},
            ],
            "workers": None,
        }
    )

    # Mock worker pool + controller assignments
    mock_pool = MagicMock()
    mock_pool.healthy_workers.return_value = ["http://w1:8766"]
    mock_pool.status.return_value = [
        {
            "url": "http://w1:8766",
            "worker_id": "w1",
            "running_pipelines": ["allowed-stream", "secret-stream"],
            "running": [{"pipeline_name": "allowed-batch"}, {"pipeline_name": "secret-batch"}],
            "streams": [{"pipeline_name": "allowed-stream"}, {"pipeline_name": "secret-stream"}],
        }
    ]
    app.state.worker_pool = mock_pool
    app.state.controller.get_active_broadcast_placements = lambda: [
        {"pipeline_name": "allowed-stream", "slots": [{"worker_url": "http://w1:8766"}]},
        {"pipeline_name": "secret-stream", "slots": [{"worker_url": "http://w1:8766"}]},
    ]
    app.state.controller.get_active_batch_runs = lambda: []

    client = TestClient(app)

    r_daemon = client.get("/api/daemon/status", headers={"X-API-Key": raw_viewer})
    assert r_daemon.status_code == 200
    assert r_daemon.json()["active_streams"] == ["allowed-stream"]
    assert [j["pipeline"] for j in r_daemon.json()["scheduled_jobs"]] == ["allowed-batch"]

    r_nodes = client.get("/api/cluster/nodes", headers={"X-API-Key": raw_viewer})
    assert r_nodes.status_code == 200
    w = r_nodes.json()["workers"][0]
    assert w["assigned_pipelines"] == ["allowed-stream"]
    assert w["running_pipelines"] == ["allowed-stream"]
    assert [x["pipeline_name"] for x in w["running"]] == ["allowed-batch"]
    assert [x["pipeline_name"] for x in w["streams"]] == ["allowed-stream"]


def test_ai_triage_scope_and_replay_request_state(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "secret-pipe")
    now = datetime.now(UTC)
    app.state.db.save_run(
        RunResult(
            run_id="run-secret",
            pipeline_name="secret-pipe",
            status=RunStatus.FAILED,
            started_at=now - timedelta(seconds=5),
            finished_at=now,
            records_in=1,
            records_out=0,
            records_skipped=0,
            error="boom",
        )
    )
    # Configure AI in DB so endpoint reaches triage logic
    app.state.db.set_setting("ai.provider", "openai")
    app.state.db.set_setting("ai.api_key", "sk-test-1234567890")

    raw_op, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scoped-op-ai",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_OPERATOR,
        allowed_pipelines=["allowed-pipe"],
        created_by="test",
    )
    client = TestClient(app)

    # Direct triage returns 403 for out-of-scope run
    r = client.post(
        "/api/ai/suggest",
        json={"mode": "triage", "run_id": "run-secret"},
        headers={"X-API-Key": raw_op},
    )
    assert r.status_code == 403

    # Streaming triage (_ReplayRequest preserves request.state) emits 403 error event
    r_stream = client.post(
        "/api/ai/suggest/stream",
        json={"mode": "triage", "run_id": "run-secret"},
        headers={"X-API-Key": raw_op},
    )
    assert r_stream.status_code == 200
    assert '"status": 403' in r_stream.text


def test_stats_optional_pipeline_filter(tmp_path):
    app = create_app(_make_config(tmp_path))
    _register_sample(app, "pipe-alpha")
    _register_sample(app, "pipe-beta")
    now = datetime.now(UTC)
    app.state.db.save_run(
        RunResult(
            run_id="r-alpha",
            pipeline_name="pipe-alpha",
            status=RunStatus.SUCCESS,
            started_at=now - timedelta(seconds=10),
            finished_at=now - timedelta(seconds=5),
            records_in=100,
            records_out=95,
            records_skipped=5,
        )
    )
    app.state.db.save_run(
        RunResult(
            run_id="r-beta",
            pipeline_name="pipe-beta",
            status=RunStatus.SUCCESS,
            started_at=now - timedelta(seconds=10),
            finished_at=now - timedelta(seconds=5),
            records_in=500,
            records_out=500,
            records_skipped=0,
        )
    )

    client = TestClient(app)
    r_all = client.get("/api/stats")
    assert r_all.status_code == 200
    assert r_all.json()["pipelines_total"] == 2
    assert r_all.json()["records_out_last_15m"] == 595

    r_alpha = client.get("/api/stats?pipeline=pipe-alpha")
    assert r_alpha.status_code == 200
    data = r_alpha.json()
    assert data["pipelines_total"] == 1
    assert data["runs_last_hour"] == 1
    assert data["records_out_last_15m"] == 95
    assert [p["name"] for p in data["per_pipeline"]] == ["pipe-alpha"]


# ── 12. Adversarial Review Hardening & Negative Security Tests ───────────────


def test_daemon_status_filters_workers_and_recomputes_counts(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    raw_scoped, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scoped-worker-viewer",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["prod-*"],
        created_by="test",
    )

    raw_worker = {
        "url": "http://worker-1:8001",
        "ok": True,
        "assigned_pipelines": ["prod-a", "secret-b"],
        "running_pipelines": ["prod-a", "secret-b"],
        "running": ["prod-a", "secret-b"],
        "streams": ["prod-stream", "secret-stream"],
        "active_streams": 2,
        "active_runs": 4,
    }
    orig_sched = app.state.scheduler.get_scheduler_status
    app.state.scheduler.get_scheduler_status = lambda: {
        **orig_sched(),
        "active_streams": ["prod-stream", "secret-stream"],
        "scheduled_jobs": [
            {"id": "j1", "pipeline": "prod-a"},
            {"id": "j2", "pipeline": "secret-b"},
        ],
        "workers": [raw_worker],
    }

    client = TestClient(app)
    r = client.get("/api/daemon/status", headers={"X-API-Key": raw_scoped})
    assert r.status_code == 200
    body = r.json()
    assert len(body["workers"]) == 1
    w = body["workers"][0]
    assert w["assigned_pipelines"] == ["prod-a"]
    assert w["running_pipelines"] == ["prod-a"]
    assert w["running"] == ["prod-a"]
    assert w["streams"] == ["prod-stream"]
    assert w["active_streams"] == 1
    assert w["active_runs"] == 2
    # Must not mutate the original worker dict in-place
    assert raw_worker["assigned_pipelines"] == ["prod-a", "secret-b"]
    assert raw_worker["active_runs"] == 4


def test_auth_session_and_ws_ticket_fail_closed_with_and_without_middleware(tmp_path):
    # Full app with auth enabled rejects missing / invalid credentials with 401
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    client = TestClient(app)
    assert client.get("/api/auth/session").status_code == 401
    assert client.get("/api/auth/session", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/auth/ws-ticket", json={"pipeline": "p1"}).status_code == 401
    assert client.post(
        "/api/auth/ws-ticket",
        json={"pipeline": "p1"},
        headers={"X-API-Key": "wrong"},
    ).status_code == 401

    # Isolated router WITHOUT APIKeyMiddleware must also fail closed (401) when auth is configured
    bare = FastAPI()
    bare.state.config = _make_config(tmp_path, api_key="master-key")
    bare.state.db = app.state.db
    bare.include_router(auth_router.router)
    bare_client = TestClient(bare)
    assert bare_client.get("/api/auth/session").status_code == 401
    assert bare_client.post("/api/auth/ws-ticket", json={"pipeline": "p1"}).status_code == 401


def test_stats_pipeline_query_forbidden_for_out_of_scope_key(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "allowed-p")
    _register_sample(app, "forbidden-p")

    raw_scoped, prefix, key_hash = generate_api_key()
    app.state.db.create_api_key(
        name="scoped-stats",
        key_hash=key_hash,
        key_prefix=prefix,
        role=ROLE_VIEWER,
        allowed_pipelines=["allowed-*"],
        created_by="test",
    )
    client = TestClient(app)
    r_ok = client.get("/api/stats?pipeline=allowed-p", headers={"X-API-Key": raw_scoped})
    assert r_ok.status_code == 200
    r_denied = client.get("/api/stats?pipeline=forbidden-p", headers={"X-API-Key": raw_scoped})
    assert r_denied.status_code == 403


def test_bulk_negative_cases_shared_request_id_and_no_duplicate_audit_row(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "pipe-ok")

    raw_viewer, v_pref, v_hash = generate_api_key()
    app.state.db.create_api_key(
        name="bulk-viewer",
        key_hash=v_hash,
        key_prefix=v_pref,
        role=ROLE_VIEWER,
        allowed_pipelines=None,
        created_by="test",
    )
    raw_op, o_pref, o_hash = generate_api_key()
    app.state.db.create_api_key(
        name="bulk-op",
        key_hash=o_hash,
        key_prefix=o_pref,
        role=ROLE_OPERATOR,
        allowed_pipelines=None,
        created_by="test",
    )
    client = TestClient(app)

    # Viewer cannot call bulk/start (403)
    assert client.post(
        "/api/pipelines/bulk/start",
        json={"names": ["pipe-ok"]},
        headers={"X-API-Key": raw_viewer},
    ).status_code == 403

    # Invalid action: 403 for operator (defaults to admin), 422 for admin
    assert client.post(
        "/api/pipelines/bulk/bogus",
        json={"names": ["pipe-ok"]},
        headers={"X-API-Key": raw_op},
    ).status_code == 403
    assert client.post(
        "/api/pipelines/bulk/bogus",
        json={"names": ["pipe-ok"]},
        headers={"X-API-Key": "master-key"},
    ).status_code == 422

    # Valid bulk stop with one existing and one nonexistent pipeline (404 item in results)
    r = client.post(
        "/api/pipelines/bulk/stop",
        json={"names": ["pipe-ok", "does-not-exist"]},
        headers={"X-API-Key": raw_op},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["succeeded"] == 1
    assert body["failed"] == 1
    by_name = {item["name"]: item for item in body["results"]}
    assert by_name["pipe-ok"]["ok"] is True
    assert by_name["does-not-exist"]["ok"] is False

    # Audit rows for bulk/stop must have non-null shared request_id and ZERO duplicate resource_id=None row
    logs = app.state.db.get_audit_logs(limit=50)["items"]
    stop_logs = [row for row in logs if row["path"] == "/api/pipelines/bulk/stop"]
    assert len(stop_logs) == 2
    assert all(row["resource_id"] is not None for row in stop_logs)
    assert {row["resource_id"] for row in stop_logs} == {"pipe-ok", "does-not-exist"}
    req_ids = {row["request_id"] for row in stop_logs}
    assert len(req_ids) == 1
    assert next(iter(req_ids))  # non-empty request_id propagated from middleware


def test_ws_ticket_blank_pipeline_and_strict_origin_validation(tmp_path):
    app = create_app(_make_config(tmp_path, api_key="master-key"))
    _register_sample(app, "ws-pipe")
    client = TestClient(app)

    # Blank / whitespace pipeline rejected with 422
    assert client.post(
        "/api/auth/ws-ticket",
        json={"pipeline": "   "},
        headers={"X-API-Key": "master-key"},
    ).status_code == 422

    def _mint() -> str:
        resp = client.post(
            "/api/auth/ws-ticket",
            json={"pipeline": "ws-pipe"},
            headers={"X-API-Key": "master-key"},
        )
        assert resp.status_code == 200
        return resp.json()["ticket"]

    # Bad origins rejected with 1008 Forbidden
    for bad_origin in (
        "null",
        "http://evil.com.testserver",
        "ftp://testserver",
        "http://user@testserver",
    ):
        t = _mint()
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                f"/api/pipelines/ws-pipe/logs/stream?tail=0&ticket={t}",
                headers={"Origin": bad_origin},
            ):
                pass
        assert exc.value.code == 1008
        assert exc.value.reason == "Forbidden"

    # Valid default-port Origin accepted (http://testserver:80 matches Host: testserver)
    t_ok = _mint()
    with client.websocket_connect(
        f"/api/pipelines/ws-pipe/logs/stream?tail=0&ticket={t_ok}",
        headers={"Origin": "http://testserver:80"},
    ) as ws:
        ws.close()

    # Valid https default-port Origin accepted
    t_ok2 = _mint()
    with client.websocket_connect(
        f"/api/pipelines/ws-pipe/logs/stream?tail=0&ticket={t_ok2}",
        headers={"Origin": "https://testserver:443"},
    ) as ws:
        ws.close()


def test_standby_returns_503_on_alert_put_and_delete(tmp_path):
    app = create_app(_make_config(tmp_path))
    _register_sample(app, "pipe-alerts")
    client = TestClient(app)

    # Create an alert while leader so index 0 exists
    r_create = client.post(
        "/api/pipelines/pipe-alerts/alerts",
        json={
            "name": "err-alert",
            "condition": "records_failed > 0",
            "action": "webhook",
            "webhook_url": "https://hooks.example.com/a",
        },
    )
    assert r_create.status_code == 201

    # Demote to standby
    ctrl = app.state.controller
    ctrl._ha_enabled = True
    ctrl._is_leader = False
    ctrl._leader_id = "manager-leader-2"

    r_put = client.put(
        "/api/pipelines/pipe-alerts/alerts/0",
        json={
            "name": "err-alert-v2",
            "condition": "records_failed > 5",
            "action": "webhook",
            "webhook_url": "https://hooks.example.com/b",
        },
    )
    assert r_put.status_code == 503
    assert r_put.json()["role"] == "standby"
    assert r_put.json()["leader_id"] == "manager-leader-2"

    r_del = client.delete("/api/pipelines/pipe-alerts/alerts/0")
    assert r_del.status_code == 503
    assert r_del.json()["role"] == "standby"
    assert r_del.json()["leader_id"] == "manager-leader-2"


def test_sanitize_graph_target_edge_cases():
    # Malformed port does not raise ValueError and strips credentials + query
    assert (
        _sanitize_graph_target("postgres://admin:s3cr3t@db.internal:badport/orders?sslmode=require")
        == "postgres://db.internal:badport/orders"
    )
    # IPv6 host preserved with brackets, credentials and query stripped
    assert (
        _sanitize_graph_target("https://user:pass@[2001:db8::1]:8443/v1/events?token=abc#frag")
        == "https://[2001:db8::1]:8443/v1/events"
    )
    # Schemeless user:pass@host/path strips userinfo before first slash
    assert (
        _sanitize_graph_target("user:pass@broker.internal:9092/events?group=g1")
        == "broker.internal:9092/events"
    )
    # Local path containing '@' after leading slash is preserved
    assert _sanitize_graph_target("/var/data/file@2026.json") == "/var/data/file@2026.json"


def test_ws_ticket_used_jtis_bounded_eviction(monkeypatch):
    from tram.api import auth as auth_mod

    monkeypatch.setattr(auth_mod, "_WS_TICKET_MAX_USED_JTIS", 5)
    with auth_mod._WS_TICKET_LOCK:
        auth_mod._WS_TICKET_USED_JTIS.clear()

    tickets = [
        create_ws_ticket(actor="u", role=ROLE_VIEWER, allowed_pipelines=None, pipeline="p1", ttl=60)
        for _ in range(8)
    ]
    for t in tickets:
        assert verify_ws_ticket(t) is not None

    with auth_mod._WS_TICKET_LOCK:
        assert len(auth_mod._WS_TICKET_USED_JTIS) <= 5
