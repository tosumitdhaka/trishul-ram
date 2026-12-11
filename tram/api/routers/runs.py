"""Run history endpoints."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text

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


def _queued_run_to_dict(row: dict) -> dict:
    """Shape a queued_runs row exactly like RunResult.to_dict() (E.2 §8.1).

    ``started_at`` = the queue request time; ``finished_at`` stays None (the
    request is not a completed run). ``status`` renders as "queued" for both
    queued and dispatching rows — the run is not running until dispatched.
    """
    return {
        "run_id": row["run_id"],
        "pipeline": row["pipeline_name"],
        "status": "queued",
        "started_at": row["requested_at"].isoformat(),
        "finished_at": None,
        "records_in": 0,
        "records_out": 0,
        "records_skipped": 0,
        "bytes_in": 0,
        "bytes_out": 0,
        "dlq_count": 0,
        "error": None,
        "errors": [],
        "node": None,
        "records_failed": 0,
        "dlq_succeeded": 0,
        "dlq_failed": 0,
        "disposition": {},
        "spool": {},
    }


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


def _outcome_from_status(status: str | None) -> str | None:
    """Derive the outcome-domain value from a run status when the recorded
    ``run_history.outcome`` column is absent (pre-M2 rows / in-memory mode).

    Identical to ``get_run_detail``'s fallback: the outcome domain is
    ``success | partial | failed | aborted``; anything else (legacy ``error``
    statuses, ``queued``) carries no outcome.
    """
    if status in ("success", "partial", "failed", "aborted"):
        return status
    return None


def _attach_outcomes(rows: list[dict], db) -> None:
    """Attach the recorded ``run_history.outcome`` to listing rows (V18-09).

    One page-scoped query (the controller's ``get_runs`` returns RunResult
    objects that carry status but not the recorded outcome column). Rows
    without a recorded outcome fall back to the status-derived value; queued
    rows (no history row) carry ``None``.
    """
    if not rows:
        return
    recorded: dict[str, str] = {}
    if db is not None:
        run_ids = [row["run_id"] for row in rows if row.get("status") != "queued"]
        if run_ids:
            placeholders = ",".join(f":rid_{i}" for i in range(len(run_ids)))
            params = {f"rid_{i}": rid for i, rid in enumerate(run_ids)}
            with db._engine.connect() as conn:  # noqa: SLF001
                found = conn.execute(
                    text(
                        "SELECT run_id, outcome FROM run_history "
                        f"WHERE run_id IN ({placeholders})"
                    ),
                    params,
                ).mappings().fetchall()
            recorded = {r["run_id"]: r["outcome"] for r in found if r["outcome"]}
    for row in rows:
        outcome = recorded.get(row["run_id"])
        row["outcome"] = outcome if outcome is not None else _outcome_from_status(row.get("status"))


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
    # Normalize naive from_dt to UTC at the parameter boundary: the queued-row
    # comparison below mixes aware/naive datetimes otherwise (TypeError → 500).
    if from_dt and from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=UTC)

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
    else:
        pipeline_allowed = None

    db = getattr(request.app.state, "db", None)
    if db is not None:
        queued_rows = [
            _queued_run_to_dict(run)
            for run in db.get_queued_run_view()
            if (pipeline is None or run["pipeline_name"] == pipeline)
            and (allowed_pipes is None or pipeline_allowed(run["pipeline_name"], allowed_pipes))
            and (status is None or status == "queued")
            and (from_dt is None or run["requested_at"] >= from_dt)
        ]
        # Virtual total order: queued rows first, then history rows. This page
        # is the [offset, offset+limit) slice of that order: queued rows take
        # their slots up front, and the history fetch shifts forward by the
        # number of queued rows the client has already consumed.
        queued_rows.sort(key=lambda r: r["started_at"] or "", reverse=True)
        queued_count = len(queued_rows)
        queued_slice = queued_rows[min(offset, queued_count):min(offset + limit, queued_count)]
        db_offset = max(0, offset - queued_count)
        db_limit = limit - len(queued_slice)
    else:
        queued_slice = []
        db_offset = offset
        db_limit = limit

    controller = request.app.state.controller
    if allowed_pipes is not None:
        if pipeline is not None and not pipeline_allowed(pipeline, allowed_pipes):
            rows = []
        elif db_limit <= 0:
            rows = []
        else:
            # Fetch candidate runs and apply pipeline_allowed before slicing
            # so pagination and CSV export only include authorized pipelines.
            fetch_limit = max(db_offset + db_limit, 1000)
            all_runs = controller.get_runs(
                pipeline_name=pipeline,
                status=status,
                limit=fetch_limit,
                offset=0,
                from_dt=from_dt,
            )
            filtered_runs = [
                r for r in all_runs if pipeline_allowed(r.pipeline_name, allowed_pipes)
            ]
            rows = [r.to_dict() for r in filtered_runs[db_offset:db_offset + db_limit]]
    else:
        runs = controller.get_runs(
            pipeline_name=pipeline,
            status=status,
            limit=db_limit,
            offset=db_offset,
            from_dt=from_dt,
        )
        rows = [r.to_dict() for r in runs]

    # Merge queued runs before serialization so CSV export inherits them too
    # (finished_at: None renders empty).
    if queued_slice:
        rows = [*rows, *queued_slice]
        rows.sort(key=lambda r: r["started_at"] or "", reverse=True)

    # V18-09: expose the recorded run_history.outcome on every listing row.
    # PARTIAL runs surface as their own status ("partial") and outcome here —
    # never folded into "error" (the pipeline-level status mapping in the
    # controller is a separate surface).
    _attach_outcomes(rows, getattr(request.app.state, "db", None))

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
    # Same boundary normalization as the listing (naive from_dt → 500 in the
    # aware/naive queued-row comparison otherwise).
    if from_dt and from_dt.tzinfo is None:
        from_dt = from_dt.replace(tzinfo=UTC)

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
    else:
        pipeline_allowed = None

    db = getattr(request.app.state, "db", None)
    if db is None:
        controller = getattr(request.app.state, "controller", None)
        manager = getattr(controller, "manager", None)
        if isinstance(getattr(manager, "_pipelines", None), dict):
            if allowed_pipes is not None and pipeline is not None and not pipeline_allowed(pipeline, allowed_pipes):
                return {"total": 0}
            in_mem_runs = controller.get_runs(
                pipeline_name=pipeline,
                status=status,
                limit=100_000,
                offset=0,
                from_dt=from_dt,
            )
            if allowed_pipes is not None:
                in_mem_runs = [r for r in in_mem_runs if pipeline_allowed(r.pipeline_name, allowed_pipes)]
            return {"total": len(in_mem_runs)}
        return {"total": None}

    where = "WHERE 1=1"
    params: dict = {}
    if pipeline:
        where += " AND pipeline_name = :pipeline_name"
        params["pipeline_name"] = pipeline
    if status:
        where += " AND status = :status"
        params["status"] = status
    if from_dt:
        where += " AND started_at >= :from_dt"
        params["from_dt"] = from_dt.isoformat()
    # TramDB exposes no count API; the engine is the only handle (L4: minimal,
    # router-confined addition).
    with db._engine.connect() as conn:  # noqa: SLF001
        if allowed_pipes is not None:
            grouped = conn.execute(
                text(f"SELECT pipeline_name, COUNT(*) FROM run_history {where} GROUP BY pipeline_name"),
                params,
            ).fetchall()
            total = sum(int(cnt) for pname, cnt in grouped if pipeline_allowed(pname, allowed_pipes))
        else:
            total = conn.execute(text(f"SELECT COUNT(*) FROM run_history {where}"), params).scalar_one()

    # Queued runs are merged into the listing — count them the same way.
    queued = [
        run for run in db.get_queued_run_view()
        if (pipeline is None or run["pipeline_name"] == pipeline)
        and (allowed_pipes is None or pipeline_allowed(run["pipeline_name"], allowed_pipes))
        and (status is None or status == "queued")
        and (from_dt is None or run["requested_at"] >= from_dt)
    ]
    return {"total": total + len(queued)}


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
