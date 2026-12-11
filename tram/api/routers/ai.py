"""AI assist endpoint — YAML generation and dry-run error explanation."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
import urllib.request as _urllib_request
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote as _url_quote
from urllib.parse import urlsplit

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError

from tram.api.config_schema import SCHEMA_FIELDS, is_secret_key, schema_version
from tram.api.routers import templates as _templates_mod
from tram.api.routers._net_checks import (
    PinnedIPTransport,
    forbidden_target_reason,
)
from tram.api.routers.ai_docs import (
    build_ai_context,
    build_task_guidance,
    build_template_examples,
)
from tram.core.config import ai_audit_enabled
from tram.core.exceptions import ConfigError
from tram.pipeline.executor import PipelineExecutor
from tram.pipeline.linter import lint
from tram.pipeline.loader import load_pipeline_from_yaml

router = APIRouter()

# A10: per-call audit log (mode, client host, provider, model, tokens,
# duration, outcome). The ai_usage DB rows are gated by TRAM_AI_AUDIT; the
# log line itself is always emitted.
logger = logging.getLogger("tram.ai")
_diag_logger = logging.getLogger(__name__)

_BEDROCK_MODEL_RE = re.compile(r"^[A-Za-z0-9._:-]+$")


def _validate_bedrock_model(model: str) -> str:
    """Validate a Bedrock model ID against path traversal and query injection."""
    if not model or not _BEDROCK_MODEL_RE.fullmatch(model) or ".." in model:
        raise ValueError(
            "Invalid Bedrock model ID: must match ^[A-Za-z0-9._:-]+$ and must not contain '..'"
        )
    return model


_ANTHROPIC_DEFAULT_MODEL = "claude-haiku-4-5-20251001"
_OPENAI_DEFAULT_MODEL    = "gpt-4o-mini"
_BEDROCK_DEFAULT_MODEL   = "us.anthropic.claude-sonnet-4-6"

_AI_PROVIDERS = ("anthropic", "openai", "bedrock")

# Outbound LLM timeout, seconds — matches the Bedrock path's 60 s
# (urllib urlopen timeout at _call_ai). Bounds event-loop stalls: _call_ai
# runs in a worker thread (asyncio.to_thread) but a hung call would still
# occupy that thread, so cap the SDK default (minutes) here.
_AI_CALL_TIMEOUT = 60.0

# Bound complete pipeline output and keep retries to one additional call.
_AI_YAML_MAX_TOKENS = 4096

_AI_KEYS = ("ai.provider", "ai.api_key", "ai.model", "ai.base_url")

_DEFAULT_MODELS = {
    "anthropic": _ANTHROPIC_DEFAULT_MODEL,
    "openai": _OPENAI_DEFAULT_MODEL,
    "bedrock": _BEDROCK_DEFAULT_MODEL,
}

# Fixed default endpoints used when no base_url is configured (the SDK
# defaults). Bedrock has no fixed default — an explicit base_url is required.
_PROVIDER_DEFAULT_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
}


def _provider_default_endpoint(provider: str) -> str | None:
    """Fixed default endpoint for *provider* when no base_url is configured.

    ``None`` for providers without a fixed default (bedrock requires an
    explicit base_url)."""
    return _PROVIDER_DEFAULT_ENDPOINTS.get(provider)


def _resolve_model(cfg: dict) -> str:
    """Effective model for *cfg*: the configured one, else the provider default."""
    return cfg["model"] or _DEFAULT_MODELS.get(cfg["provider"], _ANTHROPIC_DEFAULT_MODEL)


@dataclass
class _AiResult:
    """Outcome of one provider call: the reply text plus the provider's stop
    reason (``None`` when the provider does not report one) and token usage
    (``None`` when the SDK does not expose it — A10 audit fields)."""

    text: str
    stop_reason: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None


# ── A11: base_url scheme enforcement + allowlist ────────────────────────────

# http base_urls are only accepted for local use: loopback (127.0.0.0/8, ::1)
# plus RFC1918 private ranges (10/8, 172.16/12, 192.168/16) and IPv6
# unique-local (fc00::/7). Deliberately NOT included: link-local 169.254.0.0/16
# (cloud metadata endpoints) and CGNAT 100.64.0.0/10 — those are routable
# infrastructure, not "the operator's own host" (Ollama/LiteLLM local use).
_PRIVATE_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_loopback_or_private_host(host: str) -> bool:
    """True when *host* is a loopback/private-range IP literal, or a
    ``localhost`` name. DNS names (other than ``*.localhost``) are never
    treated as local — resolving them at validation time would make the check
    vulnerable to DNS-rebinding and network lookups."""
    host = host.strip().strip("[]").rstrip(".").lower()
    if host in ("localhost",) or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in _PRIVATE_NETS)


def _base_url_problem(base_url: str) -> str | None:
    """Return a human-readable rejection reason for *base_url*, or None when
    it is acceptable. ``https`` is always allowed; ``http`` only for loopback
    and private-range hosts (local Ollama/LiteLLM use). URLs without a
    recognized scheme are rejected too — urlsplit would mis-parse e.g.
    ``localhost:11434`` (scheme becomes the hostname)."""
    base_url = base_url.strip()
    if not base_url:
        return None
    parts = urlsplit(base_url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return (
            f"base_url must use the http or https scheme, got {base_url!r} — "
            "include the scheme, e.g. https://llm.example.com"
        )
    host = parts.hostname or ""
    if scheme == "https":
        if not host:
            return f"base_url is missing a hostname: {base_url!r}"
        if reason := forbidden_target_reason(host):
            return f"base_url over https rejected: {reason}"
        return None
    if _is_loopback_or_private_host(host):
        return None
    return (
        f"base_url over http is only allowed for local/private hosts "
        f"(localhost or loopback/private IP ranges); got {base_url!r}"
    )


def _normalize_base_url(url: str) -> str:
    """Normalize a base URL for allowlist display/iteration: strip whitespace
    and trailing slashes, lowercase the scheme and host, drop userinfo,
    query, and fragment."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if not parts.scheme and not parts.netloc:
        return url
    try:
        port = parts.port
    except ValueError:
        port = None
    host = parts.hostname or ""
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme.lower()}://{netloc}{parts.path.rstrip('/')}"


def _allowed_base_urls() -> list[str]:
    """Normalized entries from TRAM_AI_ALLOWED_BASE_URLS (comma-separated).
    Empty when the env var is unset — no allowlist restriction applies."""
    return [
        _normalize_base_url(entry)
        for entry in os.getenv("TRAM_AI_ALLOWED_BASE_URLS", "").split(",")
        if entry.strip()
    ]


def _origin_key(url: str) -> tuple[str, str, int | None] | None:
    """Return the (scheme, hostname, port) origin of *url*, or None when it is
    not a valid http(s) origin (no scheme/host, or a garbage port). Default
    ports are normalized away (80 for http, 443 for https) so ``https://host``
    and ``https://host:443`` compare equal."""
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "").lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    default_port = 443 if scheme == "https" else 80
    if port is not None and port == default_port:
        port = None
    return (scheme, host, port)


