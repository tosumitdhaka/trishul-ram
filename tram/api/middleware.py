"""API security middleware: API key authentication, RBAC, audit log, and rate limiting."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
import uuid
from collections import deque
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from tram.api import auth as _auth
from tram.api.auth import (
    ROLE_ADMIN,
    AuthContext,
    extract_pipeline_scope_target,
    hash_api_key,
    infer_audit_resource,
    pipeline_allowed,
    required_role_for_request,
    role_allows,
)
from tram.core.config import AppConfig
from tram.metrics.registry import INTERNAL_AUTH_TOTAL

if TYPE_CHECKING:
    from starlette.requests import Request

logger = logging.getLogger(__name__)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SENSITIVE_QUERY_KEYS = frozenset({"token", "ticket", "api_key", "key", "password", "secret", "auth"})


def _has_db_users(db) -> bool:
    """Return True when DB-backed password users exist (mirrors auth._browser_auth_available)."""
    if db is None:
        return False
    has_password_users = getattr(db, "has_password_users", None)
    if not callable(has_password_users):
        return False
    try:
        return bool(has_password_users())
    except Exception:
        return False


def _has_db_api_keys(db) -> bool:
    """Return True when active DB-backed API keys exist."""
    if db is None:
        return False
    has_active = getattr(db, "has_active_api_keys", None)
    if not callable(has_active):
        return False
    try:
        return bool(has_active())
    except Exception:
        return False


def _is_key_expired(expires_at: str | None) -> bool:
    """Return True if *expires_at* ISO timestamp is in the past or unparseable (fail-closed)."""
    if not expires_at:
        return False
    try:
        dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt <= datetime.now(UTC)
    except Exception:
        return True


def _redacted_audit_summary(request: Request) -> dict | None:
    """Build redacted request summary metadata for audit_log (never includes secrets)."""
    qp = {}
    for k, v in request.query_params.items():
        lowered = k.lower()
        if any(tok in lowered for tok in _SENSITIVE_QUERY_KEYS):
            qp[k] = "***redacted***"
        else:
            qp[k] = v
    summary: dict = {}
    if qp:
        summary["query"] = qp
    if request.client and request.client.host:
        summary["remote"] = request.client.host
    return summary or None


def _record_audit_safe(
    db,
    *,
    auth_ctx: AuthContext,
    method: str,
    path: str,
    status_code: int,
    request_id: str,
    summary: dict | None,
) -> None:
    if db is None:
        return
    record_fn = getattr(db, "record_audit_log", None)
    if not callable(record_fn):
        return
    resource_type, resource_id = infer_audit_resource(path)
    try:
        record_fn(
            actor=auth_ctx.actor,
            role=auth_ctx.role,
            method=method,
            path=path,
            resource_type=resource_type,
            resource_id=resource_id,
            status_code=status_code,
            request_id=request_id,
            summary=summary,
        )
    except Exception as exc:
        logger.warning("Failed to record audit log entry: %s", exc)


class APIKeyMiddleware(BaseHTTPMiddleware):
    """Require X-API-Key header or browser Bearer token for protected endpoints.

    Supports legacy single-key ``TRAM_API_KEY`` (admin, unrestricted),
    DB-backed scoped RBAC API keys (``viewer`` / ``operator`` / ``admin`` with
    optional ``allowed_pipelines``), and browser session Bearer tokens.
    Also records immutable ``audit_log`` rows for mutating HTTP requests.
    """

    EXEMPT = {
        "/api/health",
        "/api/ready",
        "/agent/health",
        "/agent/ready",
        "/metrics",
        "/",
        "/api/auth/login",
        "/favicon.ico",
        "/docs",
        "/redoc",
        "/openapi.json",
    }
    EXEMPT_PREFIX = ("/webhooks/", "/ui", "/ui-next", "/ui-legacy")
    INTERNAL_PREFIX = ("/api/internal/",)

    def __init__(self, app, internal_prefixes=None) -> None:
        super().__init__(app)
        self._settings = AppConfig.from_env()
        raw_mode = os.environ.get("TRAM_INTERNAL_AUTH_MODE")
        if raw_mode is None:
            self._explicit_mode: str | None = None
            self._mode = "warn"
        else:
            mode_lower = raw_mode.lower()
            if mode_lower not in ("off", "warn", "enforce"):
                logger.warning(
                    "Invalid TRAM_INTERNAL_AUTH_MODE=%r — falling back to 'warn'",
                    raw_mode,
                )
                self._explicit_mode = "warn"
                self._mode = "warn"
            else:
                self._explicit_mode = mode_lower
                self._mode = mode_lower
        self._internal_prefixes = (
            tuple(internal_prefixes) if internal_prefixes else self.INTERNAL_PREFIX
        )

    def _effective_mode(self, *, has_auth: bool) -> str:
        """Resolve effective internal auth mode."""
        if self._explicit_mode is not None:
            return self._explicit_mode
        return "enforce" if has_auth else "warn"

    def _is_internal(self, path: str) -> bool:
        return any(path.startswith(p) for p in self._internal_prefixes)

    def _log_internal_auth_failure(self, path: str, request: Request, *, bearer: bool = False) -> None:
        credential = "bearer token" if bearer else "API key"
        remote = request.client.host if request.client else "unknown"
        logger.warning(
            "Internal endpoint request with missing or invalid %s",
            credential,
            extra={"path": path, "remote": remote},
        )

    def _record_internal_auth(self, verdict: str, mode: str | None = None) -> None:
        eff_mode = mode if mode is not None else self._mode
        if eff_mode == "off":
            return
        action = "allowed" if verdict == "valid" else (
            "rejected" if eff_mode == "enforce" else "warned"
        )
        INTERNAL_AUTH_TOTAL.labels(mode=eff_mode, verdict=verdict, action=action).inc()

    def _authenticate_api_key(
        self,
        raw_key: str | None,
        *,
        settings,
        db,
    ) -> AuthContext | None:
        if not raw_key:
            return None
        # 1. Legacy single-admin TRAM_API_KEY
        if settings.api_key and hmac.compare_digest(
            raw_key.encode("latin-1"), settings.api_key.encode()
        ):
            return AuthContext(
                actor="api_key:legacy",
                role=ROLE_ADMIN,
                auth_type="legacy_key",
                allowed_pipelines=None,
            )
        # 2. DB-backed scoped RBAC API key
        if db is not None:
            lookup_fn = getattr(db, "lookup_api_key_by_hash", None)
            if callable(lookup_fn):
                try:
                    key_hash = hash_api_key(raw_key)
                    rec = lookup_fn(key_hash)
                    if rec and hmac.compare_digest(key_hash, rec["key_hash"]):
                        if _is_key_expired(rec.get("expires_at")):
                            return None
                        touch_fn = getattr(db, "touch_api_key_last_used", None)
                        if callable(touch_fn):
                            try:
                                touch_fn(rec["name"])
                            except Exception:
                                pass
                        allowed = rec.get("allowed_pipelines")
                        return AuthContext(
                            actor=f"key:{rec['name']}",
                            role=rec.get("role", "viewer"),
                            auth_type="api_key",
                            allowed_pipelines=tuple(allowed) if allowed is not None else None,
                            key_name=rec["name"],
                        )
                except Exception:
                    return None
        return None

    async def dispatch(self, request: Request, call_next):
        app = request.scope.get("app")
        app_state = getattr(app, "state", None)
        settings = getattr(app_state, "config", None) or self._settings
        db = getattr(app_state, "db", None)

        has_api_key = bool(settings.api_key)
        has_db_keys = _has_db_api_keys(db)
        has_browser_auth = bool(settings.auth_users) or _has_db_users(db)
        has_auth = has_api_key or has_db_keys or has_browser_auth

        path = request.url.path
        method = request.method.upper()
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        is_internal = self._is_internal(path)
        is_exempt = path in self.EXEMPT or any(path.startswith(p) for p in self.EXEMPT_PREFIX)
        should_audit = (
            method in _MUTATING_METHODS
            and db is not None
            and not is_internal
            and not any(path.startswith(p) for p in self.EXEMPT_PREFIX)
            and path.rstrip("/") != "/api/auth/ws-ticket"
        )

        # No auth configured at all — dev/backward-compatible mode
        if not has_auth:
            auth_ctx = AuthContext(actor="anonymous", role=ROLE_ADMIN, auth_type="anonymous")
            request.state.auth_context = auth_ctx
            response = await call_next(request)
            if should_audit and not getattr(request.state, "audit_recorded", False):
                _record_audit_safe(
                    db,
                    auth_ctx=auth_ctx,
                    method=method,
                    path=path,
                    status_code=response.status_code,
                    request_id=request_id,
                    summary=_redacted_audit_summary(request),
                )
            return response

        if is_exempt:
            request.state.auth_context = AuthContext(
                actor="anonymous", role=ROLE_ADMIN, auth_type="anonymous"
            )
            response = await call_next(request)
            if should_audit and path == "/api/auth/login":
                _record_audit_safe(
                    db,
                    auth_ctx=request.state.auth_context,
                    method=method,
                    path=path,
                    status_code=response.status_code,
                    request_id=request_id,
                    summary=_redacted_audit_summary(request),
                )
            return response

        mode = self._effective_mode(has_auth=has_auth)
        auth_ctx: AuthContext | None = None

        # 1. Machine-to-machine: X-API-Key header
        key = request.headers.get("X-API-Key")
        if has_api_key or has_db_keys:
            auth_ctx = self._authenticate_api_key(key, settings=settings, db=db)
            if auth_ctx is not None:
                if is_internal:
                    self._record_internal_auth("valid", mode)

        # 2. Browser session: Bearer token (env auth_users OR DB-backed users)
        if auth_ctx is None and has_browser_auth:
            token = _auth.extract_bearer(request)
            verified = _auth.verify_token(token) if token else None
            if verified:
                claims = _auth.verify_token_claims(token)
                if claims is not None:
                    allowed = claims.get("allowed_pipelines")
                    auth_ctx = AuthContext(
                        actor=f"user:{claims['username']}",
                        role=claims.get("role", ROLE_ADMIN),
                        auth_type="bearer",
                        allowed_pipelines=tuple(allowed) if allowed is not None else None,
                    )
                else:
                    username = verified if isinstance(verified, str) else "user"
                    auth_ctx = AuthContext(
                        actor=f"user:{username}",
                        role=ROLE_ADMIN,
                        auth_type="bearer",
                        allowed_pipelines=None,
                    )
                if is_internal:
                    self._record_internal_auth("valid", mode)

        # 3. Internal surface rollout mode handling
        if auth_ctx is None and is_internal:
            if has_api_key:
                self._record_internal_auth("invalid" if key else "missing", mode)
            else:
                self._record_internal_auth(
                    "invalid" if request.headers.get("Authorization") else "missing",
                    mode,
                )
            if mode == "enforce":
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
            if mode == "warn":
                self._log_internal_auth_failure(
                    path, request, bearer=not has_api_key
                )
            request.state.auth_context = AuthContext(
                actor="internal:unauthenticated",
                role=ROLE_ADMIN,
                auth_type="anonymous",
            )
            return await call_next(request)

        if auth_ctx is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)

        request.state.auth_context = auth_ctx

        # 4. RBAC role enforcement
        if is_internal:
            if not (
                auth_ctx.auth_type == "legacy_key"
                or (role_allows(auth_ctx.role, ROLE_ADMIN) and auth_ctx.allowed_pipelines is None)
            ):
                return JSONResponse(
                    {"detail": "Forbidden: internal endpoint requires unrestricted admin privileges"},
                    status_code=403,
                )
        else:
            req_role = required_role_for_request(method, path)
            if not role_allows(auth_ctx.role, req_role):
                if should_audit:
                    _record_audit_safe(
                        db,
                        auth_ctx=auth_ctx,
                        method=method,
                        path=path,
                        status_code=403,
                        request_id=request_id,
                        summary=_redacted_audit_summary(request),
                    )
                return JSONResponse(
                    {"detail": f"Forbidden: requires '{req_role}' role"},
                    status_code=403,
                )

            # 5. Per-pipeline key scoping enforcement
            if auth_ctx.allowed_pipelines is not None:
                target_pipeline = extract_pipeline_scope_target(
                    method, path, request.query_params
                )
                if target_pipeline is not None and not pipeline_allowed(
                    target_pipeline, auth_ctx.allowed_pipelines
                ):
                    if should_audit:
                        _record_audit_safe(
                            db,
                            auth_ctx=auth_ctx,
                            method=method,
                            path=path,
                            status_code=403,
                            request_id=request_id,
                            summary=_redacted_audit_summary(request),
                        )
                    return JSONResponse(
                        {
                            "detail": (
                                f"Forbidden: API key not scoped for pipeline '{target_pipeline}'"
                            )
                        },
                        status_code=403,
                    )

        response = await call_next(request)
        if should_audit and not getattr(request.state, "audit_recorded", False):
            _record_audit_safe(
                db,
                auth_ctx=auth_ctx,
                method=method,
                path=path,
                status_code=response.status_code,
                request_id=request_id,
                summary=_redacted_audit_summary(request),
            )
        return response


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window rate limiter for /api/* and /webhooks/ endpoints."""

    def __init__(
        self,
        app,
        rate_limit: int = 0,
        window_seconds: int = 60,
        max_tracked_ips: int = 10_000,
    ) -> None:
        super().__init__(app)
        self._rate_limit = rate_limit
        self._window = window_seconds
        self._evict_after = max(window_seconds * 2, 60)
        self._max_tracked_ips = max(1, max_tracked_ips)
        self._windows: dict[str, deque] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_seen: dict[str, float] = {}
        self._inflight: dict[str, int] = {}

    async def dispatch(self, request: Request, call_next):
        if self._rate_limit <= 0:
            return await call_next(request)

        path = request.url.path
        if path.startswith("/api/internal/"):
            return await call_next(request)
        if not path.startswith(("/api/", "/webhooks/")):
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"

        if client_ip not in self._locks:
            self._locks[client_ip] = asyncio.Lock()
        self._inflight[client_ip] = self._inflight.get(client_ip, 0) + 1

        try:
            async with self._locks[client_ip]:
                now = time.monotonic()

                if client_ip not in self._windows:
                    self._windows[client_ip] = deque()

                window = self._windows[client_ip]

                cutoff = now - self._window
                while window and window[0] < cutoff:
                    window.popleft()

                if len(window) >= self._rate_limit:
                    return JSONResponse(
                        {"detail": "Too Many Requests"},
                        status_code=429,
                        headers={"Retry-After": str(self._window)},
                    )

                window.append(now)
                self._last_seen[client_ip] = now
        finally:
            remaining = self._inflight.get(client_ip, 0) - 1
            if remaining > 0:
                self._inflight[client_ip] = remaining
            else:
                self._inflight.pop(client_ip, None)
            self._evict_if_large()

        return await call_next(request)

    def _evict_if_large(self) -> None:
        if len(self._windows) <= 500:
            return
        cutoff = time.monotonic() - self._evict_after
        stale = [
            ip
            for ip in list(self._locks)
            if self._inflight.get(ip, 0) == 0 and self._last_seen.get(ip, 0) < cutoff
        ]
        for ip in stale:
            self._locks.pop(ip, None)
            self._windows.pop(ip, None)
            self._last_seen.pop(ip, None)

        overflow = len(self._windows) - self._max_tracked_ips
        if overflow > 0:
            evictable = sorted(
                (
                    (self._last_seen.get(ip, 0.0), ip)
                    for ip in list(self._locks)
                    if self._inflight.get(ip, 0) == 0
                ),
            )
            for _, ip in evictable[:overflow]:
                self._locks.pop(ip, None)
                self._windows.pop(ip, None)
                self._last_seen.pop(ip, None)


SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self' http: https: ws: wss:; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    ),
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach baseline browser security headers to every HTTP response."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response
