"""Phase 6 security regression tests (Q2, Q10, Q11, Q16, Q17, Q18, Q19).

Covers:
- Q2: RBAC enforcement for ?reveal_secrets=true (ROLE_ADMIN only) + fail-closed YAML masking.
- Q10: Case-insensitive secret key redaction (is_secret_key / _is_secret_key / _redact_yaml).
- Q11: Bedrock model ID validation & URL percent-encoding against path traversal.
- Q16: Helm worker ServiceMonitor gating (.Values.manager.enabled, port: agent, values-template).
- Q17: Fail-closed DNS resolution + SNI-preserving IP pinning (PinnedIPTransport, _tcp_probe).
- Q18: Sanitized HTTP 502 error details in health.py, dlq.py, and ai.py.
- Q19: Input validation (400) for malformed JSON / non-dict bodies and MIB name validation.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import sys
import textwrap
import types
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.api.auth import (
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    AuthContext,
    required_role_for_request,
)
from tram.api.config_schema import is_secret_key
from tram.api.routers._net_checks import (
    PinnedIPTransport,
    SSRFBlockedError,
    forbidden_target_reason,
    forbidden_url_reason,
    resolve_and_pin_url,
    resolve_target_ips,
)
from tram.api.routers.ai import (
    _call_ai,
    _is_secret_key,
    _redact_yaml,
    _validate_bedrock_model,
)
from tram.api.routers.ai import router as ai_router
from tram.api.routers.connectors import _tcp_probe
from tram.api.routers.connectors import router as connectors_router
from tram.api.routers.dlq import router as dlq_router
from tram.api.routers.health import router as health_router
from tram.api.routers.pipelines import _mask_yaml_for_read
from tram.api.routers.pipelines import router as pipelines_router
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.pipeline.manager import PipelineState

_SECRET_YAML = textwrap.dedent("""\
    name: sec-pipe
    schedule:
      type: manual
    source:
      type: sftp
      host: sftp.example.com
      username: op
      password: super-secret-password-99
      remote_path: /in
    serializer_in:
      type: json
    sinks:
      - type: local
        path: /out
