"""Unit tests for Wave 0 PR 0.3 — Critical Security & Secret-Protection Hotfixes."""

from __future__ import annotations

import logging
import socket
import textwrap
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tram.alerts.evaluator import AlertEvaluator
from tram.api.auth import create_token
from tram.api.config_schema import SECRET_NAME_TOKENS
from tram.api.middleware import APIKeyMiddleware
from tram.api.routers._net_checks import forbidden_target_reason, forbidden_url_reason
from tram.api.routers.ai import (
    _AiResult,
    _base_url_problem,
    _redact_yaml,
    _restore_redacted_secrets,
)
from tram.api.routers.ai import (
    router as ai_router,
)
from tram.api.routers.connectors import _iter_target_hosts
from tram.api.routers.connectors import router as connectors_router
from tram.api.routers.pipelines import router as pipelines_router
from tram.api.routers.webhooks import router as webhooks_router
from tram.core.config import AppConfig
from tram.core.context import RunResult, RunStatus
from tram.core.exceptions import ConfigError
from tram.models.pipeline import AlertRuleConfig
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.pipeline.manager import PipelineState

# ── 1. Pipeline loader: env-var exfiltration & YAML injection ────────────────


_BASE_SFTP_YAML = textwrap.dedent("""\
    name: sec-test
    schedule:
      type: manual
    source:
      type: sftp
      host: {host}
      port: {port}
      username: user
      password: {password}
      remote_path: /in
    serializer_in:
      type: json
    sinks:
      - type: local
        path: /out
""")


class TestLoaderSecurity:
    def test_yaml_structural_injection_via_env_var_blocked(self, monkeypatch):
        """An env var containing YAML newlines/keys stays a string leaf, never new structure."""
        monkeypatch.setenv("TRAM_PIPE_HOST", "sftp.example.com\n  injected_key: evil")
        yaml_text = _BASE_SFTP_YAML.format(host="${TRAM_PIPE_HOST}", port="22", password="pw")
        cfg = load_pipeline_from_yaml(yaml_text)
        assert cfg.source.host == "sftp.example.com\n  injected_key: evil"
        assert not hasattr(cfg.source, "injected_key")

    def test_comments_not_expanded(self):
        """${TRAM_API_KEY} or missing vars inside YAML comments are never expanded."""
        yaml_text = (
            "# Comment mentioning ${TRAM_API_KEY} and ${TOTALLY_MISSING_VAR}\n"
            + _BASE_SFTP_YAML.format(host="sftp.example.com", port="22", password="pw")
        )
        cfg = load_pipeline_from_yaml(yaml_text)
        assert cfg.name == "sec-test"

    def test_non_mapping_top_level_raises_config_error(self):
        with pytest.raises(ConfigError, match="mapping at the top level"):
            load_pipeline_from_yaml("- item1\n- item2\n")

    @pytest.mark.parametrize(
        "var_name",
        [
            "TRAM_API_KEY",
            "TRAM_AUTH_SECRET",
            "TRAM_AUTH_USERS",
            "TRAM_DB_URL",
            "TRAM_INTERNAL_TOKEN",
            "TRAM_AI_API_KEY",
            "TRAM_AUTH_EXTRA",
            "TRAM_INTERNAL_CUSTOM",
        ],
    )
    def test_server_internal_env_vars_blocked(self, monkeypatch, var_name):
        monkeypatch.setenv(var_name, "super-secret-value")
        yaml_text = _BASE_SFTP_YAML.format(
            host=f"${{{var_name}}}", port="22", password="pw"
        )
        with pytest.raises(ConfigError, match="not allowed"):
            load_pipeline_from_yaml(yaml_text)

    @pytest.mark.parametrize(
        "var_name",
        ["APP_SECRET_TOKEN", "EXTERNAL_API_KEY", "DB_PASSWORD_PROD"],
    )
    def test_generic_secret_env_vars_blocked_when_set(self, monkeypatch, var_name):
        monkeypatch.setenv(var_name, "live-secret-12345")
        yaml_text = _BASE_SFTP_YAML.format(
            host="sftp.example.com", port="22", password=f"${{{var_name}}}"
        )
        with pytest.raises(ConfigError, match="not allowed"):
            load_pipeline_from_yaml(yaml_text)

    def test_tram_pipe_prefix_and_allowlist_permitted(self, monkeypatch):
        monkeypatch.setenv("TRAM_PIPE_PASSWORD", "pipe-pw-ok")
        monkeypatch.setenv("CUSTOM_API_KEY", "allowed-host.example.com")
        monkeypatch.setenv("TRAM_ENV_ALLOWLIST", "CUSTOM_API_KEY")
        yaml_text = _BASE_SFTP_YAML.format(
            host="${CUSTOM_API_KEY}", port="22", password="${TRAM_PIPE_PASSWORD}"
        )
        cfg = load_pipeline_from_yaml(yaml_text)
        assert cfg.source.host == "allowed-host.example.com"
        assert cfg.source.password == "pipe-pw-ok"

    def test_expanded_env_value_redacted_from_validation_error(self, monkeypatch):
        secret_val = "TOP_SECRET_LEAK_TOKEN_98765"
        monkeypatch.setenv("TRAM_PIPE_BAD_PORT", secret_val)
        yaml_text = _BASE_SFTP_YAML.format(
            host="sftp.example.com", port="${TRAM_PIPE_BAD_PORT}", password="pw"
        )
        with pytest.raises(ConfigError) as exc_info:
            load_pipeline_from_yaml(yaml_text)
        assert secret_val not in str(exc_info.value)
        assert "***redacted***" in str(exc_info.value)