def _path_allowed(submitted_path: str, entry_path: str) -> bool:
    """Directory-boundary path match: the submitted path must equal the entry
    path or extend it one directory level deeper. ``/v1`` matches ``/v1`` and
    ``/v1/foo`` but never ``/v1anything``. Rejects dot-segment traversal
    (``..`` / percent-encoded ``%2e%2e``) and backslashes."""
    import posixpath
    from urllib.parse import unquote

    decoded_sub = unquote(submitted_path)
    if "\\" in submitted_path or "\\" in decoded_sub:
        return False
    if any(seg == ".." for seg in submitted_path.split("/")) or any(
        seg == ".." for seg in decoded_sub.split("/")
    ):
        return False
    submitted = posixpath.normpath("/" + decoded_sub.lstrip("/")).rstrip("/")
    entry = posixpath.normpath("/" + unquote(entry_path).lstrip("/")).rstrip("/")
    if entry in ("", "/"):
        return True
    return submitted == entry or submitted.startswith(entry + "/")


def _base_url_allowed(base_url: str, allowed: list[str]) -> bool:
    """Allowlist check — origin-exact + directory-boundary path match.

    A submitted URL is allowed only when its (scheme, hostname, port) equals
    an entry's, AND its path is an exact match or a directory-boundary prefix
    of the entry path. Sibling domains (``https://llm.example.com.evil.io``)
    and partial-path suffixes (``/v1anything``) never match, so the allowlist
    cannot be widened by sharing a hostname prefix or path prefix."""
    origin = _origin_key(base_url)
    if origin is None:
        return False
    scheme, host, port = origin
    submitted_path = urlsplit(base_url.strip()).path
    for entry in allowed:
        entry_origin = _origin_key(entry)
        if entry_origin is None:
            continue
        if (scheme, host, port) != entry_origin:
            continue
        if _path_allowed(submitted_path, urlsplit(entry.strip()).path):
            return True
    return False


def _is_local_http_endpoint(base_url: str) -> bool:
    """True when *base_url* is an allowed local/private HTTP endpoint (e.g. Ollama/vLLM)."""
    base_url = (base_url or "").strip()
    if not base_url:
        return False
    parts = urlsplit(base_url)
    if (parts.scheme or "").lower() != "http":
        return False
    if _base_url_problem(base_url) is not None:
        return False
    if allowed := _allowed_base_urls():
        return _base_url_allowed(base_url, allowed)
    return True


def _ai_is_configured(cfg: dict) -> bool:
    """True when an API key is set or a local/private HTTP endpoint is configured."""
    return bool(cfg.get("api_key")) or _is_local_http_endpoint(cfg.get("base_url", ""))


def _get_ai_cfg(db) -> dict:
    """Resolve AI config: DB values take precedence over env vars."""
    def _db(key: str) -> str:
        return (db.get_setting(key) or "") if db else ""

    env_provider = os.getenv("TRAM_AI_PROVIDER", "anthropic")
    env_base_url = os.getenv("TRAM_AI_BASE_URL", "")
    db_provider = _db("ai.provider")
    db_base_url = _db("ai.base_url")
    db_api_key = _db("ai.api_key")

    provider = db_provider or env_provider
    model    = _db("ai.model") or os.getenv("TRAM_AI_MODEL", "")
    base_url = db_base_url or env_base_url

    # Security (W0.3): never fall back to env TRAM_AI_API_KEY when a DB
    # base_url or provider override redirects requests away from the env-
    # configured endpoint/provider without an explicit DB api_key.
    base_url_overridden = bool(db_base_url and db_base_url != env_base_url)
    provider_overridden = bool(db_provider and db_provider != env_provider)
    if db_api_key:
        api_key = db_api_key
    elif base_url_overridden or provider_overridden:
        api_key = ""
    else:
        api_key = os.getenv("TRAM_AI_API_KEY", "")

    return {"provider": provider, "api_key": api_key, "model": model, "base_url": base_url}

_PIPELINE_STRUCTURE = """
Pipeline top-level structure (YAML):
  name: <string>                     # required
  description: <string>              # optional
  schedule:                          # required
    type: interval | cron | manual | stream
    interval_seconds: 300            # only for interval
    cron: "*/5 * * * *"        # only for cron
  source:                            # required
    type: <source_type>
    <source fields — see SOURCES below>
  serializer_in:                     # REQUIRED — object with type field
    type: <serializer_type>
    <serializer fields — see SERIALIZERS below>
  transforms:                        # optional
    - type: <transform_type>
      <transform fields>
  sinks:                             # required list
    - type: <sink_type>
      <sink fields — see SINKS below>
      condition: "field > 0"         # optional routing filter
      serializer_out:                # optional per-sink override
        type: <serializer_type>
"""

_GENERATE_SYSTEM = """You are a TRAM pipeline configuration assistant.
TRAM pipelines are defined in YAML. Given a user description, output ONLY valid TRAM pipeline YAML — no prose, no markdown code fences.

{pipeline_structure}

{connector_schema}
"""


async def _bundled_templates(request: Request) -> list[dict]:
    """Bundled pipeline templates for generate-mode grounding (A6), or ``[]``
    when none are available. Best-effort by design: a missing config (unit-test
    apps), an absent templates dir, or a broken template file must never fail
    the generate call — grounding is an enhancement, not a requirement."""
    try:
        return await _templates_mod.list_templates(request)
    except Exception:
        return []


def _redact_template_examples(templates: list[dict]) -> list[dict]:
    """Redact every template's YAML before it enters a generation prompt (N3).

    The bundled library is curated, but operator-dropped templates can carry
    real secrets, so each template's YAML goes through the same ``_redact_yaml``
    used by explain/fix/modify. A template whose YAML cannot be redacted
    safely is dropped (fail closed) — grounding is an enhancement and must
    never become a secret-leak channel.
    """
    redacted: list[dict] = []
    for tpl in templates:
        raw = tpl.get("yaml") or ""
        if not raw.strip():
            redacted.append(tpl)
            continue
        try:
            clean = dict(tpl)
            clean["yaml"] = _redact_yaml(raw)
        except ValueError:
            continue
        redacted.append(clean)
    return redacted



_ORIG_URLOPEN = _urllib_request.urlopen