""")


def _make_mock_db(initial: dict[str, str] | None = None):
    store = dict(initial or {})
    db = MagicMock()
    db.get_setting.side_effect = lambda k: store.get(k)
    db.set_setting.side_effect = lambda k, v: store.__setitem__(k, v)
    db.delete_setting.side_effect = lambda k: store.pop(k, None)
    return db, store


def _make_pipeline_app_with_role(role: str | None, yaml_text: str = _SECRET_YAML) -> FastAPI:
    cfg = load_pipeline_from_yaml(_SECRET_YAML)
    state = PipelineState(cfg, yaml_text=yaml_text)
    controller = MagicMock()
    controller.get.return_value = state
    controller.get_version_yaml.return_value = yaml_text

    app = FastAPI()
    app.state.controller = controller
    app.state.db = None

    if role is not None:
        @app.middleware("http")
        async def _inject_auth(request, call_next):
            request.state.auth_context = AuthContext(
                actor=f"user:{role}",
                role=role,
                auth_type="bearer",
            )
            return await call_next(request)

    app.include_router(pipelines_router)
    return app


# ── Q2: RBAC for reveal_secrets & fail-closed YAML masking ─────────────────


class TestQ2RevealSecretsRBACAndFailClosed:
    @pytest.mark.parametrize("role", [ROLE_VIEWER, ROLE_OPERATOR])
    def test_get_pipeline_reveal_secrets_forbidden_for_non_admin(self, role):
        client = TestClient(_make_pipeline_app_with_role(role))
        resp = client.get("/api/pipelines/sec-pipe?reveal_secrets=true")
        assert resp.status_code == 403
        assert "super-secret-password-99" not in resp.text

    def test_get_pipeline_reveal_secrets_allowed_for_admin(self):
        client = TestClient(_make_pipeline_app_with_role(ROLE_ADMIN))
        resp = client.get("/api/pipelines/sec-pipe?reveal_secrets=true")
        assert resp.status_code == 200
        assert "super-secret-password-99" in resp.json()["yaml"]

    @pytest.mark.parametrize("role", [ROLE_VIEWER, ROLE_OPERATOR])
    def test_get_pipeline_default_masked_allowed_for_non_admin(self, role):
        client = TestClient(_make_pipeline_app_with_role(role))
        resp = client.get("/api/pipelines/sec-pipe")
        assert resp.status_code == 200
        assert "super-secret-password-99" not in resp.json()["yaml"]
        assert "***redacted***" in resp.json()["yaml"]

    @pytest.mark.parametrize("role", [ROLE_VIEWER, ROLE_OPERATOR])
    def test_get_version_yaml_reveal_secrets_forbidden_for_non_admin(self, role):
        client = TestClient(_make_pipeline_app_with_role(role))
        resp = client.get("/api/pipelines/sec-pipe/versions/1?reveal_secrets=true")
        assert resp.status_code == 403
        assert "super-secret-password-99" not in resp.text

    def test_get_version_yaml_reveal_secrets_allowed_for_admin(self):
        client = TestClient(_make_pipeline_app_with_role(ROLE_ADMIN))
        resp = client.get("/api/pipelines/sec-pipe/versions/1?reveal_secrets=true")
        assert resp.status_code == 200
        assert "super-secret-password-99" in resp.text

    def test_required_role_for_request_enforces_admin_for_reveal_secrets(self):
        assert required_role_for_request("GET", "/api/pipelines/foo", {"reveal_secrets": "true"}) == ROLE_ADMIN
        assert required_role_for_request("GET", "/api/pipelines/foo/versions/1", {"reveal_secrets": "1"}) == ROLE_ADMIN
        assert required_role_for_request("GET", "/api/pipelines/foo", {"reveal_secrets": "false"}) == ROLE_VIEWER
        assert required_role_for_request("GET", "/api/pipelines/foo") == ROLE_VIEWER

    def test_mask_yaml_for_read_fails_closed_on_malformed_yaml(self, caplog):
        malformed = "name: broken\npassword: LEAKED_RAW_SECRET\ninvalid: [\n"
        with caplog.at_level(logging.WARNING, logger="tram.api.routers.pipelines"):
            masked = _mask_yaml_for_read(malformed)
        assert "LEAKED_RAW_SECRET" not in masked
        assert "redacted" in masked.lower()
        assert "failing closed" in caplog.text

    def test_mask_yaml_for_read_fails_closed_on_non_mapping_yaml(self):
        non_mapping = "- secret_password_value\n- another_item\n"
        masked = _mask_yaml_for_read(non_mapping)
        assert "secret_password_value" not in masked
        assert "redacted" in masked.lower()


# ── Q10: Case-insensitive secret key redaction ─────────────────────────────


class TestQ10CaseInsensitiveSecretKeys:
    @pytest.mark.parametrize(
        "key",
        [
            "API_KEY",
            "Api_Key",
            "Password",
            "PASSWORD",
            "AccessToken",
            "ACCESS_TOKEN",
            "ClientSecret",
            "SASL_PASSWORD",
            "Auth_Key",
            "PRIVATE_KEY",
            "Community",
            "Connection_String",
        ],
    )
    def test_is_secret_key_matches_mixed_and_upper_case(self, key):
        assert is_secret_key(key) is True
        assert _is_secret_key(key) is True

    @pytest.mark.parametrize("key", ["host", "HOST", "port", "PORT", "username", "path"])
    def test_non_secret_keys_not_flagged(self, key):
        assert is_secret_key(key) is False
        assert _is_secret_key(key) is False

    def test_redact_yaml_masks_uppercase_and_mixed_case_secrets(self):
        raw = textwrap.dedent("""\
            name: case-test
            source:
              type: http
              HOST: api.example.com
              API_KEY: top-secret-key
              Password: mixed-case-password
              AccessToken: mixed-case-token
              HEADERS:
                Authorization: Bearer secret-header-val
            sinks:
              - type: kafka
                SASL_PASSWORD: kafka-secret-pw
        """)
        redacted = _redact_yaml(raw)
        assert "top-secret-key" not in redacted
        assert "mixed-case-password" not in redacted
        assert "mixed-case-token" not in redacted
        assert "secret-header-val" not in redacted
        assert "kafka-secret-pw" not in redacted
        assert "api.example.com" in redacted
        assert "***redacted***" in redacted


# ── Q11: Bedrock model ID validation & percent-encoding ────────────────────


class TestQ11BedrockModelValidation:
    @pytest.mark.parametrize(
        "bad_model",
        [
            "../etc/passwd",
            "model/../../other",
            "anthropic.claude?foo=bar",
            "anthropic.claude#frag",
            "anthropic.claude%2fother",
            "model with spaces",
            "..",
            "a..b",
            "model\\evil",
        ],
    )
    def test_validate_bedrock_model_rejects_traversal_and_special_chars(self, bad_model):
        with pytest.raises(ValueError, match='Invalid Bedrock model'):
            _validate_bedrock_model(bad_model)

    @pytest.mark.parametrize(
        "good_model",
        [
            "anthropic.claude-3-5-sonnet-20241022-v2:0",
            "us.anthropic.claude-sonnet-4-6",
            "arn:aws:bedrock:us-east-1::foundation-model",
            "meta.llama3-70b-instruct-v1:0",
        ],
    )
    def test_validate_bedrock_model_accepts_valid_ids(self, good_model):
        assert _validate_bedrock_model(good_model) == good_model

    def test_ai_save_config_rejects_invalid_bedrock_model_with_400(self):
        db, store = _make_mock_db({})
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router)
        client = TestClient(app)

        resp = client.post(
            "/api/ai/config",
            json={"provider": "bedrock", "model": "../../admin/secret"},
        )
        assert resp.status_code == 400
        assert "Bedrock model" in resp.json()["detail"]
        assert store == {}

    def test_ai_save_config_accepts_valid_bedrock_model(self):
        db, store = _make_mock_db({})
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router)
        client = TestClient(app)

        model_id = "anthropic.claude-3-5-sonnet-20241022-v2:0"
        resp = client.post(
            "/api/ai/config",
            json={"provider": "bedrock", "model": model_id},
        )
        assert resp.status_code == 200
        assert store["ai.model"] == model_id

    def test_call_ai_bedrock_rejects_traversal_model_before_network(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )
        with patch("urllib.request.urlopen") as mock_open:
            with pytest.raises(RuntimeError, match="Invalid Bedrock model"):
                _call_ai(
                    "sys",
                    "usr",
                    64,
                    {
                        "provider": "bedrock",
                        "api_key": "k",
                        "model": "../evil/path",
                        "base_url": "https://bedrock-proxy.example.com",
                    },
                )
        mock_open.assert_not_called()

    def test_call_ai_bedrock_encodes_valid_model_in_request_url(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )
        captured_urls = []
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"content": [{"text": "ok"}]}).encode()
        mock_resp.__enter__ = lambda s: s
        mock_resp.__exit__ = MagicMock(return_value=False)

        def _fake_urlopen(req, timeout=None):
            captured_urls.append(req.full_url)
            return mock_resp

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = _call_ai(
                "sys",
                "usr",
                64,
                {
                    "provider": "bedrock",
                    "api_key": "k",
                    "model": "anthropic.claude-3-5-sonnet-20241022-v2:0",
                    "base_url": "https://bedrock-proxy.example.com",
                },
            )
        assert res.text == "ok"
        assert captured_urls == [
            "https://bedrock-proxy.example.com/model/anthropic.claude-3-5-sonnet-20241022-v2:0/invoke"
        ]


# ── Q16: Helm worker ServiceMonitor & values-template ──────────────────────


class TestQ16HelmServiceMonitor:
    def test_values_template_and_values_yaml_define_worker_servicemonitor_false(self):
        for rel in ("helm/values-template.yaml", "helm/values.yaml"):
            parsed = yaml.safe_load(Path(rel).read_text(encoding="utf-8"))
            assert "serviceMonitor" in parsed
            assert "worker" in parsed["serviceMonitor"]
            assert parsed["serviceMonitor"]["worker"]["enabled"] is False

    def test_servicemonitor_template_gates_on_manager_enabled_and_scrapes_agent_port(self):
        sm_text = Path("helm/templates/servicemonitor.yaml").read_text(encoding="utf-8")
        headless_text = Path("helm/templates/worker-headless-service.yaml").read_text(encoding="utf-8")

        # Must not reference nonexistent .Values.mode
        assert ".Values.mode" not in sm_text
        # Must gate nil-safely on .Values.serviceMonitor.worker and .Values.manager.enabled
        assert ".Values.serviceMonitor.worker" in sm_text
        assert ".Values.serviceMonitor.worker.enabled" in sm_text
        assert ".Values.manager.enabled" in sm_text
        # Worker ServiceMonitor must scrape port: agent matching worker-headless-service.yaml
        assert "port: agent" in sm_text
        assert "name: agent" in headless_text
        assert "port: worker" not in sm_text


# ── Q17: Fail-closed DNS & SNI-preserving IP pinning ───────────────────────


class TestQ17SSRFFailClosedAndIPPinning:
    def test_dns_gaierror_fails_closed_by_default(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            MagicMock(side_effect=socket.gaierror("NXDOMAIN")),
        )
        reason = forbidden_target_reason("unresolvable.invalid")
        assert isinstance(reason, str)
        assert "could not be resolved" in reason

        url_reason = forbidden_url_reason("https://unresolvable.invalid/hook")
        assert isinstance(url_reason, str)
        assert "could not be resolved" in url_reason

    def test_dns_oserror_fails_closed_by_default(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            MagicMock(side_effect=OSError("resolver unreachable")),
        )
        reason = forbidden_target_reason("broken-dns.invalid")
        assert isinstance(reason, str)
        assert "could not be resolved" in reason

    def test_dns_failure_allowed_when_private_targets_enabled(self, monkeypatch):
        monkeypatch.setenv("TRAM_ALLOW_PRIVATE_TARGETS", "true")
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            MagicMock(side_effect=socket.gaierror("NXDOMAIN")),
        )
        assert forbidden_target_reason("internal.corp") is None
        assert forbidden_url_reason("https://internal.corp/api") is None

    def test_mixed_public_and_private_dns_rejected(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0)),
            ],
        )
        reason = forbidden_target_reason("dual-homed.example.com")
        assert reason is not None
        ips, err = resolve_target_ips("dual-homed.example.com")
        assert ips == []
        assert err is not None

    def test_resolve_and_pin_url_ipv4_and_ipv6(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ]
            if host == "v4.example.com"
            else [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1::1", 0, 0, 0))],
        )
        pinned4, hdrs4, sni4 = resolve_and_pin_url("https://v4.example.com:8443/v1/chat?a=1")
        assert pinned4 == "https://93.184.216.34:8443/v1/chat?a=1"
        assert hdrs4 == {"Host": "v4.example.com:8443"}
        assert sni4 == "v4.example.com"

        pinned6, hdrs6, sni6 = resolve_and_pin_url("https://v6.example.com/hook")
        assert pinned6 == "https://[2606:2800:220:1::1]/hook"
        assert hdrs6 == {"Host": "v6.example.com"}
        assert sni6 == "v6.example.com"

    def test_pinned_ip_transport_preserves_host_and_sni_for_https(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ],
        )
        captured: list[httpx.Request] = []

        def _fake_super_handle(self, req: httpx.Request) -> httpx.Response:
            captured.append(req)
            return httpx.Response(200, request=req)

        transport = PinnedIPTransport()
        with patch.object(httpx.HTTPTransport, "handle_request", _fake_super_handle):
            req = httpx.Request("POST", "https://hooks.example.com/v1/alert")
            resp = transport.handle_request(req)

        assert resp.status_code == 200
        assert len(captured) == 1
        sent = captured[0]
        assert sent.url.host == "93.184.216.34"
        assert sent.headers["Host"] == "hooks.example.com"
        assert sent.extensions.get("sni_hostname") == "hooks.example.com"

    def test_pinned_ip_transport_blocks_dns_rebinding_to_private_ip(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))
            ],
        )
        transport = PinnedIPTransport()
        req = httpx.Request("GET", "https://rebind.example.com/secret")
        with pytest.raises(SSRFBlockedError):
            transport.handle_request(req)

    def test_tcp_probe_connects_to_pinned_ip(self, monkeypatch):
        monkeypatch.delenv("TRAM_ALLOW_PRIVATE_TARGETS", raising=False)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
            ],
        )
        connected_addrs = []
        mock_sock = MagicMock()
        mock_sock.__enter__ = lambda s: s
        mock_sock.__exit__ = MagicMock(return_value=False)

        def _fake_create_conn(addr, timeout=None):
            connected_addrs.append(addr)
            return mock_sock

        with patch("socket.create_connection", side_effect=_fake_create_conn):
            res = _tcp_probe("broker.example.com", 9092)
        assert res["ok"] is True
        assert connected_addrs == [("93.184.216.34", 9092)]


# ── Q18: Sanitized HTTP 502 error responses ────────────────────────────────


class TestQ18Sanitized502Responses:
    def test_health_drain_and_resume_sanitize_502_detail(self, caplog):
        pool = MagicMock()
        pool.drain_worker.side_effect = RuntimeError("internal-token-xyz host=10.0.0.5:9090 refused")
        pool.resume_worker.side_effect = RuntimeError("db-secret-abc traceback line 42")

        app = FastAPI()
        app.state.worker_pool = pool
        app.include_router(health_router)
        client = TestClient(app)

        with caplog.at_level(logging.WARNING, logger="tram.api.routers.health"):
            r_drain = client.post("/api/cluster/nodes/drain", json={"worker_url": "http://worker-1:8080"})
            r_resume = client.post("/api/cluster/nodes/resume", json={"worker_url": "http://worker-1:8080"})

        assert r_drain.status_code == 502
        assert "internal-token-xyz" not in r_drain.json()["detail"]
        assert "10.0.0.5" not in r_drain.json()["detail"]

        assert r_resume.status_code == 502
        assert "db-secret-abc" not in r_resume.json()["detail"]
        assert "Worker drain failed" in caplog.text
        assert "Worker resume failed" in caplog.text

    def test_dlq_replay_sanitizes_502_detail(self, tmp_path, monkeypatch):
        from tram.api.routers import dlq as dlq_mod

        env_file = tmp_path / "env1.json"
        env_file.write_text(json.dumps({"_pipeline": "p1", "record": {"k": "v"}}), encoding="utf-8")
        monkeypatch.setattr(dlq_mod, "_resolve_spool_dir", lambda: tmp_path)

        state = MagicMock()
        state.config = MagicMock(dlq=MagicMock(type="local"))
        controller = MagicMock()
        controller.get.return_value = state

        mock_sink = MagicMock()
        mock_sink.write.side_effect = RuntimeError(
            "secret-broker-creds://user:pw@10.0.0.8:9092 failed"
        )

        app = FastAPI()
        app.state.controller = controller
        app.include_router(dlq_router)
        client = TestClient(app)

        with patch.object(dlq_mod.PipelineExecutor, "_build_dlq_sink", return_value=mock_sink):
            resp = client.post("/api/dlq/env1.json/replay")

        assert resp.status_code == 502
        assert "secret-broker-creds" not in resp.json()["detail"]
        assert "10.0.0.8" not in resp.json()["detail"]

    def test_ai_test_and_suggest_sanitize_502_detail(self, monkeypatch):
        monkeypatch.setenv("TRAM_AI_API_KEY", "sk-test")
        app = FastAPI()
        app.include_router(ai_router)
        client = TestClient(app)

        secret_err = RuntimeError("upstream secret-bearer-token-999 at https://10.0.0.2/internal")
        with patch("tram.api.routers.ai._call_ai", side_effect=secret_err):
            r_test = client.post("/api/ai/test")
            r_suggest = client.post(
                "/api/ai/suggest",
                json={"mode": "explain", "yaml": _SECRET_YAML},
            )

        assert r_test.status_code == 502
        assert "secret-bearer-token-999" not in r_test.json()["detail"]
        assert "10.0.0.2" not in r_test.json()["detail"]

        assert r_suggest.status_code == 502
        assert "secret-bearer-token-999" not in r_suggest.json()["detail"]
        assert "10.0.0.2" not in r_suggest.json()["detail"]

    def test_bedrock_http_error_does_not_leak_upstream_body_in_runtime_error(self, monkeypatch):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )
        exc = urllib.error.HTTPError("https://bedrock-proxy.example.com/secret", 500, "Err", {}, None)
        exc.read = lambda: b"INTERNAL_AWS_ACCOUNT_123456789012"
        with patch("urllib.request.urlopen", side_effect=exc):
            with pytest.raises(RuntimeError) as exc_info:
                _call_ai(
                    "sys",
                    "usr",
                    64,
                    {
                        "provider": "bedrock",
                        "api_key": "k",
                        "model": "anthropic.claude-3-5-sonnet-20241022-v2:0",
                        "base_url": "https://bedrock-proxy.example.com",
                    },
                )
        assert "INTERNAL_AWS_ACCOUNT_123456789012" not in str(exc_info.value)


# ── Q19: Input validation (malformed JSON / UTF-8 / non-dict / MIB name) ───


class TestQ19InputValidation:
    def test_connectors_test_rejects_malformed_json_and_non_dict_with_400(self):
        app = FastAPI()
        app.include_router(connectors_router)
        client = TestClient(app)

        r_bad_json = client.post(
            "/api/connectors/test",
            content=b"{not-json",
            headers={"Content-Type": "application/json"},
        )
        assert r_bad_json.status_code == 400

        r_list = client.post("/api/connectors/test", json=["not", "a", "dict"])
        assert r_list.status_code == 400

    def test_connectors_test_pipeline_rejects_malformed_json_and_invalid_utf8_with_400(self):
        app = FastAPI()
        app.include_router(connectors_router)
        client = TestClient(app)

        r_bad_json = client.post(
            "/api/connectors/test-pipeline",
            content=b"{broken",
            headers={"Content-Type": "application/json"},
        )
        assert r_bad_json.status_code == 400

        r_list = client.post("/api/connectors/test-pipeline", json=["not-a-dict"])
        assert r_list.status_code == 400

        r_bad_utf8 = client.post(
            "/api/connectors/test-pipeline",
            content=b"\xff\xfe\xfd",
            headers={"Content-Type": "text/yaml"},
        )
        assert r_bad_utf8.status_code == 400

    def test_health_drain_and_resume_reject_malformed_json_and_non_dict_with_400(self):
        pool = MagicMock()
        app = FastAPI()
        app.state.worker_pool = pool
        app.include_router(health_router)
        client = TestClient(app)

        for path in ("/api/cluster/nodes/drain", "/api/cluster/nodes/resume"):
            r_bad = client.post(
                path,
                content=b"{malformed",
                headers={"Content-Type": "application/json"},
            )
            assert r_bad.status_code == 400

            r_list = client.post(path, json=["not-an-object"])
            assert r_list.status_code == 400

    def test_mibs_get_mib_source_validates_mib_name_and_handles_oserror(self, tmp_path):
        # tram.core.mib_compiler uses PEP 695 syntax (Python 3.12+); stub only on Python <3.12
        # so the real tram.api.routers.mibs.get_mib_source handler is exercised on all Python 3.11+ runners.
        mib_name_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

        def _validate_mib_name(name: str) -> str:
            if not isinstance(name, str) or not mib_name_re.fullmatch(name) or ".." in name:
                raise ValueError(f"Invalid MIB name: {name!r}")
            return name

        injected_stub = False
        if sys.version_info < (3, 12) and "tram.core.mib_compiler" not in sys.modules:
            stub = types.ModuleType("tram.core.mib_compiler")
            stub.SUPPORTED_MIB_SOURCE_FILE_HINT = ".mib"
            stub.MibCompileFailure = RuntimeError
            stub.MibSupportUnavailable = RuntimeError
            stub.available_compiled_mibs = lambda *a, **kw: []
            stub.available_source_mibs = lambda *a, **kw: []
            stub.bundled_mib_source_dirs = lambda *a, **kw: []
            stub.compile_mibs = lambda *a, **kw: None
            stub.compile_mibs_async = lambda *a, **kw: None
            stub.delete_mib_artifacts = lambda *a, **kw: None
            stub.is_mib_bundle_json = lambda *a, **kw: False
            stub.is_supported_mib_source_filename = lambda *a, **kw: True
            stub.list_mib_source_files = lambda *a, **kw: []
            stub.mib_candidates = lambda name: [name]
            stub.mib_source_dir = lambda *a, **kw: tmp_path
            stub.mib_source_module_name = lambda *a, **kw: "TEST-MIB"
            stub.persist_mib_source = lambda *a, **kw: None
            stub.validate_mib_name = _validate_mib_name
            sys.modules["tram.core.mib_compiler"] = stub
            injected_stub = True

        try:
            import tram.api.routers.mibs as mibs_mod

            app = FastAPI()
            app.include_router(mibs_mod.router)
            client = TestClient(app)

            # Invalid / traversal MIB name -> 400
            r_bad = client.get("/api/mibs/..evil/source")
            assert r_bad.status_code == 400

            # OSError while reading source file -> 404 (not 500)
            unreadable = tmp_path / "BROKEN-MIB.mib"
            unreadable.write_text("BROKEN-MIB DEFINITIONS ::= BEGIN END\n", encoding="utf-8")
            entries = {mibs_mod._mib_key("BROKEN-MIB"): {"path": unreadable}}
            with patch.object(mibs_mod, "_scan_source_entries", return_value=entries):
                with patch.object(Path, "read_text", side_effect=OSError("permission denied")):
                    r_oserr = client.get("/api/mibs/BROKEN-MIB/source")
            assert r_oserr.status_code == 404
        finally:
            if injected_stub:
                sys.modules.pop("tram.api.routers.mibs", None)
                sys.modules.pop("tram.core.mib_compiler", None)