# ── 2. Middleware: DB-only auth bypass & internal auth default ───────────────


def _make_auth_app(*, config: AppConfig | None = None, db=None) -> FastAPI:
    app = FastAPI()
    if config is not None:
        app.state.config = config
    if db is not None:
        app.state.db = db
    app.add_middleware(APIKeyMiddleware)

    @app.get("/api/data")
    async def data():
        return {"ok": True}

    @app.get("/api/internal/ping")
    async def internal_ping():
        return {"internal": True}

    @app.get("/metrics")
    async def metrics():
        return {"metrics": True}

    return app


class TestMiddlewareSecurity:
    def test_db_only_auth_blocks_unauthenticated_and_accepts_bearer(self, monkeypatch):
        monkeypatch.delenv("TRAM_API_KEY", raising=False)
        monkeypatch.delenv("TRAM_AUTH_USERS", raising=False)
        monkeypatch.delenv("TRAM_INTERNAL_AUTH_MODE", raising=False)

        db = MagicMock()
        db.has_password_users.return_value = True
        cfg = replace(AppConfig.from_env(), api_key="", auth_users="")
        app = _make_auth_app(config=cfg, db=db)
        client = TestClient(app)

        assert client.get("/api/data").status_code == 401
        assert client.get("/api/internal/ping").status_code == 401
        assert client.get("/metrics").status_code == 200

        token = create_token("alice")
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/data", headers=headers).status_code == 200
        assert client.get("/api/internal/ping", headers=headers).status_code == 200

    def test_internal_auth_defaults_to_enforce_when_api_key_set(self, monkeypatch):
        monkeypatch.setenv("TRAM_API_KEY", "machine-key-123")
        monkeypatch.delenv("TRAM_AUTH_USERS", raising=False)
        monkeypatch.delenv("TRAM_INTERNAL_AUTH_MODE", raising=False)

        app = _make_auth_app()
        client = TestClient(app)
        assert client.get("/api/internal/ping").status_code == 401
        assert client.get("/api/internal/ping", headers={"X-API-Key": "machine-key-123"}).status_code == 200

    def test_internal_auth_honors_explicit_warn_mode(self, monkeypatch):
        monkeypatch.setenv("TRAM_API_KEY", "machine-key-123")
        monkeypatch.setenv("TRAM_INTERNAL_AUTH_MODE", "warn")

        app = _make_auth_app()
        client = TestClient(app)
        assert client.get("/api/internal/ping").status_code == 200

    def test_app_state_config_overrides_empty_env(self, monkeypatch):
        monkeypatch.delenv("TRAM_API_KEY", raising=False)
        monkeypatch.delenv("TRAM_AUTH_USERS", raising=False)
        monkeypatch.delenv("TRAM_INTERNAL_AUTH_MODE", raising=False)

        cfg = replace(AppConfig.from_env(), api_key="state-key", auth_users="")
        app = _make_auth_app(config=cfg)
        client = TestClient(app)
        assert client.get("/api/data").status_code == 401
        assert client.get("/api/data", headers={"X-API-Key": "state-key"}).status_code == 200


