"""Audit log query router (admin-only)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
async def list_audit_logs(
    request: Request,
    actor: str | None = Query(None, description="Filter by exact actor identifier"),
    resource_type: str | None = Query(None, description="Filter by resource type"),
    resource_id: str | None = Query(None, description="Filter by resource ID"),
    method: str | None = Query(None, description="Filter by HTTP method"),
    since: str | None = Query(None, description="ISO-8601 lower bound timestamp"),
    until: str | None = Query(None, description="ISO-8601 upper bound timestamp"),
    limit: int = Query(100, ge=1, le=500, description="Page size"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
) -> dict[str, Any]:
    """Return paginated immutable audit log entries (newest first)."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="Database is required for audit logs")
    return db.get_audit_logs(
        actor=actor,
        resource_type=resource_type,
        resource_id=resource_id,
        method=method,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
