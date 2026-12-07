"""Wave 3 PR 3.1 — UI security, accessibility, mobile, Vite proxy & local AI tests."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from tram.api.middleware import SECURITY_HEADERS, SecurityHeadersMiddleware
from tram.api.routers import ai as ai_mod
from tram.api.routers.ai import (
    _ai_is_configured,
    _call_ai,
    _is_local_http_endpoint,
)
from tram.api.routers.ai import (
    router as ai_router,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
UI_DIR = REPO_ROOT / "tram" / "ui"


class _FakeDB:
    def __init__(self, settings: dict[str, str] | None = None) -> None:
        self._settings: dict[str, str] = dict(settings or {})

    def get_setting(self, key: str) -> str | None:
        return self._settings.get(key)

    def set_setting(self, key: str, value: str) -> None:
        self._settings[key] = value

    def delete_setting(self, key: str) -> None:
        self._settings.pop(key, None)


def _asgi_request(app: FastAPI, method: str, path: str, **kwargs) -> httpx.Response:
    async def _run() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(_run())


# ── 1. Security headers middleware ────────────────────────────────────────────


class TestSecurityHeadersMiddleware:
    def test_security_headers_attached_to_responses(self):
        app = FastAPI()
        app.add_middleware(SecurityHeadersMiddleware)

        @app.get("/ping")
        async def _ping():
            return {"ok": True}

        resp = _asgi_request(app, "GET", "/ping")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        csp = resp.headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp

    def test_create_app_registers_security_headers_middleware(self):
        app_src = (REPO_ROOT / "tram" / "api" / "app.py").read_text()
        assert "app.add_middleware(SecurityHeadersMiddleware)" in app_src
        assert SECURITY_HEADERS["X-Content-Type-Options"] == "nosniff"
        assert SECURITY_HEADERS["X-Frame-Options"] == "DENY"


# ── 2. Air-gapped / local HTTP AI support (Ollama / vLLM) ─────────────────────


class TestAirGappedLocalAI:
    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost:11434/v1",
            "http://127.0.0.1:11434/v1",
            "http://192.168.1.50:8000/v1",
            "http://10.0.0.5:11434/v1",
        ],
    )
    def test_local_http_endpoints_allow_empty_api_key(self, monkeypatch, url):
        monkeypatch.delenv("TRAM_AI_ALLOWED_BASE_URLS", raising=False)
        assert _is_local_http_endpoint(url) is True
        assert _ai_is_configured({"provider": "openai", "api_key": "", "base_url": url}) is True

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "https://api.openai.com/v1",
            "https://llm.internal.example/v1",
            "http://example.com/v1",
            "http://169.254.169.254/v1",
        ],
    )
    def test_remote_or_invalid_endpoints_still_require_api_key(self, monkeypatch, url):
        monkeypatch.delenv("TRAM_AI_ALLOWED_BASE_URLS", raising=False)
        assert _is_local_http_endpoint(url) is False
        assert _ai_is_configured({"provider": "openai", "api_key": "", "base_url": url}) is False

    def test_local_http_endpoint_respects_allowlist(self, monkeypatch):
        monkeypatch.setenv("TRAM_AI_ALLOWED_BASE_URLS", "http://127.0.0.1:11434/v1")
        assert _is_local_http_endpoint("http://127.0.0.1:11434/v1") is True
        assert _is_local_http_endpoint("http://192.168.1.50:8000/v1") is False

    def test_status_test_and_suggest_work_without_api_key_for_ollama(self, monkeypatch):
        monkeypatch.delenv("TRAM_AI_API_KEY", raising=False)
        monkeypatch.delenv("TRAM_AI_BASE_URL", raising=False)
        monkeypatch.delenv("TRAM_AI_PROVIDER", raising=False)
        monkeypatch.delenv("TRAM_AI_ALLOWED_BASE_URLS", raising=False)

        app = FastAPI()
        app.state.db = _FakeDB({
            "ai.provider": "openai",
            "ai.base_url": "http://localhost:11434/v1",
            "ai.model": "llama3.1",
        })
        app.include_router(ai_router)

        status_resp = _asgi_request(app, "GET", "/api/ai/status")
        assert status_resp.status_code == 200
        assert status_resp.json()["enabled"] is True
        assert status_resp.json()["provider"] == "openai"
        assert status_resp.json()["model"] == "llama3.1"

        cfg_resp = _asgi_request(app, "GET", "/api/ai/config")
        assert cfg_resp.status_code == 200
        assert cfg_resp.json()["enabled"] is True
        assert cfg_resp.json()["api_key_set"] is False

        with patch.object(ai_mod, "_call_ai", return_value=ai_mod._AiResult("OK")) as mock_call:
            test_resp = _asgi_request(app, "POST", "/api/ai/test", json={})
            assert test_resp.status_code == 200
            assert test_resp.json()["ok"] is True
            assert mock_call.call_count == 1

            suggest_resp = _asgi_request(
                app,
                "POST",
                "/api/ai/suggest",
                json={"mode": "explain", "yaml": "name: p\n", "error": "missing source"},
            )
            assert suggest_resp.status_code == 200
            assert suggest_resp.json()["explanation"] == "OK"
            assert mock_call.call_count == 2

    def test_openai_sdk_receives_ollama_placeholder_when_api_key_empty(self, monkeypatch):
        monkeypatch.delenv("TRAM_AI_ALLOWED_BASE_URLS", raising=False)
        captured: dict = {}

        class _FakeOpenAIClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(
                        create=lambda **_kw: SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(content="OK"),
                                    finish_reason="stop",
                                )
                            ],
                            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=1),
                        )
                    )
                )

        fake_openai = SimpleNamespace(
            OpenAI=_FakeOpenAIClient,
            AuthenticationError=type("AuthenticationError", (Exception,), {}),
            APIConnectionError=type("APIConnectionError", (Exception,), {}),
            RateLimitError=type("RateLimitError", (Exception,), {}),
            APIStatusError=type("APIStatusError", (Exception,), {}),
        )
        with patch.dict(sys.modules, {"openai": fake_openai}):
            res = _call_ai(
                "sys",
                "hi",
                10,
                {
                    "provider": "openai",
                    "api_key": "",
                    "model": "llama3.1",
                    "base_url": "http://localhost:11434/v1",
                },
            )
        assert res.text == "OK"
        assert captured["api_key"] == "ollama"
        assert captured["base_url"] == "http://localhost:11434/v1"


# ── 3. UI security, lifecycle, accessibility & Vite dev proxy checks ──────────


class TestUiAndViteHardening:
    def test_utils_escapes_single_quote_and_badges(self):
        src = (UI_DIR / "src" / "utils.js").read_text()
        assert "&#39;" in src
        assert "${esc(status ?? '—')}" in src
        assert "${esc(label)}" in src

    def test_api_encodes_run_id_segment(self):
        src = (UI_DIR / "src" / "api.js").read_text()
        assert "req(`/api/runs/${encodePathSegment(id)}`)" in src

    def test_vite_proxy_configured_for_api(self):
        src = (UI_DIR / "vite.config.mjs").read_text()
        assert "proxy:" in src
        assert "'/api': 'http://localhost:8765'" in src

    def test_accessibility_and_mobile_drawer_markup_and_styles(self):
        index_html = (UI_DIR / "index.html").read_text()
        assert "<main id=\"content\"></main>" in index_html
        assert "id=\"sidebar-toggle-btn\"" in index_html
        assert "id=\"sidebar-backdrop\"" in index_html
        assert "id=\"health-popover\"" in index_html
        assert 'aria-label="Settings"' in index_html
        assert 'aria-label="Toggle theme"' in index_html
        assert 'aria-label="Sign out"' in index_html
        # health-card must be a sibling of health-btn, not nested inside <button>
        btn_close = index_html.index("</button>", index_html.index('id="health-btn"'))
        card_pos = index_html.index('id="health-card"')
        assert card_pos > btn_close

        detail_html = (UI_DIR / "src" / "pages" / "detail.html").read_text()
        assert 'role="tablist"' in detail_html
        assert 'role="tab"' in detail_html
        assert 'aria-selected="true"' in detail_html

        css = (UI_DIR / "src" / "style.css").read_text()
        assert ".accordion-button:focus-visible" in css
        assert ".sidebar-toggle-btn" in css
        assert ".health-popover.open .health-card" in css

    def test_lifecycle_guards_and_settings_clear_controls(self):
        page_js = (UI_DIR / "src" / "page.js").read_text()
        assert "document.hidden" in page_js

        health_js = (UI_DIR / "src" / "health.js").read_text()
        assert "isAuthPending" in health_js
        assert "_inFlight" in health_js
        assert "url.port || 8765" not in health_js

        detail_js = (UI_DIR / "src" / "pages" / "detail.js").read_text()
        assert "pollMs:" in detail_js
        assert "_scheduleDetailRefresh" in detail_js
        assert "setTimeout(() => init()" not in detail_js

        editor_js = (UI_DIR / "src" / "pages" / "editor.js").read_text()
        assert "baseline: _aiUndoSnapshot" in editor_js

        settings_js = (UI_DIR / "src" / "pages" / "settings.js").read_text()
        assert "payload.api_key = null" in settings_js
        assert "payload.model = null" in settings_js
        assert "payload.base_url = null" in settings_js
