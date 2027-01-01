"""Run history endpoints."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from tram.api.run_history_view import _outcome_from_status, _queued_run_to_dict, read_view

router = APIRouter(prefix="/api")


def _csv_safe(value):
    """Neutralize spreadsheet formula injection in a CSV cell (review §3.17).

    Excel/LibreOffice execute cells that begin with ``=``, ``+``, ``-`` or
    ``@`` as formulas. Run data (notably ``error`` and ``pipeline`` strings)
    can be attacker-influenced, so prefix those leading characters with ``'``
    to force text interpretation. Non-string cells (ints, None, lists) pass
    through untouched.
    """
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


_CSV_FIELDNAMES: tuple[str, ...] = (
    "run_id",
    "pipeline",
    "status",
    "outcome",
    "started_at",
    "finished_at",
    "records_in",
    "records_out",
    "records_skipped",
    "records_failed",
    "bytes_in",
    "bytes_out",
    "dlq_count",
    "dlq_succeeded",
    "dlq_failed",
    "disposition",
    "spool",
    "error",
    "errors",
    "node",
)


@router.get("/runs")
async def list_runs(
    request: Request,
    pipeline: str | None = Query(None, description="Filter by pipeline name"),
    status: str | None = Query(None, description="Filter by status (success/failed/partial/aborted)"),
    limit: int = Query(100, ge=1, le=1000, description="Maximum records to return"),
    offset: int = Query(0, ge=0, description="Records to skip (for pagination)"),
    from_dt: datetime | None = Query(None, description="Only runs started at or after this ISO timestamp"),
    format: Literal["json", "csv"] | None = Query(None, description="Response format (json or csv)"),
):
    """List run history with optional filtering and pagination.

    E.2 (§8.1): queued manual runs (non-terminal queued_runs rows) are merged
    into the listing, shaped like ``RunResult.to_dict()``. The merge is
    offset-aware: queued rows occupy the front of the virtual page stream
    (requested_at DESC), so each queued run appears exactly once across pages
    and the count endpoint stays consistent with the listing.
    """
    # Run timestamps from the daemon are stored in UTC.
    if from_dt and from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=UTC)
    elif from_dt:
        from_dt = from_dt.astimezone(UTC)

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    db = getattr(request.app.state, "db", None)
    controller = request.app.state.controller
    if db is not None:
        rows = read_view(db, scope=allowed_pipes, pipeline=pipeline, status=status,
                         from_dt=from_dt, limit=limit, offset=offset)
    else:
        # No durable queue or recorded outcome with the in-memory manager.
        kwargs = {"allowed_pipelines": allowed_pipes} if allowed_pipes is not None else {}
        runs = controller.get_runs(pipeline_name=pipeline, status=status, limit=limit,
                                   offset=offset, from_dt=from_dt, **kwargs)
        rows = [r.to_dict() for r in runs]
        for row in rows:
            row["outcome"] = _outcome_from_status(row.get("status"))

    if format == "csv":
        if not rows:
            csv_content = ""
        else:
            buf = io.StringIO()
            writer = csv.DictWriter(
                buf, fieldnames=_CSV_FIELDNAMES, extrasaction="ignore"
            )
            writer.writeheader()
            writer.writerows(
                {key: _csv_safe(value) for key, value in row.items()} for row in rows
            )
            csv_content = buf.getvalue()

        return StreamingResponse(
            iter([csv_content]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=runs.csv"},
        )

    return rows


@router.get("/runs/count")
async def count_runs(
    request: Request,
    pipeline: str | None = Query(None, description="Filter by pipeline name"),
    status: str | None = Query(None, description="Filter by status (success/failed/partial/aborted/queued)"),
    from_dt: datetime | None = Query(None, description="Count runs started at or after this ISO timestamp"),
):
    """Total run count for the current list filters (honest pagination UI).

    Mirrors the /api/runs WHERE clause, plus the queued-run merge so the
    count matches what the listing shows. Returns ``{"total": null}`` when
    no persistence is configured — the UI falls back to its has-more
    heuristic there. Registered before /runs/{run_id} so "count" is not
    captured as a run id.
    """
    # Normalize exactly as for the listing.
    if from_dt and from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=UTC)
    elif from_dt:
        from_dt = from_dt.astimezone(UTC)

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    db = getattr(request.app.state, "db", None)
    if db is None:
        controller = getattr(request.app.state, "controller", None)
        manager = getattr(controller, "manager", None)
        if isinstance(getattr(manager, "_pipelines", None), dict):
            kwargs = {"allowed_pipelines": allowed_pipes} if allowed_pipes is not None else {}
            in_mem_runs = controller.get_runs(pipeline_name=pipeline, status=status, limit=None,
                                              offset=0, from_dt=from_dt, **kwargs)
            return {"total": len(in_mem_runs)}
        return {"total": None}

    return {"total": read_view(db, scope=allowed_pipes, pipeline=pipeline,
                               status=status, from_dt=from_dt)}


@router.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request) -> dict:
    """Get a single run result by run_id.

    E.2 (§8.1): falls back to the queued-run view when run history misses, so a
    queued (or dispatching) run is retrievable before it ever lands in history.

    V18-06 (§8): the history shape is extended additively with ``state``,
    ``generation``, ``attempts[]`` (attempt_id, state, worker_id,
    started/finished) from the ledger, plus ``outcome`` and the
    per-sink/dlq/spool/failed counters where recorded. Old keys are unchanged;
    the full API reshape is V18-09.
    """
    controller = request.app.state.controller
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    detail = controller.get_run_detail(run_id)
    if detail is not None:
        if allowed_pipes is not None:
            from tram.api.auth import pipeline_allowed
            pname = detail.get("pipeline_name") or detail.get("pipeline") or ""
            if pname and not pipeline_allowed(pname, allowed_pipes):
                raise HTTPException(
                    status_code=403,
                    detail=f"Forbidden: API key not scoped for pipeline '{pname}'",
                )
        return detail
    db = getattr(request.app.state, "db", None)
    if db is not None:
        row = next(
            (r for r in db.get_queued_run_view() if r["run_id"] == run_id),
            None,
        )
        if row is not None:
            if allowed_pipes is not None:
                from tram.api.auth import pipeline_allowed
                pname = row.get("pipeline_name") or ""
                if pname and not pipeline_allowed(pname, allowed_pipes):
                    raise HTTPException(
                        status_code=403,
                        detail=f"Forbidden: API key not scoped for pipeline '{pname}'",
                    )
            payload = _queued_run_to_dict(row)
            context = controller.get_run_ledger_context(run_id)
            payload["state"] = "queued"
            payload["generation"] = context["generation"]
            payload["outcome"] = context["outcome"]
            payload["attempts"] = context["attempts"]
            return payload
    raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")


@router.get("/daemon/status")
async def daemon_status(request: Request) -> dict:
    """Scheduler state, active streams, next scheduled runs."""
    scheduler = request.app.state.scheduler
    data = dict(scheduler.get_scheduler_status())
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import filter_worker_for_scope, pipeline_allowed

        data["active_streams"] = [
            p for p in (data.get("active_streams") or [])
            if pipeline_allowed(p, allowed_pipes)
        ]
        data["scheduled_jobs"] = [
            job for job in (data.get("scheduled_jobs") or [])
            if job.get("pipeline") and pipeline_allowed(job["pipeline"], allowed_pipes)
        ]
        if isinstance(data.get("workers"), list):
            data["workers"] = [
                filter_worker_for_scope(w, allowed_pipes) if isinstance(w, dict) else w
                for w in data["workers"]
            ]
    return data


@router.post("/daemon/stop")
async def daemon_stop(request: Request) -> dict:
    """Graceful shutdown."""
    import asyncio

    async def _shutdown():
        await asyncio.sleep(0.5)
        import os
        import signal
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_shutdown())
    return {"status": "shutting down"}
