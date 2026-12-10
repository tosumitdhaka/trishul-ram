"""API key management router: list, create, upload, and revoke scoped RBAC keys."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from tram.api.auth import generate_api_key, hash_api_key

router = APIRouter(prefix="/api/keys", tags=["keys"])

_SHA256_HASH_RE = re.compile(r"^sha256\$[0-9a-f]{64}$")
_SAFE_KEY_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class CreateKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    role: Literal["viewer", "operator", "admin"] = "viewer"
    allowed_pipelines: list[str] | None = None
    expires_in_days: int | None = Field(None, ge=1, le=3650)
    expires_at: str | None = None


class UploadKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    key: str | None = Field(None, min_length=16)
    key_hash: str | None = None
    role: Literal["viewer", "operator", "admin"] = "viewer"
    allowed_pipelines: list[str] | None = None
    expires_in_days: int | None = Field(None, ge=1, le=3650)
    expires_at: str | None = None


def _require_db(request: Request):
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="Database is required for API key management")
    return db


def _resolve_expires_at(expires_in_days: int | None, expires_at: str | None) -> str | None:
    if expires_at is not None:
        try:
            dt = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid expires_at timestamp: {exc}") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.isoformat()
    if expires_in_days is not None:
        return (datetime.now(UTC) + timedelta(days=expires_in_days)).isoformat()
    return None


def _actor_from_request(request: Request) -> str | None:
    ctx = getattr(request.state, "auth_context", None)
    return getattr(ctx, "actor", None)


@router.get("")
async def list_keys(
    request: Request,
    include_revoked: bool = Query(False, description="Include revoked keys in response"),
) -> dict[str, Any]:
    """List API key metadata (never returns plaintext keys or hashes)."""
    db = _require_db(request)
    keys = db.list_api_keys(include_revoked=include_revoked)
    return {"keys": keys, "count": len(keys)}


@router.post("", status_code=201)
async def create_key(body: CreateKeyRequest, request: Request) -> dict[str, Any]:
    """Create a new scoped API key. Plaintext ``key`` is returned only once."""
    if not _SAFE_KEY_NAME_RE.match(body.name):
        raise HTTPException(
            status_code=422,
            detail="Key name must match [A-Za-z0-9._-]{1,128}",
        )
    db = _require_db(request)
    expires_at = _resolve_expires_at(body.expires_in_days, body.expires_at)
    raw_key, key_prefix, key_hash = generate_api_key()
    try:
        meta = db.create_api_key(
            name=body.name,
            key_hash=key_hash,
            key_prefix=key_prefix,
            role=body.role,
            allowed_pipelines=body.allowed_pipelines,
            created_by=_actor_from_request(request),
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**meta, "key": raw_key}


@router.post("/upload", status_code=201)
async def upload_key(body: UploadKeyRequest, request: Request) -> dict[str, Any]:
    """Import an existing API key (plaintext or ``sha256$<hex>`` hash)."""
    if not _SAFE_KEY_NAME_RE.match(body.name):
        raise HTTPException(
            status_code=422,
            detail="Key name must match [A-Za-z0-9._-]{1,128}",
        )
    if body.key is None and body.key_hash is None:
        raise HTTPException(
            status_code=422,
            detail="Either 'key' or 'key_hash' must be provided",
        )
    if body.key is not None:
        key_hash = hash_api_key(body.key)
        key_prefix = body.key[:8] if len(body.key) >= 16 else "imported"
    else:
        assert body.key_hash is not None
        if not _SHA256_HASH_RE.match(body.key_hash):
            raise HTTPException(
                status_code=422,
                detail="key_hash must use format 'sha256$<64-hex-chars>'",
            )
        key_hash = body.key_hash
        key_prefix = "imported"

    db = _require_db(request)
    expires_at = _resolve_expires_at(body.expires_in_days, body.expires_at)
    try:
        meta = db.create_api_key(
            name=body.name,
            key_hash=key_hash,
            key_prefix=key_prefix,
            role=body.role,
            allowed_pipelines=body.allowed_pipelines,
            created_by=_actor_from_request(request),
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return meta


@router.delete("/{name}")
async def revoke_key(name: str, request: Request) -> dict[str, Any]:
    """Immediately revoke an API key by name."""
    db = _require_db(request)
    revoked = db.revoke_api_key(name)
    if not revoked:
        raise HTTPException(status_code=404, detail=f"Active API key '{name}' not found")
    return {"ok": True, "name": name, "revoked": True}