class _HttpxResponseAdapter:
    """Minimal context-manager adapter matching urllib response ``.read()``."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _HttpxResponseAdapter:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _bedrock_open(req, *, timeout: float = 60, allow_private: bool | None = None):
    """Open a Bedrock HTTP request without following redirects and with IP pinning."""
    if _urllib_request.urlopen is not _ORIG_URLOPEN:
        return _urllib_request.urlopen(req, timeout=timeout)

    import io
    import urllib.error

    import httpx

    url = req.full_url
    method = req.get_method()
    headers = dict(req.header_items())
    data = req.data

    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        transport=PinnedIPTransport(allow_private=allow_private),
    ) as client:
        resp = client.request(method, url, content=data, headers=headers)
        if 300 <= resp.status_code < 400:
            raise RuntimeError("Redirects are not allowed for AI provider requests")
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                resp.status_code,
                resp.reason_phrase,
                resp.headers,
                io.BytesIO(resp.content),
            )
        return _HttpxResponseAdapter(resp.content)


def _call_ai(system: str, user: str, max_tokens: int, cfg: dict) -> _AiResult:
    provider = cfg["provider"]
    api_key  = cfg["api_key"]
    model    = cfg["model"]
    base_url = cfg["base_url"]

    # A11 defense-in-depth: also enforced at save time in ai_save_config, but
    # env-var-configured base_urls bypass the config endpoint, so re-check
    # both the scheme and the allowlist here before any provider path attaches
    # the API key.  With TRAM_AI_ALLOWED_BASE_URLS set, the EFFECTIVE endpoint
    # must be allowlisted: base_url if set, else the provider's fixed default
    # (C6) — bedrock has no fixed default, so an allowlisted base_url is
    # required there.
    if base_url:
        if problem := _base_url_problem(base_url):
            raise RuntimeError(problem)
    if allowed := _allowed_base_urls():
        effective_endpoint = base_url or _provider_default_endpoint(provider)
        if effective_endpoint is None:
            raise RuntimeError(
                "TRAM_AI_ALLOWED_BASE_URLS is set, but the bedrock provider has "
                "no fixed default endpoint and no base_url is configured — set "
                "an allowlisted base_url explicitly"
            )
        if not _base_url_allowed(effective_endpoint, allowed):
            if base_url:
                raise RuntimeError(
                    "base_url not allowed by TRAM_AI_ALLOWED_BASE_URLS: "
                    f"{base_url!r} — it must match the origin and directory "
                    f"boundary of one of {allowed}"
                )
            raise RuntimeError(
                f"provider default endpoint {effective_endpoint!r} is not allowed "
                f"by TRAM_AI_ALLOWED_BASE_URLS: {allowed} — set an allowlisted "
                "base_url"
            )

    if provider == "anthropic":
        try:
            import anthropic
        except ImportError:
            raise RuntimeError("anthropic package not installed — pip install tram[ai-anthropic]")
        model = model or _ANTHROPIC_DEFAULT_MODEL
        import httpx

        allow_private_base = bool(
            base_url
            and urlsplit(base_url).scheme.lower() == "http"
            and _is_loopback_or_private_host(urlsplit(base_url).hostname or "")
        )
        http_client = httpx.Client(
            timeout=_AI_CALL_TIMEOUT,
            follow_redirects=False,
            transport=PinnedIPTransport(allow_private=allow_private_base or None),
        )
        client_kwargs: dict = {
            "api_key": api_key or None,
            "timeout": _AI_CALL_TIMEOUT,
            "http_client": http_client,
        }
        if base_url:
            # Anthropic SDK appends /v1/messages itself — strip trailing /v1 to avoid duplication
            client_kwargs["base_url"] = base_url.rstrip("/").removesuffix("/v1")
        client = anthropic.Anthropic(**client_kwargs)
        try:
            msg = client.messages.create(
                model=model, max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
        except anthropic.AuthenticationError:
            raise RuntimeError("Invalid Anthropic API key — update it in Settings → AI Assist")
        except anthropic.APIConnectionError:
            raise RuntimeError("Could not reach Anthropic API — check network connectivity")
        except anthropic.RateLimitError:
            raise RuntimeError("Anthropic rate limit exceeded — try again shortly")
        except anthropic.APIStatusError as exc:
            raise RuntimeError(f"Anthropic API error: {exc.status_code} {exc.message}")
        finally:
            http_client.close()
        return _AiResult(
            msg.content[0].text.strip(),
            getattr(msg, "stop_reason", None),
            getattr(getattr(msg, "usage", None), "input_tokens", None),
            getattr(getattr(msg, "usage", None), "output_tokens", None),
        )

    elif provider == "openai":
        try:
            import openai
        except ImportError:
            raise RuntimeError("openai package not installed — pip install tram[ai-openai]")
        model = model or _OPENAI_DEFAULT_MODEL
        import httpx

        allow_private_base = bool(
            base_url
            and urlsplit(base_url).scheme.lower() == "http"
            and _is_loopback_or_private_host(urlsplit(base_url).hostname or "")
        )
        http_client = httpx.Client(
            timeout=_AI_CALL_TIMEOUT,
            follow_redirects=False,
            transport=PinnedIPTransport(allow_private=allow_private_base or None),
        )
        kwargs: dict = {
            "api_key": api_key or "ollama",
            "timeout": _AI_CALL_TIMEOUT,
            "http_client": http_client,
        }
        if base_url:
            kwargs["base_url"] = base_url
        client = openai.OpenAI(**kwargs)
        try:
            resp = client.chat.completions.create(
                model=model, max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user},
                ],
            )
        except openai.AuthenticationError:
            raise RuntimeError("Invalid OpenAI API key — update it in Settings → AI Assist")
        except openai.APIConnectionError:
            raise RuntimeError("Could not reach OpenAI API — check network connectivity or Base URL")
        except openai.RateLimitError:
            raise RuntimeError("OpenAI rate limit exceeded — try again shortly")
        except openai.APIStatusError as exc:
            raise RuntimeError(f"OpenAI API error: {exc.status_code} {exc.message}")
        finally:
            http_client.close()
        return _AiResult(
            resp.choices[0].message.content.strip(),
            getattr(resp.choices[0], "finish_reason", None),
            getattr(getattr(resp, "usage", None), "prompt_tokens", None),
            getattr(getattr(resp, "usage", None), "completion_tokens", None),
        )

    elif provider == "bedrock":
        # AWS Bedrock-compatible proxy: POST {base_url}/model/{model}/invoke
        # Auth via Authorization: Bearer {api_key} (no AWS Sig V4 required)
        import json as _json
        import urllib.error
        import urllib.request
        model = model or _BEDROCK_DEFAULT_MODEL
        try:
            _validate_bedrock_model(model)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if not base_url:
            raise RuntimeError("Base URL is required for the bedrock provider")
        encoded_model = _url_quote(model, safe=":.-_")
        invoke_url = f"{base_url.rstrip('/')}/model/{encoded_model}/invoke"
        body = _json.dumps({
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }).encode()
        req = urllib.request.Request(invoke_url, data=body, headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        })
        allow_private_base = bool(
            urlsplit(base_url).scheme.lower() == "http"
            and _is_loopback_or_private_host(urlsplit(base_url).hostname or "")
        )
        try:
            with _bedrock_open(req, timeout=60, allow_private=allow_private_base or None) as resp:
                result = _json.loads(resp.read())
            usage = result.get("usage") or {}
            return _AiResult(
                result["content"][0]["text"].strip(),
                result.get("stop_reason"),
                usage.get("input_tokens"),
                usage.get("output_tokens"),
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode(errors="replace")
            _diag_logger.warning(
                "Bedrock HTTP error",
                extra={"status_code": exc.code, "body_preview": err_body[:200]},
            )
            if exc.code == 401:
                raise RuntimeError("Invalid Bedrock API key — update it in Settings → AI Assist")
            if exc.code == 404:
                raise RuntimeError("Bedrock endpoint not found — check Base URL and Model ID")
            raise RuntimeError(f"Bedrock API error (HTTP {exc.code})")
        except Exception as exc:
            _diag_logger.warning("Bedrock request failed", extra={"error": str(exc)}, exc_info=True)
            raise RuntimeError("Bedrock request failed — check network connectivity and provider settings")

    raise ValueError(f"Unknown TRAM_AI_PROVIDER: {provider!r} (must be 'anthropic', 'openai', or 'bedrock')")


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = "\n".join(text.split("\n")[1:])
    if text.endswith("```"):
        text = "\n".join(text.split("\n")[:-1])
    return text.strip()


# ── Model-output validation (A3) ───────────────────────────────────────────


def _validate_yaml(yaml_text: str) -> list[str]:
    """Mirror schema, dry-run wiring and lint errors without source/sink I/O.

    Existing constructors may read configured local lookup or schema assets.
    """
    if not yaml_text.strip():
        return ["Model returned empty YAML"]
    try:
        document = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        return [f"YAML parse error: {exc}"]
    if not isinstance(document, dict):
        return ["Pipeline YAML must be a mapping at the top level"]
    try:
        # Match application startup registration, including standalone callers.
        import tram.connectors  # noqa: F401
        import tram.serializers  # noqa: F401
        import tram.transforms  # noqa: F401

        config = load_pipeline_from_yaml(yaml_text)
    except ConfigError as exc:
        return [str(exc)]
    except AttributeError:
        return ["Pipeline YAML must remain a mapping after environment substitution"]
    issues = PipelineExecutor().dry_run(config)["issues"]
    issues.extend(finding.message for finding in lint(config) if finding.severity == "error")
    return issues


_TRUNCATION_REASONS = {"max_tokens", "length"}  # anthropic / openai (bedrock is anthropic-shaped)


def _truncation_warning(stop_reason: str | None) -> str | None:
    """Return a warning when the provider stopped because it ran out of output
    tokens (anthropic/bedrock: ``max_tokens``, openai: ``length``)."""
    if stop_reason in _TRUNCATION_REASONS:
        return (
            f"Model output may be truncated (stop_reason={stop_reason!r}); "
            "the YAML is likely incomplete — consider retrying or raising max_tokens"
        )
    return None


def _yaml_mode_result(result: _AiResult) -> dict:
    """Post-process a generate/fix/modify reply: strip fences, validate against
    the pipeline schema, and surface provider truncation (A3). The raw YAML is
    always returned; ``valid`` is false when issues were found."""
    yaml_text = _strip_fences(result.text)
    issues = _validate_yaml(yaml_text)
    if warning := _truncation_warning(result.stop_reason):
        issues.append(warning)
    return {"yaml": yaml_text, "valid": not issues, "issues": issues}


# ── A7: fix-mode validate-and-retry loop ────────────────────────────────────


def _fix_mode_result(result: _AiResult, yaml_text: str, *, retried: bool) -> dict:
    """A3 response shape for fix mode plus the A7 retry fact (``retried`` and
    ``attempts``). The final validation issues are always the *last* attempt's
    — a retried fix that is still invalid surfaces those errors."""
    out = _yaml_mode_result(_AiResult(
        yaml_text, result.stop_reason, result.tokens_in, result.tokens_out,
    ))
    out["retried"] = retried
    out["attempts"] = 2 if retried else 1
    return out


def _redact_retry_candidate(yaml_text: str) -> str:
    """Sanitize even invalid credential shapes before retrying validation.

    Environment references and defaults are masked before the loader can expand
    them into validation messages. This deliberately over-redacts retry input.
    """
    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError("Candidate YAML cannot be safely parsed") from exc
    if not isinstance(data, dict):
        raise ValueError("Candidate must be a mapping")
    secret_names = {"community", "auth_key", "priv_key", "connection_url"} | {
        field["name"]
        for category in SCHEMA_FIELDS.values()
        for fields in category.values()
        for field in fields
        if field.get("secret")
    }

    def sanitize(value: object) -> object:
        if isinstance(value, dict):
            # Omit the candidate rather than risk expansion or key collisions.
            if any(isinstance(key, str) and "${" in key for key in value):
                raise ValueError("Environment references in mapping keys are unsafe")
            return {
                key: _MASK_VALUE
                if isinstance(key, str) and (
                    _is_secret_key(key) or key in secret_names
                    or key in (*_HEADER_FIELD_NAMES, "webhook_url")
                )
                else sanitize(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        if isinstance(value, str):
            if "${" in value:
                return _MASK_VALUE
            try:
                parts = urlsplit(value)
                if parts.username is not None or parts.password is not None:
                    return _MASK_VALUE
            except ValueError:
                # Malformed URLs may still embed credentials.
                if "://" in value and "@" in value:
                    return _MASK_VALUE
        return value

    try:
        return yaml.safe_dump(sanitize(data), sort_keys=False)
    except RecursionError as exc:
        raise ValueError("Recursive YAML aliases cannot be safely redacted") from exc


async def _run_yaml_with_retry(
    request: Request, cfg: dict, system: str, user: str, *, mode: str,
) -> dict:
    """Validate dry-run wiring, retrying at most once with redacted feedback.

    Structural validity does not establish that the candidate meets user intent.
    """
    result = await _run_ai_call(
        request, mode, system, user, max_tokens=_AI_YAML_MAX_TOKENS, cfg=cfg,
    )
    out = await asyncio.to_thread(_yaml_mode_result, result)
    if out["valid"]:
        return {**out, "retried": False, "attempts": 1}
    try:
        candidate = _redact_retry_candidate(out["yaml"])
    except ValueError:
        candidate = "[Previous candidate omitted: cannot safely redact malformed YAML]"
        feedback = ["Return a complete, parseable pipeline YAML mapping."]
    else:
        # Validate the redacted copy so errors do not echo credential values.
        feedback = await asyncio.to_thread(_validate_yaml, candidate)
    if warning := _truncation_warning(result.stop_reason):
        feedback.append(warning)
    retry_user = (
        user
        + "\n\nPrevious candidate (secrets redacted):\n"
        + candidate
        + "\n\nThe candidate failed TRAM validation. Fix ALL validation errors and return "
        "the complete corrected pipeline YAML only:\n"
        + "\n".join(f"- {issue}" for issue in feedback)
    )
    retry_result = await _run_ai_call(
        request, mode, system, retry_user, max_tokens=_AI_YAML_MAX_TOKENS,
        cfg=cfg, retried=True,
    )
    return await asyncio.to_thread(
        _fix_mode_result, retry_result, _strip_fences(retry_result.text), retried=True,
    )


async def _run_fix_with_retry(request: Request, cfg: dict, system: str, user: str) -> dict:
    """Compatibility wrapper for fix-mode validation retry."""
    return await _run_yaml_with_retry(request, cfg, system, user, mode="fix")


# ── B1: run-failure triage context ──────────────────────────────────────────


def _group_skip_reasons(
    errors: list,
    *,
    max_groups: int = 8,
    max_reason_chars: int = 200,
) -> list[tuple[str, int]]:
    """Dedupe + count per-record error strings (mirrors the runs-table UI's
    ``reasonGroups``), sorted by count descending, capped at *max_groups*.
    Long reason strings are truncated so the triage prompt stays bounded."""
    counts: dict[str, int] = {}
    for err in errors:
        reason = err if isinstance(err, str) else str(err)
        counts[reason] = counts.get(reason, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [(reason[:max_reason_chars], count) for reason, count in ordered[:max_groups]]


def _triage_pipeline_yaml(controller, pipeline_name: str) -> str | None:
    """Redacted copy of the run's pipeline YAML for the triage prompt (B1), or
    None when the pipeline is not currently registered or its YAML cannot be
    redacted safely. Fails closed: unredactable config is omitted entirely —
    never sent to the provider."""
    if not pipeline_name:
        return None
    state = controller.get(pipeline_name)
    yaml_text = getattr(state, "yaml_text", None) if state is not None else None
    if not yaml_text:
        return None
    try:
        return _redact_yaml(yaml_text)
    except ValueError:
        return None


def _build_triage_context(run: dict, redacted_yaml: str | None) -> str:
    """Assemble the run-failure context for the triage prompt: the run's
    counters, top-level error, grouped skip reasons, and (when available) the
    redacted pipeline YAML."""
    lines = [
        f"Pipeline: {run.get('pipeline')}",
        f"Status: {run.get('status')}",
        f"Started: {run.get('started_at')}",
        f"Finished: {run.get('finished_at')}",
        f"Records in: {run.get('records_in')}",
        f"Records out: {run.get('records_out')}",
        f"Records skipped: {run.get('records_skipped')}",
        f"Bytes in: {run.get('bytes_in')}",
        f"Bytes out: {run.get('bytes_out')}",
        f"DLQ count: {run.get('dlq_count')}",
        f"Error: {run.get('error') or '(none)'}",
    ]
    skip_reasons = _group_skip_reasons(run.get("errors") or [])
    if skip_reasons:
        lines.append("Skip reasons (grouped, highest count first):")
        lines.extend(f"  {count}x {reason}" for reason, count in skip_reasons)
    if redacted_yaml:
        lines.append(f"Pipeline YAML (secrets redacted):\n{redacted_yaml}")
    return "\n".join(lines)


# ── Secret redaction for outbound prompts (A4) ─────────────────────────────

_MASK_VALUE = "***redacted***"
_HEADER_FIELD_NAMES = ("headers", "extra_headers")


def _is_secret_key(name: str) -> bool:
    """Same heuristic the schema cache uses to compute ``secret`` metadata
    (``SECRET_NAME_TOKENS`` in config_schema.py) — also masks keys of
    connector types outside the schema cache (e.g. plugin connectors)."""
    return is_secret_key(name)


def _mask_dict_values(mapping: dict) -> bool:
    """Mask every scalar string value of *mapping* in place, keeping the keys
    (they are structural; the values are the secret-bearing part — e.g. header
    dicts whose values carry Authorization tokens). ``${VAR}`` env references
    are left intact. Returns True when any value changed."""
    changed = False
    for key, value in list(mapping.items()):
        if isinstance(value, str) and "${" not in value:
            mapping[key] = _MASK_VALUE
            changed = True
    return changed


def _strip_url_userinfo(value: str) -> str | None:
    """If *value* is a URL containing userinfo (``scheme://user:pass@host``),
    return a redacted copy with the userinfo replaced by ``_MASK_VALUE``.
    Returns ``None`` when *value* has no URL userinfo or contains ``${``."""
    if "://" not in value or "@" not in value or "${" in value:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return _MASK_VALUE
    if parts.username is None and parts.password is None:
        return None
    hostname = parts.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        return _MASK_VALUE
    host_port = f"{hostname}:{port}" if port is not None else hostname
    rebuilt = f"{parts.scheme}://{_MASK_VALUE}@{host_port}{parts.path}"
    if parts.query:
        rebuilt += f"?{parts.query}"
    if parts.fragment:
        rebuilt += f"#{parts.fragment}"
    return rebuilt


def _mask_nested(obj: object, *, secret_names: set[str] | None = None) -> bool:
    """Recursively mask secret keys, header dicts, and URL userinfo in nested
    dicts/lists (in place). Non-secret scalar fields in arbitrary nested dicts
    pass through untouched."""
    changed = False
    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            if isinstance(key, str) and key.lower() in _HEADER_FIELD_NAMES and isinstance(value, dict):
                changed |= _mask_dict_values(value)
                continue
            if isinstance(value, (dict, list)):
                changed |= _mask_nested(value)
                continue
            if not isinstance(value, str) or "${" in value:
                continue
            if (secret_names and key in secret_names) or (
                isinstance(key, str) and _is_secret_key(key)
            ):
                obj[key] = _MASK_VALUE
                changed = True
            elif (stripped := _strip_url_userinfo(value)) is not None:
                obj[key] = stripped
                changed = True
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                changed |= _mask_nested(item)
            elif isinstance(item, str) and "${" not in item:
                if (stripped := _strip_url_userinfo(item)) is not None:
                    obj[idx] = stripped
                    changed = True
    return changed


def _mask_block(block: dict, category: str) -> bool:
    """Mask secret field values in one connector block (in place), including
    nested dicts/lists and URL userinfo. ``${VAR}`` env references are left
    intact. Dict-valued ``headers``/``extra_headers`` fields have ALL their
    values masked (keys kept). Returns True when any value changed."""
    type_name = block.get("type")
    secret_names: set[str] = set()
    if isinstance(type_name, str):
        secret_names = {
            field["name"]
            for field in SCHEMA_FIELDS[category].get(type_name, [])
            if field.get("secret")
        }
    return _mask_nested(block, secret_names=secret_names)


def _mask_alert_webhooks(alerts: list) -> bool:
    """Mask ``webhook_url`` on every alert rule (in place) — webhook URLs embed
    credentials in their userinfo/query, so the whole value is the secret.
    ``${VAR}`` env references are left intact. Returns True when any changed."""
    changed = False
    for alert in alerts:
        if not isinstance(alert, dict):
            continue
        webhook = alert.get("webhook_url")
        if isinstance(webhook, str) and "${" not in webhook:
            alert["webhook_url"] = _MASK_VALUE
            changed = True
    return changed


def _redact_yaml(yaml_text: str) -> str:
    """Return a copy of the pipeline YAML with secret field values masked, for
    use in outbound AI prompts. The operator's pipeline on disk is never
    touched.

    Fails closed: when the YAML cannot be parsed, or the top-level document is
    a sequence (a bare list — which can still carry secret-bearing mappings),
    a ValueError is raised so callers return a 400 "fix your YAML syntax
    first" instead of sending possibly secret-bearing text verbatim to the
    provider. Scalar documents (e.g. a single string or number) have no
    structured secrets and pass through unchanged, as does empty input.

    Known limitation: masking covers scalar secret fields (schema ``secret``
    metadata + the password/token/secret/api_key name heuristic), every value
    of ``headers``/``extra_headers`` dicts, and ``alerts[].webhook_url``.
    Arbitrary dict-valued fields (e.g. ``metadata``) and ``${VAR}`` env
    references are intentionally left untouched — env refs are substituted at
    load time and are not secrets in the file.
    """
    if not yaml_text or not yaml_text.strip():
        return yaml_text
    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise ValueError(
            "Pipeline YAML does not parse — fix the YAML syntax first before "
            f"using AI explain/fix/modify (yaml error: {exc})"
        ) from exc
    if not isinstance(data, dict):
        if isinstance(data, list):
            raise ValueError(
                "Pipeline YAML must be a mapping at the top level — fix the "
                "YAML syntax first before using AI explain/fix/modify"
            )
        return yaml_text  # scalar documents carry no structured secrets

    wrapped = isinstance(data.get("pipeline"), dict)
    root = data["pipeline"] if wrapped else data
    if not isinstance(root, dict):
        raise ValueError(
            "Pipeline YAML must be a mapping at the top level — fix the YAML "
            "syntax first before using AI explain/fix/modify"
        )

    def mask(category: str, block) -> bool:
        return _mask_block(block, category) if isinstance(block, dict) else False

    changed = False
    changed |= mask("source", root.get("source"))
    changed |= mask("serializer", root.get("serializer_in"))
    changed |= mask("serializer", root.get("serializer_out"))
    changed |= mask("sink", root.get("sink"))      # backward-compat singular sink
    changed |= mask("sink", root.get("dlq"))
    for sink in root.get("sinks") or []:
        if not isinstance(sink, dict):
            continue
        changed |= mask("sink", sink)
        changed |= mask("serializer", sink.get("serializer_out"))
        for transform in sink.get("transforms") or []:
            changed |= mask("transform", transform)
    for transform in root.get("transforms") or []:
        changed |= mask("transform", transform)
    changed |= _mask_alert_webhooks(root.get("alerts") or [])
    # Recurse into any remaining top-level mappings/lists for secret keys or URL userinfo
    _handled_keys = {
        "source", "serializer_in", "serializer_out", "sink", "dlq",
        "sinks", "transforms", "alerts",
    }
    for key, value in list(root.items()):
        if key in _handled_keys:
            continue
        if isinstance(value, (dict, list)):
            changed |= _mask_nested(value)
        elif isinstance(value, str) and "${" not in value:
            if _is_secret_key(key):
                root[key] = _MASK_VALUE
                changed = True
            elif (stripped := _strip_url_userinfo(value)) is not None:
                root[key] = stripped
                changed = True

    if not changed:
        return yaml_text
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)


def _restore_redacted_secrets(original_yaml: str, candidate_yaml: str) -> tuple[str, list[str]]:
    """Restore original inline secret values where the LLM preserved ``***redacted***``.

    Returns ``(restored_yaml, remaining_redacted_fields)`` where
    ``remaining_redacted_fields`` lists dotted paths that still contain
    ``***redacted***`` because no matching original value could be found.
    """
    if not candidate_yaml or _MASK_VALUE not in candidate_yaml:
        return candidate_yaml, []
    try:
        cand_data = yaml.safe_load(candidate_yaml)
    except yaml.YAMLError:
        # LLMs sometimes emit unquoted ``***redacted***`` which YAML treats as
        # an alias indicator (``*``). Quote bare occurrences and retry parsing.
        import re as _re
        quoted_candidate = _re.sub(
            r"(?<=[:\s-])\*\*\*redacted\*\*\*(?=[\s,#\]\}]|$)",
            "'***redacted***'",
            candidate_yaml,
        )
        try:
            cand_data = yaml.safe_load(quoted_candidate)
        except yaml.YAMLError:
            return candidate_yaml, ["yaml"]
    if not isinstance(cand_data, dict):
        return candidate_yaml, ["yaml"]

    try:
        orig_data = yaml.safe_load(original_yaml) if original_yaml else None
    except yaml.YAMLError:
        orig_data = None

    orig_root = (
        orig_data["pipeline"]
        if isinstance(orig_data, dict) and isinstance(orig_data.get("pipeline"), dict)
        else orig_data
    )
    cand_wrapped = isinstance(cand_data.get("pipeline"), dict)
    cand_root = cand_data["pipeline"] if cand_wrapped else cand_data

    restored_any = False
    remaining: list[str] = []

    def _walk(cand_node: object, orig_node: object, path: str) -> object:
        nonlocal restored_any
        if isinstance(cand_node, dict):
            orig_dict = orig_node if isinstance(orig_node, dict) else {}
            for key, val in list(cand_node.items()):
                child_path = f"{path}.{key}" if path else str(key)
                cand_node[key] = _walk(val, orig_dict.get(key), child_path)
            return cand_node
        if isinstance(cand_node, list):
            orig_list = orig_node if isinstance(orig_node, list) else []
            for idx, item in enumerate(cand_node):
                child_path = f"{path}[{idx}]"
                matched_orig = None
                if idx < len(orig_list):
                    matched_orig = orig_list[idx]
                elif isinstance(item, dict) and "type" in item:
                    matched_orig = next(
                        (
                            o for o in orig_list
                            if isinstance(o, dict) and o.get("type") == item.get("type")
                        ),
                        None,
                    )
                cand_node[idx] = _walk(item, matched_orig, child_path)
            return cand_node
        if isinstance(cand_node, str) and _MASK_VALUE in cand_node:
            if isinstance(orig_node, str) and _MASK_VALUE not in orig_node:
                restored_any = True
                return orig_node
            remaining.append(path or "yaml")
        return cand_node

    _walk(cand_root, orig_root if isinstance(orig_root, dict) else {}, "")
    if restored_any:
        return yaml.safe_dump(cand_data, default_flow_style=False, sort_keys=False), remaining
    return candidate_yaml, remaining


# ── A10: per-call audit log + optional ai_usage persistence ────────────────


def _audit_ai_call(
    request: Request,
    mode: str,
    cfg: dict,
    result: _AiResult | None,
    duration_s: float,
    error: BaseException | None = None,
    *,
    retried: bool = False,
) -> None:
    """Emit one audit line per AI call: who (client host), what (mode,
    provider, model), cost (tokens when the SDK reported them), duration,
    and outcome. The log line is always emitted; the ai_usage DB row is
    gated by the TRAM_AI_AUDIT feature flag (default on). ``retried`` marks
    the second attempt of a fix-mode validate-and-retry pass (A7)."""
    client = request.client.host if request.client else ""
    provider = cfg["provider"]
    model = _resolve_model(cfg)
    tokens_in = result.tokens_in if result else None
    tokens_out = result.tokens_out if result else None
    ok = error is None
    extra = {
        "mode": mode,
        "client": client,
        "provider": provider,
        "model": model,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "duration_s": round(duration_s, 3),
        "ok": ok,
        "retried": retried,
    }
    if ok:
        logger.info("AI call completed", extra=extra)
    else:
        logger.warning("AI call failed", extra=extra, exc_info=error)
    db = getattr(request.app.state, "db", None)
    if db is not None and ai_audit_enabled():
        try:
            db.append_ai_usage(
                ts=datetime.now(UTC).isoformat(),
                mode=mode, client=client, provider=provider, model=model,
                tokens_in=tokens_in, tokens_out=tokens_out, ok=ok,
                schema_version=schema_version(),
            )
        except Exception:
            # Audit persistence must never break the AI call itself.
            logger.exception("Failed to persist AI usage row")


async def _run_ai_call(request: Request, mode: str, system: str, user: str,
                       max_tokens: int, cfg: dict, *, retried: bool = False) -> _AiResult:
    """Execute one AI call off the event loop and audit it (A10). Raises the
    underlying exception on failure — callers convert it to HTTPException.
    ``retried`` marks the second attempt of a fix-mode validate-and-retry pass
    (A7) in the audit line."""
    started = time.monotonic()
    try:
        result = await asyncio.to_thread(_call_ai, system, user, max_tokens, cfg)
    except Exception as exc:
        _audit_ai_call(request, mode, cfg, None, time.monotonic() - started, error=exc, retried=retried)
        raise
    _audit_ai_call(request, mode, cfg, result, time.monotonic() - started, retried=retried)
    return result


@router.get("/api/ai/status", tags=["ai"])
async def ai_status(request: Request) -> dict:
    """Returns whether AI assist is configured."""
    db = getattr(request.app.state, "db", None)
    cfg = _get_ai_cfg(db)
    enabled = _ai_is_configured(cfg)
    return {
        "enabled": enabled,
        "provider": cfg["provider"] if enabled else None,
        "model": _resolve_model(cfg) if enabled else None,
        "schema_version": schema_version(),
    }


@router.get("/api/ai/config", tags=["ai"])
async def ai_get_config(request: Request) -> dict:
    """Return current AI configuration (API key masked)."""
    db = getattr(request.app.state, "db", None)
    cfg = _get_ai_cfg(db)
    api_key = cfg["api_key"]
    return {
        "provider": cfg["provider"],
        "enabled": _ai_is_configured(cfg),
        "api_key_set": bool(api_key),
        "api_key_hint": f"…{api_key[-4:]}" if len(api_key) >= 4 else ("set" if api_key else ""),
        "model": cfg["model"],
        "base_url": cfg["base_url"],
        "source": "db" if (db and db.get_setting("ai.api_key")) else "env",
    }


class _AiConfigBody(BaseModel):
    """Validated /api/ai/config request body. ``str | None`` fields reject
    non-string JSON values (booleans, numbers) instead of ``str()`` coercion;
    only an explicit JSON ``null`` clears a stored setting."""

    provider: str | None = None
    api_key: str | None = None
    model: str | None = None
    base_url: str | None = None


@router.post("/api/ai/config", tags=["ai"])
async def ai_save_config(request: Request) -> dict:
    """Persist AI configuration to the DB (overrides env vars).

    Three-state semantics per field (absent/blank = keep, value = set,
    explicit null = clear):

    - absent OR blank (``""``): no change — a blank `api_key` (which older
      UIs sent whenever the password field was left empty) never deletes a
      DB-stored key, and untouched fields are never overwritten.
    - a non-empty value: validated (``provider`` and ``base_url``) and stored.
    - explicit JSON ``null``: clears the setting (delete_setting), reverting
      to the env-var / default. Use this to deliberately clear a stored key,
      provider, model, or base URL without editing the DB by hand.

    The whole body is validated before anything is persisted, so a rejected
    field leaves earlier fields untouched (no partial saves).
    """
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    body = await request.json()
    try:
        data = _AiConfigBody.model_validate(body)
    except ValidationError as exc:
        fields = ", ".join(
            str(err["loc"][0]) if err["loc"] else "body"
            for err in exc.errors()
        )
        raise HTTPException(
            status_code=400,
            detail=f"Invalid AI config: {fields} must be strings or null",
        ) from exc

    # Validate everything first — no DB writes yet, so a 400 mid-way can never
    # leave earlier fields saved.
    actions: list[tuple[str, str | None]] = []  # (setting, value); None = clear
    for field, setting in (
        ("provider", "ai.provider"),
        ("api_key", "ai.api_key"),
        ("model", "ai.model"),
        ("base_url", "ai.base_url"),
    ):
        if field not in data.model_fields_set:
            continue                      # absent → keep (no change)
        value = getattr(data, field)
        if value is None:
            actions.append((setting, None))  # explicit null → clear
            continue
        value = value.strip()
        if not value:
            continue                      # blank → keep (no change)
        if field == "provider":
            if value not in _AI_PROVIDERS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown AI provider: {value!r} — must be one of {', '.join(_AI_PROVIDERS)}",
                )
        if field == "base_url":
            # A11: reject bad schemes/allowlist violations at save time so the
            # operator hears about them here, not on the first AI call.
            if problem := _base_url_problem(value):
                raise HTTPException(status_code=400, detail=problem)
            if allowed := _allowed_base_urls():
                if not _base_url_allowed(value, allowed):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "base_url not allowed by TRAM_AI_ALLOWED_BASE_URLS: "
                            f"{value!r} — it must match the origin and directory "
                            f"boundary of one of {allowed}"
                        ),
                    )
        actions.append((setting, value))

    # Security (W0.3): if provider or base_url changes and api_key was not
    # explicitly re-supplied, clear any DB-stored api_key so it cannot be
    # exfiltrated to a newly configured endpoint.
    current_cfg = _get_ai_cfg(db)
    action_map = dict(actions)

    # Security (Q11): validate Bedrock model IDs before persisting anything.
    effective_provider = (
        action_map["ai.provider"]
        if "ai.provider" in action_map and action_map["ai.provider"] is not None
        else current_cfg["provider"]
    )
    if effective_provider == "bedrock":
        model_to_check = (
            action_map["ai.model"]
            if "ai.model" in action_map
            else current_cfg["model"]
        )
        if model_to_check:
            try:
                _validate_bedrock_model(model_to_check)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    api_key_supplied = "ai.api_key" in action_map and action_map["ai.api_key"] is not None
    api_key_already_cleared = "ai.api_key" in action_map and action_map["ai.api_key"] is None
    provider_changed = (
        "ai.provider" in action_map
        and (action_map["ai.provider"] or "") != current_cfg["provider"]
    )
    base_url_changed = (
        "ai.base_url" in action_map
        and (action_map["ai.base_url"] or "") != current_cfg["base_url"]
    )
    if (
        (provider_changed or base_url_changed)
        and not api_key_supplied
        and not api_key_already_cleared
        and db.get_setting("ai.api_key")
    ):
        actions.append(("ai.api_key", None))

    # Persist the validated body in one pass.
    for setting, value in actions:
        if value is None:
            db.delete_setting(setting)
        else:
            db.set_setting(setting, value)
    return {"ok": True}


@router.post("/api/ai/test", tags=["ai"])
async def ai_test(request: Request) -> dict:
    """Send a minimal test prompt to verify the AI provider config is working."""
    db  = getattr(request.app.state, "db", None)
    cfg = _get_ai_cfg(db)
    if not _ai_is_configured(cfg):
        raise HTTPException(status_code=503, detail="AI assist not configured — set API key in Settings → AI")
    try:
        # Run the blocking SDK/urllib call in a worker thread so the event
        # loop stays responsive for all other API traffic (A1). The audit
        # wrapper (A10) also records the call with mode="test".
        reply = await _run_ai_call(
            request, "test",
            "You are a helpful assistant.",
            "Reply with exactly: OK",
            max_tokens=10, cfg=cfg,
        )
        return {"ok": True, "reply": reply.text, "provider": cfg["provider"], "model": _resolve_model(cfg)}
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail="AI provider test failed; check server logs for details",
        ) from exc


@router.post("/api/ai/suggest", tags=["ai"])
async def ai_suggest(request: Request) -> dict:
    """Generate YAML or explain a dry-run error using an LLM."""
    db  = getattr(request.app.state, "db", None)
    cfg = _get_ai_cfg(db)
    if not _ai_is_configured(cfg):
        raise HTTPException(status_code=503, detail="AI assist not configured — set API key in Settings → AI")

    body = await request.json()
    mode = body.get("mode", "generate")

    prompt = body.get("prompt", "")

    # Redaction fails closed: unparseable/malformed YAML is a client error
    # (400) — never send raw, possibly secret-bearing text to the provider.
    redacted_yaml: str | None = None
    if mode in ("explain", "fix", "modify"):
        try:
            redacted_yaml = _redact_yaml(body.get("yaml", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    if mode == "generate":
        plugins = body.get("plugins", {})
        system = _GENERATE_SYSTEM.format(
            pipeline_structure = _PIPELINE_STRUCTURE,
            connector_schema   = build_ai_context(prompt, plugins),
        )
        # A6: ground generation in the bundled template library when one
        # matches the prompt (bounded — never grows the prompt unboundedly).
        # N3: template YAML is redacted before embedding (operator-dropped
        # templates can carry real secrets); unredactable templates are
        # dropped, never sent verbatim.
        template_examples = build_template_examples(
            _redact_template_examples(await _bundled_templates(request)), prompt
        )
        if template_examples:
            system += "\n\n" + template_examples
        system += "\n\n" + build_task_guidance(prompt)
        try:
            return await _run_yaml_with_retry(request, cfg, system, prompt, mode="generate")
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail="AI provider request failed; check server logs for details",
            ) from exc

    elif mode == "explain":
        user = (
            f"TRAM pipeline YAML:\n{redacted_yaml}\n\n"
            f"Dry-run error: {body.get('error', '')}\n\n"
            "Explain in 2-3 sentences what is wrong and how to fix it."
        )
        try:
            explanation = await _run_ai_call(
                request, "explain",
                "You are a helpful TRAM pipeline configuration assistant. "
                "Be concise and actionable.",
                user, max_tokens=300, cfg=cfg,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail="AI provider request failed; check server logs for details",
            ) from exc
        return {"explanation": explanation.text}

    elif mode == "fix":
        plugins = body.get("plugins", {})
        system = _GENERATE_SYSTEM.format(
            pipeline_structure = _PIPELINE_STRUCTURE,
            connector_schema   = build_ai_context(redacted_yaml + " " + body.get("error", ""), plugins),
        ) + "\nFix the provided YAML to resolve the error. Output ONLY valid TRAM pipeline YAML — no prose, no markdown fences."
        system += "\n\n" + build_task_guidance(
            redacted_yaml + " " + body.get("error", "")
        )
        user = (
            f"TRAM pipeline YAML:\n{redacted_yaml}\n\n"
            f"Error to fix: {body.get('error', '')}"
        )
        try:
            # A7: validate the reply and retry at most once when it is invalid.
            res = await _run_fix_with_retry(request, cfg, system, user)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail="AI provider request failed; check server logs for details",
            ) from exc
        restored, redacted_fields = _restore_redacted_secrets(body.get("yaml", ""), res["yaml"])
        if restored != res["yaml"]:
            res["yaml"] = restored
            issues = await asyncio.to_thread(_validate_yaml, restored)
            res["issues"] = issues
            res["valid"] = not issues
        res["redacted_fields"] = redacted_fields
        return res

    elif mode == "modify":
        plugins = body.get("plugins", {})
        system = _GENERATE_SYSTEM.format(
            pipeline_structure = _PIPELINE_STRUCTURE,
            connector_schema   = build_ai_context(redacted_yaml + " " + body.get("instruction", ""), plugins),
        ) + "\nModify the provided YAML per the user instruction. Output ONLY the complete modified TRAM pipeline YAML — no prose, no markdown fences."
        system += "\n\n" + build_task_guidance(
            redacted_yaml + " " + body.get("instruction", "")
        )
        user = (
            f"Existing pipeline YAML:\n{redacted_yaml}\n\n"
            f"Instruction: {body.get('instruction', '')}"
        )
        try:
            res = await _run_yaml_with_retry(request, cfg, system, user, mode="modify")
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail="AI provider request failed; check server logs for details",
            ) from exc
        restored, redacted_fields = _restore_redacted_secrets(body.get("yaml", ""), res["yaml"])
        if restored != res["yaml"]:
            res["yaml"] = restored
            issues = await asyncio.to_thread(_validate_yaml, restored)
            res["issues"] = issues
            res["valid"] = not issues
        res["redacted_fields"] = redacted_fields
        return res

    elif mode == "triage":
        # B1: explain a failed run from its run-history row. The run context
        # (counters, error, grouped skip reasons) is joined with the pipeline
        # YAML server-side; redaction (A4) is applied before anything reaches
        # the provider.
        run_id = body.get("run_id", "")
        if not run_id:
            raise HTTPException(status_code=400, detail="mode 'triage' requires a run_id")
        controller = getattr(request.app.state, "controller", None)
        if controller is None:
            raise HTTPException(status_code=503, detail="Run history not available")
        run = controller.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        run_dict = run.to_dict()
        auth_ctx = getattr(request.state, "auth_context", None)
        allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
        if allowed_pipes is not None:
            from tram.api.auth import pipeline_allowed
            pname = run_dict.get("pipeline") or ""
            if not pname or not pipeline_allowed(pname, allowed_pipes):
                raise HTTPException(
                    status_code=403,
                    detail=f"Forbidden: API key not scoped for pipeline '{pname}'",
                )
        redacted_yaml = _triage_pipeline_yaml(controller, run_dict.get("pipeline") or "")
        context = _build_triage_context(run_dict, redacted_yaml)
        system = (
            "You are a TRAM run-diagnostics assistant. Given the failure "
            "context of one pipeline run, explain what went wrong and what to "
            "check next. Be concise and actionable. Base your answer ONLY on "
            "the data provided — never invent errors, configuration, or next "
            "steps not supported by the context."
        )
        user = (
            f"Run failure context:\n{context}\n\n"
            "Explain in 3-5 sentences what caused this outcome and what the "
            "operator should check next."
        )
        try:
            result = await _run_ai_call(request, "triage", system, user, max_tokens=500, cfg=cfg)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail="AI provider request failed; check server logs for details",
            ) from exc
        return {
            "explanation": result.text,
            "run_id": run_dict.get("run_id"),
            "pipeline": run_dict.get("pipeline"),
            "status": run_dict.get("status"),
        }

    raise HTTPException(status_code=400, detail=f"Unknown mode: {mode!r}")


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@router.post("/api/ai/suggest/stream", tags=["ai"])
async def ai_suggest_stream(request: Request) -> StreamingResponse:
    """SSE streaming variant of ``POST /api/ai/suggest`` (W3.2).

    Enforces the exact same configuration, SSRF/allowlist, and fail-closed
    secret-redaction guards before opening the event stream. Emits:
      - ``event: status`` (progress phase updates)
      - ``event: chunk``  (incremental text chunks for live UI preview)
      - ``event: result`` (final validated payload matching ``/api/ai/suggest``)
      - ``event: error``  (if provider call fails mid-stream)
      - ``event: done``
    """
    db = getattr(request.app.state, "db", None)
    cfg = _get_ai_cfg(db)
    if not _ai_is_configured(cfg):
        raise HTTPException(
            status_code=503,
            detail="AI assist not configured — set API key in Settings → AI",
        )

    body = await request.json()
    mode = body.get("mode", "generate")
    if mode not in ("generate", "explain", "fix", "modify", "triage"):
        raise HTTPException(status_code=400, detail=f"Unknown mode: {mode!r}")

    # Fail-closed redaction before opening the SSE stream.
    if mode in ("explain", "fix", "modify"):
        try:
            _redact_yaml(body.get("yaml", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _event_stream():
        yield _sse_event("status", {"phase": "calling_ai", "mode": mode})
        try:
            class _ReplayRequest:
                def __init__(self, orig: Request, payload: dict) -> None:
                    self.app = orig.app
                    self.client = orig.client
                    self.headers = orig.headers
                    self.state = orig.state
                    self._payload = payload

                async def json(self) -> dict:
                    return self._payload

            result = await ai_suggest(_ReplayRequest(request, body))  # type: ignore[arg-type]
            text = result.get("yaml") or result.get("explanation") or ""
            if text:
                lines = text.splitlines(keepends=True)
                for i in range(0, len(lines), 4):
                    if await request.is_disconnected():
                        return
                    yield _sse_event("chunk", {"text": "".join(lines[i : i + 4])})
            yield _sse_event("result", result)
            yield _sse_event("done", {"ok": True})
        except HTTPException as exc:
            yield _sse_event("error", {"status": exc.status_code, "detail": str(exc.detail)})
            yield _sse_event("done", {"ok": False})
        except Exception as exc:
            _diag_logger.warning("AI stream request failed", extra={"error": str(exc)}, exc_info=True)
            yield _sse_event(
                "error",
                {"status": 502, "detail": "AI provider request failed; check server logs for details"},
            )
            yield _sse_event("done", {"ok": False})

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
