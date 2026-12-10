"""Unit tests for Wave 3 (GH #63): RBAC, per-pipeline key scoping, /api/keys, and audit log."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.api.auth import (
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    create_token,
    extract_pipeline_scope_target,
    hash_api_key,
    infer_audit_resource,
    pipeline_allowed,
    required_role_for_request,
    role_allows,
    verify_token_claims,
)
from tram.api.middleware import APIKeyMiddleware
from tram.api.routers import audit as audit_router
from tram.api.routers import auth as auth_router
from tram.api.routers import keys as keys_router
from tram.core.config import AppConfig
from tram.persistence.db import TramDB


def _build_test_app(
    tmp_path,
    *,
    api_key: str = "",
    auth_users: str = "",
) -> tuple[FastAPI, TramDB]:
    db_path = tmp_path / "rbac_test.db"
    db = TramDB(url=f"sqlite:///{db_path}", node_id="test-node")

    cfg = MagicMock(spec=AppConfig)
    cfg.api_key = api_key
    cfg.auth_users = auth_users

    app = FastAPI()
    app.state.config = cfg
    app.state.db = db

    app.include_router(auth_router.router)
    app.include_router(keys_router.router)
    app.include_router(audit_router.router)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/pipelines")
    async def list_pipelines():
        return [{"name": "prod-1"}, {"name": "staging-1"}]

    @app.post("/api/pipelines", status_code=201)
    async def create_pipeline():
        return {"created": True}

    @app.get("/api/pipelines/{name}")
    async def get_pipeline(name: str):
        return {"name": name}

    @app.put("/api/pipelines/{name}")
    async def update_pipeline(name: str):
        return {"name": name, "updated": True}

    @app.delete("/api/pipelines/{name}")
    async def delete_pipeline(name: str):
        return {"name": name, "deleted": True}

    @app.post("/api/pipelines/{name}/start")
    async def start_pipeline(name: str):
        return {"name": name, "action": "start"}

    @app.post("/api/pipelines/{name}/stop")
    async def stop_pipeline(name: str):
        return {"name": name, "action": "stop"}

    @app.post("/api/pipelines/{name}/run")
    async def run_pipeline(name: str):
        return {"name": name, "action": "run"}

    @app.post("/api/pipelines/dry-run")
    async def dry_run():
        return {"ok": True}

    @app.post("/api/pipelines/reload")
    async def reload_pipelines():
        return {"reloaded": True}

    @app.get("/api/runs")
    async def list_runs():
        return []

    @app.get("/api/stats")
    async def get_stats():
        return {"runs": 0}

    @app.get("/api/dlq")
    async def list_dlq():
        return {"items": [], "count": 0}

    @app.post("/api/dlq/{envelope_id}/replay")
    async def replay_dlq(envelope_id: str):
        return {"replayed": True, "id": envelope_id}

    @app.delete("/api/dlq/{envelope_id}")
    async def delete_dlq(envelope_id: str):
        return {"deleted": True, "id": envelope_id}

    @app.post("/api/daemon/stop")
    async def stop_daemon():
        return {"stopping": True}

    @app.post("/api/ai/config")
    async def save_ai_config():
        return {"saved": True}

    @app.patch("/api/pipelines/{name}/alerts/{idx}")
    async def patch_alert(name: str, idx: int):
        return {"name": name, "idx": idx}

    app.add_middleware(APIKeyMiddleware)
    return app, db


def _seed_key(
    db: TramDB,
    name: str,
    role: str,
    allowed_pipelines: list[str] | None = None,
    expires_at: str | None = None,
) -> str:
    raw = f"tram_test_{name}_{role}"
    db.create_api_key(
        name=name,
        key_hash=hash_api_key(raw),
        key_prefix=raw[:12],
        role=role,
        allowed_pipelines=allowed_pipelines,
        created_by="seed",
        expires_at=expires_at,
    )
    return raw


class TestAuthHelpers:
    def test_role_hierarchy(self):
        assert role_allows(ROLE_ADMIN, ROLE_VIEWER)
        assert role_allows(ROLE_ADMIN, ROLE_OPERATOR)
        assert role_allows(ROLE_ADMIN, ROLE_ADMIN)
        assert role_allows(ROLE_OPERATOR, ROLE_VIEWER)
        assert role_allows(ROLE_OPERATOR, ROLE_OPERATOR)
        assert not role_allows(ROLE_OPERATOR, ROLE_ADMIN)
        assert role_allows(ROLE_VIEWER, ROLE_VIEWER)
        assert not role_allows(ROLE_VIEWER, ROLE_OPERATOR)
        assert not role_allows(ROLE_VIEWER, ROLE_ADMIN)

    def test_pipeline_allowed_globs(self):
        assert pipeline_allowed("anything", None)
        assert not pipeline_allowed("anything", [])
        assert pipeline_allowed("prod-billing", ["prod-*", "shared"])
        assert pipeline_allowed("shared", ["prod-*", "shared"])
        assert not pipeline_allowed("staging-billing", ["prod-*", "shared"])

    def test_required_role_mapping(self):
        assert required_role_for_request("GET", "/api/pipelines") == ROLE_VIEWER
        assert required_role_for_request("GET", "/api/keys") == ROLE_ADMIN
        assert required_role_for_request("GET", "/api/audit") == ROLE_ADMIN
        assert required_role_for_request("POST", "/api/pipelines/p1/start") == ROLE_OPERATOR
        assert required_role_for_request("POST", "/api/pipelines/dry-run") == ROLE_OPERATOR
        assert required_role_for_request("POST", "/api/dlq/e1.json/replay") == ROLE_OPERATOR
        assert required_role_for_request("POST", "/api/pipelines") == ROLE_ADMIN
        assert required_role_for_request("DELETE", "/api/pipelines/p1") == ROLE_ADMIN
        assert required_role_for_request("POST", "/api/daemon/stop") == ROLE_ADMIN

    def test_extract_pipeline_scope_target(self):
        assert extract_pipeline_scope_target("GET", "/api/pipelines/prod-1") == "prod-1"
        assert extract_pipeline_scope_target("POST", "/api/pipelines/prod-1/start") == "prod-1"
        assert extract_pipeline_scope_target("POST", "/api/pipelines/dry-run") is None
        assert extract_pipeline_scope_target("POST", "/api/pipelines/reload") is None
        assert extract_pipeline_scope_target("GET", "/api/runs", {"pipeline": "prod-1"}) == "prod-1"

    def test_infer_audit_resource(self):
        assert infer_audit_resource("/api/pipelines/p1/start") == ("pipelines", "p1")
        assert infer_audit_resource("/api/keys/k1") == ("keys", "k1")
        assert infer_audit_resource("/api/pipelines/reload") == ("pipelines", None)

    def test_token_claims_roundtrip(self):
        tok = create_token("alice", role=ROLE_OPERATOR, allowed_pipelines=["prod-*"])
        claims = verify_token_claims(tok)
        assert claims is not None
        assert claims["username"] == "alice"
        assert claims["role"] == ROLE_OPERATOR
        assert claims["allowed_pipelines"] == ["prod-*"]


class TestRBACMatrix:
    @pytest.mark.parametrize(
        ("method", "path", "viewer_code", "operator_code", "admin_code"),
        [
            ("GET", "/api/pipelines", 200, 200, 200),
            ("GET", "/api/pipelines/prod-1", 200, 200, 200),
            ("GET", "/api/runs", 200, 200, 200),
            ("GET", "/api/stats", 200, 200, 200),
            ("GET", "/api/dlq", 200, 200, 200),
            ("POST", "/api/pipelines/prod-1/start", 403, 200, 200),
            ("POST", "/api/pipelines/prod-1/stop", 403, 200, 200),
            ("POST", "/api/pipelines/prod-1/run", 403, 200, 200),
            ("POST", "/api/pipelines/dry-run", 403, 200, 200),
            ("POST", "/api/dlq/env1.json/replay", 403, 200, 200),
            ("POST", "/api/pipelines", 403, 403, 201),
            ("PUT", "/api/pipelines/prod-1", 403, 403, 200),
            ("DELETE", "/api/pipelines/prod-1", 403, 403, 200),
            ("POST", "/api/pipelines/reload", 403, 403, 200),
            ("POST", "/api/daemon/stop", 403, 403, 200),
            ("POST", "/api/ai/config", 403, 403, 200),
            ("DELETE", "/api/dlq/env1.json", 403, 403, 200),
            ("GET", "/api/keys", 403, 403, 200),
            ("GET", "/api/audit", 403, 403, 200),
        ],
    )
    def test_role_matrix(self, tmp_path, method, path, viewer_code, operator_code, admin_code):
        app, db = _build_test_app(tmp_path)
        viewer_key = _seed_key(db, "v1", ROLE_VIEWER)
        operator_key = _seed_key(db, "o1", ROLE_OPERATOR)
        admin_key = _seed_key(db, "a1", ROLE_ADMIN)
        client = TestClient(app)

        assert client.request(method, path, headers={"X-API-Key": viewer_key}).status_code == viewer_code
        assert client.request(method, path, headers={"X-API-Key": operator_key}).status_code == operator_code
        assert client.request(method, path, headers={"X-API-Key": admin_key}).status_code == admin_code
        db.close()

    def test_legacy_single_api_key_has_admin_access(self, tmp_path):
        app, db = _build_test_app(tmp_path, api_key="legacy-master-secret")
        client = TestClient(app)

        r = client.post("/api/daemon/stop", headers={"X-API-Key": "legacy-master-secret"})
        assert r.status_code == 200
        r2 = client.get("/api/audit", headers={"X-API-Key": "legacy-master-secret"})
        assert r2.status_code == 200
        db.close()

    def test_no_auth_dev_mode_remains_open(self, tmp_path):
        app, db = _build_test_app(tmp_path)
        client = TestClient(app)
        assert client.get("/api/pipelines").status_code == 200
        assert client.post("/api/pipelines").status_code == 201
        db.close()

    def test_bearer_token_rbac_enforcement(self, tmp_path):
        app, db = _build_test_app(tmp_path, auth_users="alice:secret")
        client = TestClient(app)
        viewer_tok = create_token("alice", role=ROLE_VIEWER)
        op_tok = create_token("alice", role=ROLE_OPERATOR)

        assert client.get("/api/pipelines", headers={"Authorization": f"Bearer {viewer_tok}"}).status_code == 200
        assert client.post("/api/pipelines/p1/start", headers={"Authorization": f"Bearer {viewer_tok}"}).status_code == 403
        assert client.post("/api/pipelines/p1/start", headers={"Authorization": f"Bearer {op_tok}"}).status_code == 200
        assert client.post("/api/daemon/stop", headers={"Authorization": f"Bearer {op_tok}"}).status_code == 403
        db.close()


class TestPipelineKeyScoping:
    def test_allowed_pipelines_exact_and_glob(self, tmp_path):
        app, db = _build_test_app(tmp_path)
        scoped_key = _seed_key(db, "scoped-op", ROLE_OPERATOR, allowed_pipelines=["prod-*", "billing"])
        client = TestClient(app)

        # Allowed
        assert client.get("/api/pipelines/prod-1", headers={"X-API-Key": scoped_key}).status_code == 200
        assert client.post("/api/pipelines/prod-1/start", headers={"X-API-Key": scoped_key}).status_code == 200
        assert client.post("/api/pipelines/billing/run", headers={"X-API-Key": scoped_key}).status_code == 200
        assert client.get("/api/runs?pipeline=prod-1", headers={"X-API-Key": scoped_key}).status_code == 200

        # Denied (out of scope)
        r = client.get("/api/pipelines/staging-1", headers={"X-API-Key": scoped_key})
        assert r.status_code == 403
        assert "staging-1" in r.json()["detail"]

        assert client.post("/api/pipelines/staging-1/start", headers={"X-API-Key": scoped_key}).status_code == 403
        assert client.get("/api/runs?pipeline=staging-1", headers={"X-API-Key": scoped_key}).status_code == 403
        assert client.get("/api/dlq?pipeline=staging-1", headers={"X-API-Key": scoped_key}).status_code == 403
        db.close()


class TestKeysLifecycle:
    def test_create_list_upload_revoke_and_expiry(self, tmp_path):
        app, db = _build_test_app(tmp_path, api_key="master-admin-key")
        client = TestClient(app)
        admin_hdr = {"X-API-Key": "master-admin-key"}

        # Create
        res = client.post(
            "/api/keys",
            headers=admin_hdr,
            json={"name": "ci-op", "role": "operator", "allowed_pipelines": ["prod-*"], "expires_in_days": 30},
        )
        assert res.status_code == 201
        created = res.json()
        raw_key = created["key"]
        assert raw_key.startswith("tram_")
        assert created["role"] == "operator"
        assert created["allowed_pipelines"] == ["prod-*"]

        # Duplicate active name rejected
        dup = client.post("/api/keys", headers=admin_hdr, json={"name": "ci-op", "role": "viewer"})
        assert dup.status_code == 409

        # List never exposes plaintext key or hash
        listed = client.get("/api/keys", headers=admin_hdr).json()
        assert listed["count"] == 1
        item = listed["keys"][0]
        assert item["name"] == "ci-op"
        assert "key" not in item
        assert "key_hash" not in item
        assert item["key_prefix"] == raw_key[:12]

        # Key works and updates last_used_at
        assert client.post("/api/pipelines/prod-1/start", headers={"X-API-Key": raw_key}).status_code == 200
        assert db.get_api_key("ci-op")["last_used_at"] is not None

        # Upload plaintext key
        up = client.post(
            "/api/keys/upload",
            headers=admin_hdr,
            json={"name": "ext-viewer", "key": "external-secret-key-123", "role": "viewer"},
        )
        assert up.status_code == 201
        assert "key" not in up.json()
        assert "key_hash" not in up.json()
        assert client.get("/api/pipelines", headers={"X-API-Key": "external-secret-key-123"}).status_code == 200

        # Upload pre-hashed key
        pre_hash = hash_api_key("prehashed-secret-xyz")
        up2 = client.post(
            "/api/keys/upload",
            headers=admin_hdr,
            json={"name": "hashed-key", "key_hash": pre_hash, "role": "viewer"},
        )
        assert up2.status_code == 201
        assert client.get("/api/pipelines", headers={"X-API-Key": "prehashed-secret-xyz"}).status_code == 200

        # Revoke immediately invalidates key
        rev = client.delete("/api/keys/ci-op", headers=admin_hdr)
        assert rev.status_code == 200
        assert client.post("/api/pipelines/prod-1/start", headers={"X-API-Key": raw_key}).status_code == 401
        assert client.delete("/api/keys/ci-op", headers=admin_hdr).status_code == 404

        # Expired key rejected
        past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        exp_key = _seed_key(db, "expired-1", ROLE_ADMIN, expires_at=past)
        assert client.get("/api/pipelines", headers={"X-API-Key": exp_key}).status_code == 401
        db.close()


class TestAuditLog:
    def test_mutating_endpoints_recorded_and_filterable(self, tmp_path):
        app, db = _build_test_app(tmp_path)
        admin_key = _seed_key(db, "admin1", ROLE_ADMIN)
        viewer_key = _seed_key(db, "viewer1", ROLE_VIEWER)
        client = TestClient(app)

        # GET should NOT create audit rows
        assert client.get("/api/pipelines", headers={"X-API-Key": viewer_key}).status_code == 200
        assert client.get("/api/audit", headers={"X-API-Key": admin_key}).json()["total"] == 0

        # Mutating calls (including 403 denied and PATCH) are audited
        assert client.post("/api/pipelines", headers={"X-API-Key": admin_key}).status_code == 201
        assert client.patch("/api/pipelines/p1/alerts/0?token=secret123", headers={"X-API-Key": admin_key}).status_code == 200
        assert client.delete("/api/pipelines/p1", headers={"X-API-Key": viewer_key}).status_code == 403

        logs = client.get("/api/audit", headers={"X-API-Key": admin_key}).json()
        assert logs["total"] == 3
        assert len(logs["items"]) == 3

        # Filter by actor
        viewer_logs = client.get("/api/audit?actor=key:viewer1", headers={"X-API-Key": admin_key}).json()
        assert viewer_logs["total"] == 1
        assert viewer_logs["items"][0]["status_code"] == 403
        assert viewer_logs["items"][0]["method"] == "DELETE"
        assert viewer_logs["items"][0]["resource_type"] == "pipelines"
        assert viewer_logs["items"][0]["resource_id"] == "p1"

        # Sensitive query params redacted
        patch_logs = client.get("/api/audit?method=PATCH", headers={"X-API-Key": admin_key}).json()
        assert patch_logs["total"] == 1
        assert patch_logs["items"][0]["summary"]["query"]["token"] == "***redacted***"

        # Pagination
        page1 = client.get("/api/audit?limit=2&offset=0", headers={"X-API-Key": admin_key}).json()
        page2 = client.get("/api/audit?limit=2&offset=2", headers={"X-API-Key": admin_key}).json()
        assert len(page1["items"]) == 2
        assert len(page2["items"]) == 1
        assert page1["total"] == 3
        db.close()