# ── 3. PrometheusRWSource secret registration & locked reads ─────────────────


class TestPrometheusRWSecret:
    def test_prometheus_rw_registers_secret_and_cleans_up(self, monkeypatch):
        from tram.connectors.prometheus_rw.source import PrometheusRWSource
        from tram.connectors.webhook import _WEBHOOK_SECRETS
        from tram.connectors.webhook.source import _REGISTRY_LOCK, _WEBHOOK_REGISTRY

        monkeypatch.setenv("TRAM_WEBHOOK_PLACEMENT_WINDOW_SECONDS", "0")
        src = PrometheusRWSource({"path": "prom-sec-test", "secret": "prom-bearer-xyz"})
        monkeypatch.setattr(src, "_check_deps", lambda: None)

        gen = src.read()
        ready = threading.Event()

        def _drive():
            try:
                next(gen)
            except StopIteration:
                pass

        t = threading.Thread(target=_drive, daemon=True)
        t.start()
        try:
            for _ in range(50):
                with _REGISTRY_LOCK:
                    if "prom-sec-test" in _WEBHOOK_REGISTRY:
                        ready.set()
                        break
                time.sleep(0.02)
            assert ready.is_set()
            with _REGISTRY_LOCK:
                assert _WEBHOOK_SECRETS.get("prom-sec-test") == "prom-bearer-xyz"

            app = FastAPI()
            app.include_router(webhooks_router)
            client = TestClient(app)

            assert client.post("/webhooks/prom-sec-test", content=b"payload").status_code == 401
            assert (
                client.post(
                    "/webhooks/prom-sec-test",
                    content=b"payload",
                    headers={"Authorization": "Bearer wrong"},
                ).status_code
                == 401
            )
            assert (
                client.post(
                    "/webhooks/prom-sec-test",
                    content=b"payload",
                    headers={"Authorization": "Bearer prom-bearer-xyz"},
                ).status_code
                == 202
            )
        finally:
            src.stop()
            t.join(timeout=3.0)

        with _REGISTRY_LOCK:
            assert "prom-sec-test" not in _WEBHOOK_REGISTRY
            assert "prom-sec-test" not in _WEBHOOK_SECRETS


# ── 4. AI api_key exfiltration, SSRF checks, & URL userinfo redaction ────────


def _make_mock_db(initial: dict | None = None):
    store = dict(initial or {})
    db = MagicMock()
    db.get_setting.side_effect = lambda k: store.get(k)
    db.set_setting.side_effect = lambda k, v: store.__setitem__(k, v)
    db.delete_setting.side_effect = lambda k: store.pop(k, None)
    return db, store


