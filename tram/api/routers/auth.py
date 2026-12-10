"""Auth router: login / logout / me / change-password endpoints."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from tram.api.auth import (
    ROLE_ADMIN,
    create_token,
    create_ws_ticket,
    extract_bearer,
    hash_password,
    parse_users,
    pipeline_allowed,
    verify_hashed_password,
    verify_password,
    verify_token,
    verify_token_claims,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class WsTicketRequest(BaseModel):
    pipeline: str


def _resolve_password(username: str, password: str, config, db) -> bool:
    """Verify password: DB hash overrides env-var credentials."""
    if db is not None:
        stored_hash = db.get_password_hash(username)
        if stored_hash is not None:
            return verify_hashed_password(password, stored_hash)
    if not config.auth_users:
        return False
    return verify_password(username, password, parse_users(config.auth_users))


def _browser_auth_available(config, db) -> bool:
    """Return True when browser auth is configured via env users or DB-backed users."""
    if bool(config.auth_users):
        return True
    if db is None:
        return False
    has_password_users = getattr(db, "has_password_users", None)
    if not callable(has_password_users):
        return False
    try:
        return bool(has_password_users())
    except Exception:
        return False


@router.post("/login")
async def login(body: LoginRequest, request: Request):
    config = request.app.state.config
    db = getattr(request.app.state, "db", None)
    if not _browser_auth_available(config, db):
        raise HTTPException(403, "User auth not configured (TRAM_AUTH_USERS not set)")
    if not await asyncio.to_thread(_resolve_password, body.username, body.password, config, db):
        raise HTTPException(401, "Invalid credentials")
    token = create_token(body.username)
    return {"token": token, "username": body.username}


@router.get("/me")
async def me(request: Request):
    config = request.app.state.config
    db = getattr(request.app.state, "db", None)
    if not _browser_auth_available(config, db):
        raise HTTPException(403, "User auth not configured (TRAM_AUTH_USERS not set)")
    token = extract_bearer(request)
    claims = verify_token_claims(token) if token else None
    if not claims:
        raise HTTPException(401, "Not authenticated")
    return {
        "username": claims["username"],
        "role": claims.get("role", "admin"),
        "allowed_pipelines": claims.get("allowed_pipelines"),
    }


def _any_auth_configured(config, db) -> bool:
    from tram.api.middleware import _has_db_api_keys

    has_api_key = bool(getattr(config, "api_key", "")) if config is not None else False
    browser_auth = _browser_auth_available(config, db) if config is not None else False
    return has_api_key or browser_auth or _has_db_api_keys(db)


@router.get("/session")
async def session_info(request: Request) -> dict:
    """Return unified session & RBAC context across all auth modes (v1.12.0)."""
    config = getattr(request.app.state, "config", None)
    db = getattr(request.app.state, "db", None)
    browser_auth_enabled = _browser_auth_available(config, db) if config is not None else False

    auth_ctx = getattr(request.state, "auth_context", None)
    if auth_ctx is None:
        if _any_auth_configured(config, db):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {
            "authenticated": False,
            "auth_mode": "anonymous",
            "actor": "anonymous",
            "username": None,
            "role": ROLE_ADMIN,
            "allowed_pipelines": None,
            "browser_auth_enabled": browser_auth_enabled,
        }

    auth_mode = getattr(auth_ctx, "auth_type", "anonymous") or "anonymous"
    actor = getattr(auth_ctx, "actor", "anonymous") or "anonymous"
    role = getattr(auth_ctx, "role", ROLE_ADMIN) or ROLE_ADMIN
    allowed = getattr(auth_ctx, "allowed_pipelines", None)
    username = (
        actor[len("user:"):]
        if auth_mode == "bearer" and actor.startswith("user:")
        else None
    )
    return {
        "authenticated": auth_mode != "anonymous",
        "auth_mode": auth_mode,
        "actor": actor,
        "username": username,
        "role": role,
        "allowed_pipelines": list(allowed) if allowed is not None else None,
        "browser_auth_enabled": browser_auth_enabled,
    }


@router.post("/ws-ticket")
async def issue_ws_ticket(body: WsTicketRequest, request: Request) -> dict:
    """Mint a short-lived (30s) HMAC-signed WebSocket ticket bound to a pipeline."""
    pipeline = body.pipeline.strip()
    if not pipeline:
        raise HTTPException(status_code=422, detail="pipeline is required")

    auth_ctx = getattr(request.state, "auth_context", None)
    if auth_ctx is None:
        config = getattr(request.app.state, "config", None)
        db = getattr(request.app.state, "db", None)
        if _any_auth_configured(config, db):
            raise HTTPException(status_code=401, detail="Unauthorized")
        actor = "anonymous"
        role = ROLE_ADMIN
        allowed_pipelines = None
    else:
        actor = auth_ctx.actor
        role = auth_ctx.role
        allowed_pipelines = auth_ctx.allowed_pipelines

    if allowed_pipelines is not None:
        if pipeline == "*" or not pipeline_allowed(pipeline, allowed_pipelines):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: API key not scoped for pipeline '{pipeline}'",
            )

    ttl = 30
    ticket = create_ws_ticket(
        actor=actor,
        role=role,
        allowed_pipelines=allowed_pipelines,
        pipeline=pipeline,
        ttl=ttl,
    )
    return {"ticket": ticket, "pipeline": pipeline, "expires_in": ttl}


@router.post("/change-password")
async def change_password(body: ChangePasswordRequest, request: Request):
    config = request.app.state.config
    db = getattr(request.app.state, "db", None)
    if not _browser_auth_available(config, db):
        raise HTTPException(403, "User auth not configured")
    # Require a valid session token
    token = extract_bearer(request)
    username = verify_token(token) if token else None
    if not username:
        raise HTTPException(401, "Not authenticated")
    # Verify current password
    if not await asyncio.to_thread(_resolve_password, username, body.current_password, config, db):
        raise HTTPException(401, "Current password is incorrect")
    if len(body.new_password) < 6:
        raise HTTPException(400, "New password must be at least 6 characters")
    if db is None:
        raise HTTPException(503, "Password change requires a database (TRAM_DB_URL)")
    new_hash = await asyncio.to_thread(hash_password, body.new_password)
    await asyncio.to_thread(db.set_password_hash, username, new_hash)
    return {"ok": True, "username": username}