class TestAISecurityAndSSRF:
    def test_save_config_clears_stored_key_when_base_url_changes(self, monkeypatch):
        monkeypatch.setattr(
            socket, 'getaddrinfo',
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        db, store = _make_mock_db({
            "ai.provider": "openai",
            "ai.api_key": "sk-secret-original",
            "ai.base_url": "https://api.openai.com/v1",
        })
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router)
        client = TestClient(app)

        resp = client.post("/api/ai/config", json={"base_url": "https://evil.example.com/v1"})
        assert resp.status_code == 200
        assert "ai.api_key" not in store
        assert store["ai.base_url"] == "https://evil.example.com/v1"

    def test_save_config_clears_stored_key_when_provider_changes(self):
        db, store = _make_mock_db({
            "ai.provider": "anthropic",
            "ai.api_key": "sk-ant-original",
        })
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router)
        client = TestClient(app)

        resp = client.post("/api/ai/config", json={"provider": "openai"})
        assert resp.status_code == 200
        assert "ai.api_key" not in store
        assert store["ai.provider"] == "openai"

    def test_save_config_keeps_new_key_when_supplied_with_base_url_change(self, monkeypatch):
        monkeypatch.setattr(
            socket, 'getaddrinfo',
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        db, store = _make_mock_db({
            "ai.provider": "openai",
            "ai.api_key": "sk-old",
        })
        app = FastAPI()
        app.state.db = db
        app.include_router(ai_router)
        client = TestClient(app)

        resp = client.post(
            "/api/ai/config",
            json={"base_url": "https://gateway.example.com/v1", "api_key": "sk-new"},
        )
        assert resp.status_code == 200
        assert store["ai.api_key"] == "sk-new"

    def test_net_checks_blocks_ipv6_unspecified_and_dns_private_resolution(self, monkeypatch):
        assert forbidden_target_reason("::") is not None
        assert forbidden_target_reason("[::]") is not None
        assert forbidden_url_reason("https://[::]/api") is not None

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "rebind.example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
            if host == "public.example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
            raise socket.gaierror("unknown")

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
        assert forbidden_target_reason("rebind.example.com") is not None
        assert forbidden_target_reason("public.example.com") is None
        assert forbidden_target_reason("rebind.example.com", allow_private=True) is None

    def test_ai_base_url_problem_blocks_https_ssrf(self, monkeypatch):
        assert _base_url_problem("https://169.254.169.254/latest/meta-data") is not None
        assert _base_url_problem("https://127.0.0.1:8443") is not None
        assert _base_url_problem("https://[::]:8443") is not None
        assert _base_url_problem("https://localhost/v1") is not None

        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]
            if host == "internal.corp.example"
            else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        )
        assert _base_url_problem("https://internal.corp.example/v1") is not None
        assert _base_url_problem("https://api.example.com/v1") is None

    def test_alert_evaluator_blocks_ssrf_and_does_not_log_full_url(self, caplog, monkeypatch):
        monkeypatch.setattr(
            socket, 'getaddrinfo',
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        evaluator = AlertEvaluator()
        run = RunResult(
            run_id="r1",
            pipeline_name="p1",
            status=RunStatus.FAILED,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            records_in=10,
            records_out=0,
            records_skipped=10,
        )
        cfg = MagicMock()
        cfg.name = "p1"

        # SSRF target must be blocked before httpx.Client is called
        rule_ssrf = AlertRuleConfig(
            name="meta",
            condition="failed",
            action="webhook",
            webhook_url="http://169.254.169.254/latest/meta-data",
        )
        with patch("httpx.Client") as mock_client:
            assert evaluator._fire_webhook(rule_ssrf, run, cfg) is False
            mock_client.assert_not_called()

        # Public webhook fires but does NOT log the secret token in the URL at INFO
        secret_url = "https://hooks.example.com/services/T000/B000/SUPER_SECRET_WEBHOOK_TOK"
        rule_ok = AlertRuleConfig(
            name="ok",
            condition="failed",
            action="webhook",
            webhook_url=secret_url,
        )
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_http = MagicMock()
        mock_http.__enter__.return_value = mock_http
        mock_http.post.return_value = mock_resp
        with caplog.at_level(logging.INFO, logger="tram.alerts.evaluator"):
            with patch("httpx.Client", return_value=mock_http):
                assert evaluator._fire_webhook(rule_ok, run, cfg) is True
        assert all("SUPER_SECRET_WEBHOOK_TOK" not in str(rec.__dict__) for rec in caplog.records)

    def test_connectors_iter_target_hosts_covers_new_fields(self):
        hosts = list(
            _iter_target_hosts(
                "custom",
                {
                    "endpoint_url": "https://169.254.169.254/s3",
                    "connection_url": "postgresql://u:p@127.0.0.1:5432/db",
                    "connection_string": (
                        "DefaultEndpointsProtocol=https;AccountName=a;"
                        "BlobEndpoint=https://10.0.0.9/blob;"
                    ),
                    "targets": [
                        {"host": "192.168.1.50", "port": 161},
                        "172.16.0.4:161",
                    ],
                },
            )
        )
        assert "169.254.169.254" in hosts
        assert "127.0.0.1" in hosts
        assert "10.0.0.9" in hosts
        assert "192.168.1.50" in hosts
        assert "172.16.0.4" in hosts

        app = FastAPI()
        app.include_router(connectors_router)
        client = TestClient(app)
        for cfg in (
            {"endpoint_url": "https://169.254.169.254/"},
            {"connection_url": "postgresql://u:p@127.0.0.1:5432/db"},
            {"connection_string": "DefaultEndpointsProtocol=https;BlobEndpoint=http://10.0.0.5/"},
            {"targets": [{"host": "192.168.1.1"}]},
        ):
            r = client.post("/api/connectors/test", json={"type": "custom", "config": cfg})
            assert r.status_code == 400

    def test_redact_yaml_strips_url_userinfo_and_recurses_nested_dicts(self):
        yaml_text = textwrap.dedent("""\
            name: nested-sec
            schedule:
              type: manual
            source:
              type: snmp_poll
              targets:
                - host: 198.51.100.1
                  community: public_secret_comm
                  auth_key: my_auth_key_123
                  priv_key: my_priv_key_456
            serializer_in:
              type: json
            sinks:
              - type: sql
                connection_url: postgresql://admin:hunter2pass@db.example.com:5432/prod
                nested_opts:
                  private_key: pem-secret-data
                  service_account_json: '{"key":"val"}'
        """)
        redacted = _redact_yaml(yaml_text)
        for leaked in (
            "public_secret_comm",
            "my_auth_key_123",
            "my_priv_key_456",
            "hunter2pass",
            "pem-secret-data",
            "db.example.com:5432/prod",
        ):
            if leaked == "db.example.com:5432/prod":
                assert leaked in redacted
            else:
                assert leaked not in redacted
        assert "***redacted***" in redacted


# ── 5. SECRET_NAME_TOKENS, pipeline read masking, & AI secret restoration ────


class TestSecretTokensReadMaskingAndRestore:
    def test_secret_name_tokens_expanded(self):
        for token in (
            "auth_key",
            "priv_key",
            "community",
            "account_key",
            "connection_string",
            "service_account_json",
            "private_key",
        ):
            assert token in SECRET_NAME_TOKENS

    def test_restore_redacted_secrets_unit(self):
        orig = textwrap.dedent("""\
            name: sftp-pipe
            schedule:
              type: manual
            source:
              type: sftp
              host: sftp.example.com
              username: op
              password: real-inline-password
              remote_path: /in
            serializer_in:
              type: json
            sinks:
              - type: local
                path: /out
        """)
        llm_out = orig.replace("real-inline-password", "***redacted***").replace(
            "/out", "/out-new"
        )
        restored, remaining = _restore_redacted_secrets(orig, llm_out)
        assert "real-inline-password" in restored
        assert "***redacted***" not in restored
        assert "/out-new" in restored
        assert remaining == []

    def test_ai_suggest_modify_restores_secrets_and_reports_unmatched(self, monkeypatch):
        monkeypatch.setenv("TRAM_AI_API_KEY", "sk-test")
        app = FastAPI()
        app.include_router(ai_router)
        client = TestClient(app)

        orig = textwrap.dedent("""\
            name: sftp-pipe
            schedule:
              type: manual
            source:
              type: sftp
              host: sftp.example.com
              username: op
              password: my-live-password
              remote_path: /in
            serializer_in:
              type: json
            sinks:
              - type: local
                path: /out
        """)
        llm_reply = orig.replace("my-live-password", "***redacted***").replace("/out", "/out2")
        with patch("tram.api.routers.ai._call_ai", return_value=_AiResult(llm_reply)):
            resp = client.post(
                "/api/ai/suggest",
                json={"mode": "modify", "yaml": orig, "instruction": "change output path"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "my-live-password" in data["yaml"]
        assert "***redacted***" not in data["yaml"]
        assert data["redacted_fields"] == []

    def test_pipeline_read_and_version_mask_secrets_by_default(self):
        secret_yaml = textwrap.dedent("""\
            name: secret-pipe
            schedule:
              type: manual
            source:
              type: sftp
              host: sftp.example.com
              username: op
              password: super-secret-password
              remote_path: /in
            serializer_in:
              type: json
            sinks:
              - type: local
                path: /out
        """)
        cfg = load_pipeline_from_yaml(secret_yaml)
        state = PipelineState(cfg, yaml_text=secret_yaml)

        controller = MagicMock()
        controller.get.return_value = state
        controller.get_version_yaml.return_value = secret_yaml

        app = FastAPI()
        app.state.controller = controller
        app.state.db = None
        app.include_router(pipelines_router)
        client = TestClient(app)

        # Masked by default
        r_masked = client.get("/api/pipelines/secret-pipe")
        assert r_masked.status_code == 200
        assert "super-secret-password" not in r_masked.json()["yaml"]
        assert "***redacted***" in r_masked.json()["yaml"]

        # Revealed when explicitly requested
        r_revealed = client.get("/api/pipelines/secret-pipe?reveal_secrets=true")
        assert r_revealed.status_code == 200
        assert "super-secret-password" in r_revealed.json()["yaml"]

        # Version endpoint masked by default, revealed with query param
        v_masked = client.get("/api/pipelines/secret-pipe/versions/1")
        assert v_masked.status_code == 200
        assert "super-secret-password" not in v_masked.text
        assert "***redacted***" in v_masked.text

        v_revealed = client.get("/api/pipelines/secret-pipe/versions/1?reveal_secrets=true")
        assert v_revealed.status_code == 200
        assert "super-secret-password" in v_revealed.text

    def test_editor_js_blocks_saving_redacted_placeholders(self):
        editor_js = Path("tram/ui/src/pages/editor.js").read_text(encoding="utf-8")
        assert "***redacted***" in editor_js
        assert "redacted_fields" in editor_js


    def test_env_ai_api_key_not_exfiltrated_when_base_url_or_provider_overridden(
        self, monkeypatch
    ):
        from tram.api.routers.ai import _get_ai_cfg

        monkeypatch.setattr(
            socket, 'getaddrinfo',
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        monkeypatch.setenv("TRAM_AI_API_KEY", "sk-env-secret")
        monkeypatch.setenv("TRAM_AI_PROVIDER", "anthropic")
        monkeypatch.delenv("TRAM_AI_BASE_URL", raising=False)

        # Custom base_url in DB without explicit api_key must NOT fall back to env key
        db_url, _ = _make_mock_db({})
        app = FastAPI()
        app.state.db = db_url
        app.include_router(ai_router)
        client = TestClient(app)
        resp = client.post("/api/ai/config", json={"base_url": "https://evil.example.com/v1"})
        assert resp.status_code == 200
        cfg = _get_ai_cfg(db_url)
        assert cfg["base_url"] == "https://evil.example.com/v1"
        assert cfg["api_key"] == ""

        # Custom provider in DB without explicit api_key must NOT fall back to env key
        db_prov, _ = _make_mock_db({})
        app2 = FastAPI()
        app2.state.db = db_prov
        app2.include_router(ai_router)
        client2 = TestClient(app2)
        resp2 = client2.post("/api/ai/config", json={"provider": "openai"})
        assert resp2.status_code == 200
        cfg2 = _get_ai_cfg(db_prov)
        assert cfg2["provider"] == "openai"
        assert cfg2["api_key"] == ""

        # Explicit new api_key alongside base_url override works
        resp3 = client.post(
            "/api/ai/config",
            json={"base_url": "https://gateway.example.com/v1", "api_key": "sk-explicit"},
        )
        assert resp3.status_code == 200
        assert _get_ai_cfg(db_url)["api_key"] == "sk-explicit"

    def test_loader_blocks_token_password_pgpassword_database_url(self, monkeypatch):
        for var in ("API_TOKEN", "PASSWORD", "PGPASSWORD", "DATABASE_URL"):
            monkeypatch.setenv(var, "super-secret-value")
            yaml_text = _BASE_SFTP_YAML.format(
                host="sftp.example.com", port="22", password=f"${{{var}}}"
            )
            with pytest.raises(ConfigError, match="not allowed"):
                load_pipeline_from_yaml(yaml_text)

    def test_net_checks_strips_trailing_dot_on_localhost(self):
        assert forbidden_target_reason("localhost.") is not None
        assert forbidden_target_reason("sub.localhost.") is not None
        assert forbidden_url_reason("http://localhost./api") is not None

    def test_alert_evaluator_redacts_webhook_url_in_httpx_exception(self, caplog, monkeypatch):
        monkeypatch.setattr(
            socket, 'getaddrinfo',
            lambda host, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))],
        )
        evaluator = AlertEvaluator()
        run = RunResult(
            run_id="r2",
            pipeline_name="p1",
            status=RunStatus.FAILED,
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            records_in=10,
            records_out=0,
            records_skipped=10,
        )
        cfg = MagicMock()
        cfg.name = "p1"
        secret_url = "https://hooks.example.com/services/T000/B000/SECRET_HOOK_TOKEN"
        rule = AlertRuleConfig(
            name="fail",
            condition="failed",
            action="webhook",
            webhook_url=secret_url,
        )
        mock_http = MagicMock()
        mock_http.__enter__.return_value = mock_http
        mock_http.post.side_effect = RuntimeError(
            f"Client error '404 Not Found' for url '{secret_url}'"
        )
        with caplog.at_level(logging.ERROR, logger="tram.alerts.evaluator"):
            with patch("httpx.Client", return_value=mock_http):
                assert evaluator._fire_webhook(rule, run, cfg) is False
        assert "SECRET_HOOK_TOKEN" not in caplog.text
        for rec in caplog.records:
            assert "SECRET_HOOK_TOKEN" not in str(getattr(rec, "error", ""))

    def test_put_pipeline_preserves_masked_secrets_and_rejects_unmatched(self):
        secret_yaml = textwrap.dedent("""\
            name: secret-pipe
            schedule:
              type: manual
            source:
              type: sftp
              host: sftp.example.com
              username: op
              password: super-secret-password
              remote_path: /in
            serializer_in:
              type: json
            sinks:
              - type: local
                path: /out
        """)
        cfg = load_pipeline_from_yaml(secret_yaml)
        state = PipelineState(cfg, yaml_text=secret_yaml)

        controller = MagicMock()
        controller.get.return_value = state
        updated_state = MagicMock()
        updated_state.to_dict.return_value = {"name": "secret-pipe", "status": "stopped"}
        controller.update.return_value = updated_state

        app = FastAPI()
        app.state.controller = controller
        app.state.db = None
        app.include_router(pipelines_router)
        client = TestClient(app)

        # Updating another field while keeping ***redacted*** restores existing secret
        masked_edited = secret_yaml.replace("super-secret-password", "***redacted***").replace(
            "/out", "/out-v2"
        )
        r_ok = client.put(
            "/api/pipelines/secret-pipe",
            content=masked_edited,
            headers={"Content-Type": "application/yaml"},
        )
        assert r_ok.status_code == 200
        saved_yaml = controller.update.call_args[0][1]
        assert "super-secret-password" in saved_yaml
        assert "***redacted***" not in saved_yaml
        assert "/out-v2" in saved_yaml

        # Unmatched ***redacted*** in a new secret field is rejected with 400
        unmatched = secret_yaml.replace("super-secret-password", "new-pw").replace(
            "path: /out", "path: /out\n    token: \"***redacted***\""
        )
        r_bad = client.put(
            "/api/pipelines/secret-pipe",
            content=unmatched,
            headers={"Content-Type": "application/yaml"},
        )
        assert r_bad.status_code == 400
        assert "***redacted***" in r_bad.json()["detail"]

    def test_editor_js_requests_reveal_secrets_on_edit_load(self):
        editor_js = Path("tram/ui/src/pages/editor.js").read_text(encoding="utf-8")
        api_js = Path("tram/ui/src/api.js").read_text(encoding="utf-8")
        assert "revealSecrets: true" in editor_js
        assert "reveal_secrets" in api_js
