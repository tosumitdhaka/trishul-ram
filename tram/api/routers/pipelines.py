"""Pipeline CRUD + lifecycle endpoints."""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from tram.api.routers._errors import internal_error_detail
from tram.api.routers._stream_views import build_placement_view
from tram.core.exceptions import (
    ConfigError,
    PipelineAlreadyExistsError,
    PipelineNotFoundError,
    StaleLeaderError,
)
from tram.pipeline.controller import ExecutorOverloadError, QueueCapacityError
from tram.pipeline.linter import lint
from tram.pipeline.loader import load_pipeline_from_yaml, scan_pipeline_dir

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pipelines")


class RegisterRequest(BaseModel):
    yaml_text: str | None = None


class BulkPipelineRequest(BaseModel):
    names: list[str]


_GRAPH_TARGET_ALLOWLIST: tuple[str, ...] = (
    "topic",
    "topics",
    "path",
    "webhook_path",
    "queue",
    "stream",
    "channel",
    "subject",
    "table",
    "index",
    "bucket",
    "prefix",
)


def _sanitize_graph_target(raw: str) -> str:
    """Strip credentials (userinfo) and query/fragment strings from a graph target."""
    value = raw.strip()
    if not value:
        return ""
    if "://" in value:
        try:
            parts = urlsplit(value)
            if parts.scheme and parts.netloc:
                host = parts.hostname or ""
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                port = f":{parts.port}" if parts.port is not None else ""
                return urlunsplit((parts.scheme, f"{host}{port}", parts.path, "", ""))
        except ValueError:
            scheme, rest = value.split("://", 1)
            authority, sep, tail = rest.partition("/")
            if "@" in authority:
                authority = authority.rsplit("@", 1)[1]
            authority = authority.split("?", 1)[0].split("#", 1)[0]
            tail = tail.split("?", 1)[0].split("#", 1)[0]
            return f"{scheme}://{authority}{sep}{tail}".strip()
    if "?" in value:
        value = value.split("?", 1)[0]
    if "#" in value:
        value = value.split("#", 1)[0]
    slash_idx = value.find("/")
    head = value if slash_idx == -1 else value[:slash_idx]
    if "@" in head:
        cleaned_head = head.rsplit("@", 1)[1]
        value = cleaned_head if slash_idx == -1 else f"{cleaned_head}{value[slash_idx:]}"
    return value.strip()


def _extract_connector_targets(connector) -> list[tuple[str, str]]:
    """Extract allowlist-only (connector_type, sanitized_target) pairs from a source or sink."""
    if connector is None:
        return []
    if hasattr(connector, "model_dump"):
        data = connector.model_dump()
    elif isinstance(connector, dict):
        data = connector
    else:
        return []
    conn_type = str(data.get("type") or "")
    if not conn_type:
        return []
    targets: list[tuple[str, str]] = []
    for key in _GRAPH_TARGET_ALLOWLIST:
        val = data.get(key)
        if isinstance(val, str):
            sanitized = _sanitize_graph_target(val)
            if sanitized:
                targets.append((conn_type, sanitized))
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str):
                    sanitized = _sanitize_graph_target(item)
                    if sanitized:
                        targets.append((conn_type, sanitized))
    return targets


# ── Dry run ────────────────────────────────────────────────────────────────


@router.post("/dry-run")
async def dry_run_pipeline(request: Request) -> dict:
    """Validate pipeline YAML wiring without performing any I/O."""
    content_type = request.headers.get("content-type", "")
    if "yaml" in content_type or "text" in content_type or "plain" in content_type:
        yaml_text = (await request.body()).decode("utf-8")
    else:
        body = await request.json()
        yaml_text = body.get("yaml_text", "")

    if not yaml_text:
        raise HTTPException(status_code=400, detail="Request body must contain YAML text")

    try:
        config = load_pipeline_from_yaml(yaml_text)
    except ConfigError as exc:
        return {"valid": False, "issues": [str(exc)]}

    from tram.pipeline.executor import PipelineExecutor
    result = PipelineExecutor().dry_run(config)
    lint_findings = lint(config)
    # Issue #85: lint errors (e.g. an unbound filter condition) are
    # registration-rejecting — surface them as dry-run issues too, so the
    # dry-run endpoint agrees with registration.
    errors = [finding.message for finding in lint_findings if finding.severity == "error"]
    if errors:
        result["issues"] = list(result.get("issues", [])) + errors
        result["valid"] = False
    warnings = [finding.message for finding in lint_findings if finding.severity == "warning"]
    if warnings:
        result["warnings"] = warnings
    return result


# ── List / Register ────────────────────────────────────────────────────────


@router.get("")
async def list_pipelines(request: Request) -> list[dict]:
    """List all registered pipelines with their current status."""
    controller = request.app.state.controller
    states = controller.list_all()
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        states = [s for s in states if pipeline_allowed(s.name, allowed_pipes)]
    rows = [state.to_dict() for state in states]
    # E.2 (§8.1): each pipeline gains a `queued_run` field when a non-terminal
    # queued run exists. One join against get_queued_run_view — never a
    # per-pipeline DB hit.
    db = getattr(request.app.state, "db", None)
    if db is not None:
        queued_by_pipeline: dict[str, dict] = {}
        for run in db.get_queued_run_view():
            queued_by_pipeline.setdefault(run["pipeline_name"], run)
        for row in rows:
            queued = queued_by_pipeline.get(row["name"])
            row["queued_run"] = (
                {
                    "run_id": queued["run_id"],
                    "requested_at": queued["requested_at"].isoformat(),
                    "expires_at": queued["expires_at"].isoformat(),
                }
                if queued is not None
                else None
            )
    else:
        for row in rows:
            row["queued_run"] = None
    return rows


@router.post("", status_code=status.HTTP_201_CREATED)
async def register_pipeline(request: Request) -> dict:
    """Register a new pipeline from YAML text in request body."""
    controller = request.app.state.controller

    content_type = request.headers.get("content-type", "")
    if "yaml" in content_type or "text" in content_type or "plain" in content_type:
        yaml_text = (await request.body()).decode("utf-8")
    else:
        body = await request.json()
        yaml_text = body.get("yaml_text", "")

    if not yaml_text:
        raise HTTPException(status_code=400, detail="Request body must contain YAML text")

    try:
        config = load_pipeline_from_yaml(yaml_text)
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        if not pipeline_allowed(config.name, allowed_pipes):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: API key not scoped for pipeline '{config.name}'",
            )

    # Issue #85: registration-time lint — deterministic validation failures
    # (e.g. a filter condition referencing the unbound `record` name) reject
    # the registration instead of producing 100% record loss at run time.
    error_findings = [f for f in lint(config) if f.severity == "error"]
    if error_findings:
        detail = "; ".join(f"[{f.rule_id}] {f.message}" for f in error_findings)
        raise HTTPException(status_code=400, detail=detail)

    try:
        state = controller.register(config, yaml_text=yaml_text, source="api")
    except PipelineAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    return state.to_dict()


# ── Dependency graph & bulk operations (MUST stay above GET /{name}) ───────


@router.get("/graph")
async def get_pipeline_graph(request: Request) -> dict:
    """Return pipeline dependency graph derived via allowlist-only target matching."""
    controller = request.app.state.controller
    states = controller.list_all()
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        states = [s for s in states if pipeline_allowed(s.config.name, allowed_pipes)]

    nodes: list[dict] = []
    sources_by_key: dict[tuple[str, str], list[str]] = {}
    sink_targets_by_pipeline: dict[str, list[tuple[str, str]]] = {}

    for state in states:
        cfg = state.config
        nodes.append({
            "name": cfg.name,
            "status": state.status,
            "schedule_type": cfg.schedule.type,
            "source_type": cfg.source.type,
            "sink_types": [s.type for s in cfg.sinks],
        })
        for conn_type, target in _extract_connector_targets(cfg.source):
            sources_by_key.setdefault((conn_type, target), []).append(cfg.name)
        sink_targets: list[tuple[str, str]] = []
        for sink in cfg.sinks:
            sink_targets.extend(_extract_connector_targets(sink))
        sink_targets_by_pipeline[cfg.name] = sink_targets

    edges: list[dict] = []
    seen_edges: set[tuple[str, str, str, str]] = set()
    for from_name, sink_targets in sink_targets_by_pipeline.items():
        for conn_type, target in sink_targets:
            for to_name in sources_by_key.get((conn_type, target), []):
                if to_name == from_name:
                    continue
                key = (from_name, to_name, conn_type, target)
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                edges.append({
                    "from": from_name,
                    "to": to_name,
                    "via_type": conn_type,
                    "target": target,
                })

    return {"nodes": nodes, "edges": edges}


@router.post("/bulk/{action}")
async def bulk_pipeline_action(
    action: Literal["start", "stop", "restart", "delete"],
    body: BulkPipelineRequest,
    request: Request,
) -> dict:
    """Execute a lifecycle action across 1..50 unique pipelines with partial-failure reporting."""
    seen: set[str] = set()
    unique_names: list[str] = []
    for raw_name in body.names:
        cleaned = raw_name.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_names.append(cleaned)

    if not (1 <= len(unique_names) <= 50):
        raise HTTPException(
            status_code=422,
            detail="names must contain between 1 and 50 unique pipeline names",
        )

    controller = request.app.state.controller
    # Fail fast on HA standby before mutating any pipeline (503 via global handler)
    assert_leader = getattr(controller, "assert_leader", None)
    if callable(assert_leader):
        assert_leader()

    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    actor = getattr(auth_ctx, "actor", "anonymous") if auth_ctx is not None else "anonymous"
    role = getattr(auth_ctx, "role", "admin") if auth_ctx is not None else "admin"
    db = getattr(request.app.state, "db", None)
    record_audit = getattr(db, "record_audit_log", None) if db is not None else None
    request_id = getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID")

    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
    else:
        pipeline_allowed = None

    results: list[dict] = []
    succeeded = 0
    failed = 0

    for name in unique_names:
        item_status_code = 200
        if allowed_pipes is not None and not pipeline_allowed(name, allowed_pipes):
            failed += 1
            item_status_code = 403
            item = {
                "name": name,
                "ok": False,
                "detail": f"Forbidden: API key not scoped for pipeline '{name}'",
            }
            results.append(item)
        else:
            try:
                controller.get(name)
                if action == "start":
                    st = controller.start_pipeline(name)
                    item = {"name": name, "ok": True, "status": st}
                elif action == "stop":
                    controller.stop_pipeline(name)
                    item = {"name": name, "ok": True, "status": "stopped"}
                elif action == "restart":
                    controller.restart_pipeline(name)
                    item = {"name": name, "ok": True, "status": "restarting"}
                else:  # delete
                    controller.delete(name)
                    item = {"name": name, "ok": True, "status": "deleted"}
                succeeded += 1
                results.append(item)
            except StaleLeaderError:
                raise
            except PipelineNotFoundError as exc:
                failed += 1
                item_status_code = 404
                item = {"name": name, "ok": False, "detail": str(exc)}
                results.append(item)
            except Exception as exc:
                failed += 1
                item_status_code = 500
                item = {
                    "name": name,
                    "ok": False,
                    "detail": internal_error_detail(
                        logger, exc, message=f"Failed to {action} pipeline"
                    ),
                }
                results.append(item)

        if callable(record_audit):
            try:
                record_audit(
                    actor=actor,
                    role=role,
                    method="POST",
                    path=f"/api/pipelines/bulk/{action}",
                    resource_type="pipelines",
                    resource_id=name,
                    status_code=item_status_code,
                    request_id=request_id,
                    summary={
                        "bulk_action": action,
                        "ok": item["ok"],
                        **({"status": item["status"]} if "status" in item else {}),
                        **({"detail": item["detail"]} if "detail" in item else {}),
                    },
                )
            except Exception as exc:
                logger.warning("Failed to record bulk audit entry for %s: %s", name, exc)

    if callable(record_audit):
        request.state.audit_recorded = True

    return {
        "action": action,
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
    }


# ── Single pipeline ────────────────────────────────────────────────────────


_FAIL_CLOSED_REDACTED_YAML = (
    "# ***redacted*** — pipeline YAML could not be parsed safely for secret masking\n"
)


def _require_admin_for_reveal_secrets(request: Request, reveal_secrets: bool) -> None:
    """Enforce ROLE_ADMIN when ``reveal_secrets=true`` is requested on read endpoints."""
    if not reveal_secrets:
        return
    auth_ctx = getattr(request.state, "auth_context", None)
    if auth_ctx is None:
        return
    from tram.api.auth import ROLE_ADMIN, role_allows
    if not role_allows(auth_ctx.role, ROLE_ADMIN):
        raise HTTPException(
            status_code=403,
            detail="Forbidden: role 'admin' required to reveal pipeline secrets",
        )


def _mask_yaml_for_read(yaml_text: str | None) -> str | None:
    """Mask inline secrets in pipeline YAML for read endpoints unless revealed.

    Fails closed: if YAML cannot be parsed safely, never returns raw unredacted YAML.
    """
    if not yaml_text:
        return yaml_text
    from tram.api.routers.ai import _redact_yaml
    try:
        return _redact_yaml(yaml_text)
    except ValueError:
        logger.warning("Failed to parse pipeline YAML for secret masking; failing closed")
        return _FAIL_CLOSED_REDACTED_YAML


@router.get("/{name}")
async def get_pipeline(
    name: str,
    request: Request,
    reveal_secrets: bool = False,
) -> dict:
    _require_admin_for_reveal_secrets(request, reveal_secrets)
    controller = request.app.state.controller
    try:
        state = controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    row = state.to_detail_dict()
    if not reveal_secrets and row.get("yaml"):
        row["yaml"] = _mask_yaml_for_read(row["yaml"])
    # E.2 (§8.1): detail view carries the queued run (if any).
    db = getattr(request.app.state, "db", None)
    if db is not None:
        queued = db.get_active_queued_run_for_pipeline(name)
        row["queued_run"] = (
            {
                "run_id": queued["run_id"],
                "requested_at": queued["requested_at"].isoformat(),
                "expires_at": queued["expires_at"].isoformat(),
            }
            if queued is not None
            else None
        )
    else:
        row["queued_run"] = None
    return row


@router.get("/{name}/placement")
async def get_pipeline_placement(name: str, request: Request) -> dict:
    controller = request.app.state.controller
    stats_store = getattr(request.app.state, "stats_store", None)
    worker_pool = getattr(controller, "_worker_pool", None)

    try:
        state = controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    placement = next(
        (item for item in controller.get_active_broadcast_placements() if item["pipeline_name"] == name),
        None,
    )
    if placement is not None:
        live_items = None
        if worker_pool is not None:
            # Blocking per-worker /agent/status fan-out — off the event loop
            # (plan D.6).
            all_live = await run_in_threadpool(worker_pool.live_streams)
            live_items = [
                item
                for item in all_live
                if item.get("pipeline_name") == name
            ]
        return build_placement_view(placement, stats_store, live_items)

    # Stream pipeline without a durable placement row: single-slot synthetic
    # view from the live stats entry whenever one exists. Placement rows are
    # the source of truth after D.2 (count=1 streams included), so this path
    # mainly serves standalone mode (no worker pool ⇒ no placements) and the
    # feature-flag-off / pre-D.2 count=1 stream still running on a worker.
    # The `worker_pool is None` gate is gone — a manager-mode stream without a
    # placement row renders instead of 404ing (RCA #17, plan D.3).
    if stats_store is not None and state.config.schedule.type == "stream":
        entries = stats_store.for_pipeline(name)
        if entries:
            from tram.api.routers._stream_views import _stats_view_from_entry
            entry = entries[0]
            stats_view = _stats_view_from_entry(entry, stale=stats_store.is_stale(entry))
            slot = {
                "worker_index": 0,
                "worker_id": getattr(entry, "worker_id", None),
                "worker_url": None,
                "run_id_prefix": getattr(entry, "run_id", None),
                "current_run_id": getattr(entry, "run_id", None),
                "status": "running",
                "restart_count": 0,
                "stats": stats_view,
            }
            return {
                "pipeline_name": name,
                "placement_group_id": None,
                "status": "running",
                "target_count": 1,
                "started_at": None,
                "slot_count": 1,
                "active_slots": 1,
                "records_in": stats_view["records_in"],
                "records_out": stats_view["records_out"],
                "records_skipped": stats_view["records_skipped"],
                "dlq_count": stats_view["dlq_count"],
                "error_count": stats_view["error_count"],
                "bytes_in": stats_view["bytes_in"],
                "bytes_out": stats_view["bytes_out"],
                "records_in_per_sec": stats_view["records_in_per_sec"],
                "records_out_per_sec": stats_view["records_out_per_sec"],
                "bytes_in_per_sec": stats_view["bytes_in_per_sec"],
                "bytes_out_per_sec": stats_view["bytes_out_per_sec"],
                "slots": [slot],
            }

    raise HTTPException(status_code=404, detail=f"Pipeline '{name}' has no active broadcast placement")


@router.put("/{name}")
async def update_pipeline(name: str, request: Request) -> dict:
    """Update an existing pipeline YAML. Restarts if it was running/scheduled."""
    controller = request.app.state.controller

    try:
        existing_state = controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    content_type = request.headers.get("content-type", "")
    if "yaml" in content_type or "text" in content_type or "plain" in content_type:
        yaml_text = (await request.body()).decode("utf-8")
    else:
        body = await request.json()
        yaml_text = body.get("yaml_text", "")

    if not yaml_text:
        raise HTTPException(status_code=400, detail="Request body must contain YAML text")

    if "***redacted***" in yaml_text:
        from tram.api.routers.ai import _restore_redacted_secrets

        yaml_text, remaining = _restore_redacted_secrets(
            getattr(existing_state, "yaml_text", None) or "",
            yaml_text,
        )
        if remaining:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Cannot save pipeline with unreplaced '***redacted***' placeholder(s): "
                    + ", ".join(remaining)
                ),
            )

    try:
        config = load_pipeline_from_yaml(yaml_text)
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if config.name != name:
        raise HTTPException(
            status_code=400,
            detail=f"Pipeline name in YAML '{config.name}' does not match URL '{name}'",
        )

    error_findings = [f for f in lint(config) if f.severity == "error"]
    if error_findings:
        detail = "; ".join(f"[{f.rule_id}] {f.message}" for f in error_findings)
        raise HTTPException(status_code=400, detail=detail)

    try:
        new_state = controller.update(name, yaml_text)
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to update pipeline"),
        )

    return new_state.to_dict()


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_pipeline(name: str, request: Request) -> Response:
    controller = request.app.state.controller

    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    try:
        controller.delete(name)
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to delete pipeline"),
        )

    return Response(status_code=204)


# ── Lifecycle ──────────────────────────────────────────────────────────────


@router.post("/{name}/pause")
async def pause_pipeline(name: str, request: Request) -> dict:
    """Deprecated alias for /stop. Use POST /{name}/stop instead."""
    return await stop_pipeline(name, request)


@router.post("/{name}/resume")
async def resume_pipeline(name: str, request: Request) -> dict:
    """Deprecated alias for /start. Use POST /{name}/start instead."""
    return await start_pipeline(name, request)


@router.post("/{name}/start")
async def start_pipeline(name: str, request: Request) -> dict:
    controller = request.app.state.controller

    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    try:
        start_status = controller.start_pipeline(name)
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to start pipeline"),
        )

    state = controller.get(name)
    if start_status == "disabled":
        detail = (
            f"Pipeline '{name}' is disabled in YAML."
            + (
                " It can only be triggered manually until enabled."
                if state.config.schedule.type != "stream"
                else " Enable it in config before starting."
            )
        )
    elif start_status == "manual":
        detail = f"Pipeline '{name}' uses a manual schedule. Use Run Now instead."
    elif start_status == "already_running":
        detail = f"Pipeline '{name}' is already active."
    else:
        detail = f"Pipeline '{name}' started."

    return {"name": name, "status": start_status, "detail": detail}


@router.post("/{name}/stop")
async def stop_pipeline(name: str, request: Request) -> dict:
    controller = request.app.state.controller

    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    try:
        controller.stop_pipeline(name)
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to stop pipeline"),
        )

    return {"name": name, "status": "stopped"}


@router.post("/{name}/restart")
async def restart_pipeline(name: str, request: Request) -> dict:
    """Stop a pipeline's active execution and immediately reschedule it.

    Useful after schema/MIB changes or when a stream needs a fresh start.
    Works for both batch (interval/cron) and stream pipelines.
    """
    controller = request.app.state.controller

    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    try:
        controller.restart_pipeline(name)
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to restart pipeline"),
        )

    return {"name": name, "status": "restarting"}


@router.post("/{name}/run", status_code=status.HTTP_202_ACCEPTED)
async def trigger_run(
    name: str,
    request: Request,
    flush: bool = Query(False, description="Flush run (F.1 §5): stateful transforms emit open windows as partials and clear them from state"),
) -> dict:
    controller = request.app.state.controller

    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    try:
        result = controller.trigger_run(name, flush=flush)
    except QueueCapacityError as exc:
        # V18-08 budget rejection: the E.2 queue is at its count/byte cap —
        # capacity, not a client error or a server fault.
        raise HTTPException(status_code=503, detail=str(exc))
    except StaleLeaderError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except ExecutorOverloadError as exc:
        # V18-08: the bounded management executor is saturated — explicit
        # backpressure instead of unbounded accumulation.
        raise HTTPException(status_code=503, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=internal_error_detail(logger, exc, message="Failed to trigger run"),
        )

    # V18-09 (§8): every trigger receipt carries the lifecycle_operations row
    # id — the audit/idempotency handle for the trigger operation (op_kind
    # `trigger`). The controller no-ops (returns None) when persistence is not
    # configured. The 202 receipt keeps the legacy `name`/`status` keys.
    operation_id = controller.record_completed_lifecycle_operation(
        name, "trigger", detail="manual run triggered"
    )

    if isinstance(result, str):
        # Legacy/mocked path: a plain run_id means the run was submitted.
        return {
            "name": name,
            "status": "triggered",
            "run_id": result,
            "operation_id": operation_id,
        }

    if result.disposition == "queued":
        # E.2 (§8.1): the run is durably queued (or a dedupe-hit returning the
        # existing run_id). expires_at is the absolute TTL deadline.
        expires_at = None
        db = getattr(request.app.state, "db", None)
        if db is not None:
            row = db.get_active_queued_run_for_pipeline(name)
            if row is not None:
                expires_at = row["expires_at"].isoformat()
        return {
            "name": name,
            "status": "queued",
            "run_id": result.run_id,
            "expires_at": expires_at,
            "operation_id": operation_id,
        }

    return {
        "name": name,
        "status": "triggered",
        "run_id": result.run_id,
        "operation_id": operation_id,
    }


@router.get("/{name}/operations")
async def list_lifecycle_operations(
    name: str,
    request: Request,
    limit: int = Query(50, ge=1, le=500, description="Maximum lifecycle-operation rows to return (newest first)"),
    state: str | None = Query(None, description="Filter by operation state: pending | complete | failed"),
    op_kind: str | None = Query(None, description="Filter by operation kind (stop, restart, update, delete, drain, force_release, boot_adopt, trigger)"),
) -> list[dict]:
    """List lifecycle_operations rows for a pipeline (V18-09 §8).

    Reads through the controller's ``get_lifecycle_operations`` query — the
    frozen op row shape is ``{operation_id, pipeline_name, op_kind, state,
    attempt_id, detail, created_at, updated_at}``, newest first. The optional
    ``state``/``op_kind`` filters are applied over the fetched page (the
    controller query filters by pipeline + limit only); raise ``limit`` when
    combining them with a deep history.
    """
    controller = request.app.state.controller
    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    op_kwargs: dict = {"pipeline_name": name, "limit": limit}
    if state is not None:
        op_kwargs["state"] = state
    if op_kind is not None:
        op_kwargs["op_kind"] = op_kind
    try:
        ops = controller.get_lifecycle_operations(**op_kwargs)
    except TypeError:
        ops = controller.get_lifecycle_operations(pipeline_name=name, limit=limit)
    if state is not None:
        ops = [op for op in ops if op.get("state") == state]
    if op_kind is not None:
        ops = [op for op in ops if op.get("op_kind") == op_kind]
    return ops


# ── Reload ─────────────────────────────────────────────────────────────────


@router.post("/reload")
async def reload_pipelines(request: Request) -> dict:
    """Re-scan pipeline_dir, seed to DB, then trigger sync loop immediately."""
    controller = request.app.state.controller
    assert_leader = getattr(controller, "assert_leader", None)
    if callable(assert_leader):
        assert_leader()
    pipeline_dir = request.app.state.config.pipeline_dir
    db = getattr(request.app.state, "db", None)

    seeded = 0
    for config, yaml_text in scan_pipeline_dir(pipeline_dir):
        if db is not None:
            existing_source = db.get_pipeline_source(config.name)
            if existing_source == "api":
                logger.debug("Reload: skipping disk seed for user-owned pipeline %s", config.name)
                continue
            db.save_pipeline(config.name, yaml_text, source="disk")
            seeded += 1

    # Trigger an immediate sync to pick up newly seeded pipelines
    controller._boot_load()

    total = len(controller.list_all())
    return {"reloaded": seeded, "total": total}


# ── Version history + rollback ─────────────────────────────────────────────


@router.get("/{name}/versions")
async def list_versions(name: str, request: Request) -> list[dict]:
    """List saved versions for a pipeline."""
    controller = request.app.state.controller
    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    versions = controller.get_versions(name)
    return versions


@router.get("/{name}/versions/{version}")
async def get_version_yaml(
    name: str,
    version: int,
    request: Request,
    reveal_secrets: bool = False,
):
    """Return YAML for a specific pipeline version (secrets masked by default)."""
    from fastapi.responses import PlainTextResponse
    _require_admin_for_reveal_secrets(request, reveal_secrets)
    controller = request.app.state.controller
    try:
        controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    try:
        yaml_text = controller.get_version_yaml(name, version)
    except (KeyError, RuntimeError) as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if not reveal_secrets and yaml_text:
        yaml_text = _mask_yaml_for_read(yaml_text) or ""
    return PlainTextResponse(yaml_text, media_type="text/plain")


# ── Alert rules ────────────────────────────────────────────────────────────


def _read_alerts_data(controller, name):
    """Return (yaml_dict, state) or raise HTTPException."""
    import yaml as _yaml
    try:
        state = controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    yaml_text = getattr(state, "yaml_text", None) or ""
    if not yaml_text:
        raise HTTPException(status_code=503, detail="Pipeline YAML not stored")
    return _yaml.safe_load(yaml_text) or {}, state


def _save_alerts_data(controller, name, data):
    """Persist alert rules by routing through ``controller.update()``.

    ``update()`` writes the new YAML into the pipeline registry via
    ``db.save_pipeline`` (which boot-load reads back on restart) and performs
    the proper stop/restart of the live pipeline when it was active. The old
    path re-implemented deregister/register, which only saved a *version* —
    alert edits vanished on controller restart. Alerts live inside the
    pipeline YAML, so a real edit always produces a different document and
    never hits ``update()``'s identical-YAML short-circuit.
    """
    import yaml as _yaml
    new_yaml = _yaml.dump(data, default_flow_style=False, allow_unicode=True, sort_keys=False)
    try:
        load_pipeline_from_yaml(new_yaml)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return controller.update(name, new_yaml)


@router.get("/{name}/alerts")
async def list_alerts(name: str, request: Request) -> list[dict]:
    """List alert rules for a pipeline."""
    data, _ = _read_alerts_data(request.app.state.controller, name)
    alerts = data.get("alerts") or []
    return [{"index": i, **a} for i, a in enumerate(alerts)]


@router.post("/{name}/alerts", status_code=status.HTTP_201_CREATED)
async def create_alert(name: str, request: Request) -> dict:
    """Append a new alert rule to a pipeline."""
    body = await request.json()
    if not body.get("condition") or not body.get("action"):
        raise HTTPException(status_code=400, detail="condition and action are required")
    data, _ = _read_alerts_data(request.app.state.controller, name)
    alerts = list(data.get("alerts") or [])
    rule = {k: v for k, v in body.items() if v is not None}
    alerts.append(rule)
    data["alerts"] = alerts
    _save_alerts_data(request.app.state.controller, name, data)
    return {"index": len(alerts) - 1, **rule}


@router.put("/{name}/alerts/{idx}")
async def update_alert(name: str, idx: int, request: Request) -> dict:
    """Replace an alert rule by index."""
    body = await request.json()
    if not body.get("condition") or not body.get("action"):
        raise HTTPException(status_code=400, detail="condition and action are required")
    data, _ = _read_alerts_data(request.app.state.controller, name)
    alerts = list(data.get("alerts") or [])
    if idx < 0 or idx >= len(alerts):
        raise HTTPException(status_code=404, detail=f"Alert index {idx} not found")
    rule = {k: v for k, v in body.items() if v is not None}
    alerts[idx] = rule
    data["alerts"] = alerts
    _save_alerts_data(request.app.state.controller, name, data)
    return {"index": idx, **rule}


@router.delete("/{name}/alerts/{idx}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_alert(name: str, idx: int, request: Request) -> Response:
    """Remove an alert rule by index."""
    data, _ = _read_alerts_data(request.app.state.controller, name)
    alerts = list(data.get("alerts") or [])
    if idx < 0 or idx >= len(alerts):
        raise HTTPException(status_code=404, detail=f"Alert index {idx} not found")
    alerts.pop(idx)
    data["alerts"] = alerts
    _save_alerts_data(request.app.state.controller, name, data)
    return Response(status_code=204)


@router.post("/{name}/rollback")
async def rollback_pipeline(
    name: str,
    request: Request,
    version: int = Query(..., description="Version number to restore"),
) -> dict:
    """Restore a pipeline to a previously saved version."""
    controller = request.app.state.controller

    try:
        state = controller.get(name)
    except PipelineNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    was_active = state.status in ("running", "scheduled")

    if was_active:
        try:
            controller.stop_pipeline(name)
        except StaleLeaderError:
            raise
        except Exception as exc:
            logger.warning("Error stopping pipeline before rollback: %s", exc)

    try:
        new_config = controller.rollback(name, version)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    new_state = controller.get(name)

    if was_active and new_config.enabled and new_config.schedule.type != "manual":
        try:
            controller.start_pipeline(name)
        except Exception as exc:
            logger.warning("Could not restart pipeline after rollback: %s", exc)

    return {**new_state.to_dict(), "rolled_back_to_version": version}


def _origin_matches_host(origin: str, host: str) -> bool:
    """Validate WebSocket Origin against Host with scheme, userinfo, and default-port checks."""
    if not origin or not host:
        return False
    try:
        parts = urlsplit(origin)
        scheme = (parts.scheme or "").lower()
        if scheme not in ("http", "https"):
            return False
        if parts.username is not None or parts.password is not None:
            return False
        origin_host = (parts.hostname or "").lower()
        if not origin_host:
            return False
        origin_port = parts.port
    except ValueError:
        return False

    default_port = 80 if scheme == "http" else 443
    norm_origin_port = origin_port if origin_port is not None else default_port

    try:
        host_parts = urlsplit(f"{scheme}://{host.strip()}")
        if host_parts.username is not None or host_parts.password is not None:
            return False
        req_host = (host_parts.hostname or "").lower()
        if not req_host:
            return False
        req_port = host_parts.port
    except ValueError:
        return False

    norm_req_port = req_port if req_port is not None else default_port
    return origin_host == req_host and norm_origin_port == norm_req_port


def _authenticate_websocket(
    websocket: WebSocket, pipeline_name: str = "*"
) -> tuple[bool, tuple[str, ...] | None, str]:
    """Validate Origin, ?ticket=, X-API-Key, Authorization Bearer, or ?token= for WebSocket.

    Returns ``(authenticated, allowed_pipelines, close_reason)``. Scoped
    credentials (``allowed_pipelines is not None``) are rejected for wildcard
    ``"*"`` streams and for any pipeline outside their scope.
    """
    from tram.api.auth import (
        hash_api_key,
        pipeline_allowed,
        verify_token_claims,
        verify_ws_ticket,
    )
    from tram.api.middleware import _has_db_api_keys, _has_db_users, _is_key_expired
    from tram.core.config import AppConfig

    # CSWSH protection: validate Origin against Host whenever Origin is present
    origin = websocket.headers.get("origin") or websocket.headers.get("Origin")
    if origin:
        host = websocket.headers.get("host") or websocket.headers.get("Host") or ""
        if not _origin_matches_host(origin, host):
            return False, None, "Forbidden"

    # Short-lived HMAC-signed ticket (?ticket=) works across all auth modes & HA replicas
    ticket = websocket.query_params.get("ticket")
    if ticket:
        claims = verify_ws_ticket(ticket)
        if claims is None:
            return False, None, "Unauthorized"
        if claims.get("pipeline") != pipeline_name:
            return False, None, "Forbidden"
        raw_allowed = claims.get("allowed_pipelines")
        allowed = tuple(raw_allowed) if raw_allowed is not None else None
        if allowed is not None:
            if pipeline_name == "*" or not pipeline_allowed(pipeline_name, allowed):
                return False, allowed, "Forbidden"
        return True, allowed, ""

    app_state = getattr(websocket.app, "state", None)
    settings = getattr(app_state, "config", None) or AppConfig.from_env()
    db = getattr(app_state, "db", None)

    has_api_key = bool(getattr(settings, "api_key", ""))
    has_db_keys = _has_db_api_keys(db)
    has_browser_auth = bool(getattr(settings, "auth_users", "")) or _has_db_users(db)
    if not has_api_key and not has_db_keys and not has_browser_auth:
        return True, None, ""

    key = websocket.headers.get("X-API-Key") or websocket.headers.get("x-api-key")
    if key:
        if has_api_key and hmac.compare_digest(key.encode("latin-1"), settings.api_key.encode()):
            return True, None, ""
        if db is not None:
            lookup_fn = getattr(db, "lookup_api_key_by_hash", None)
            if callable(lookup_fn):
                try:
                    kh = hash_api_key(key)
                    rec = lookup_fn(kh)
                    if rec and hmac.compare_digest(kh, rec["key_hash"]) and not _is_key_expired(rec.get("expires_at")):
                        raw_allowed = rec.get("allowed_pipelines")
                        allowed = tuple(raw_allowed) if raw_allowed is not None else None
                        if allowed is not None:
                            if pipeline_name == "*" or not pipeline_allowed(pipeline_name, allowed):
                                return False, allowed, "Forbidden"
                        return True, allowed, ""
                except Exception:
                    pass

    if has_browser_auth:
        auth_header = websocket.headers.get("Authorization") or websocket.headers.get("authorization") or ""
        token = auth_header[7:] if auth_header.startswith("Bearer ") else websocket.query_params.get("token")
        claims = verify_token_claims(token) if token else None
        if claims:
            raw_allowed = claims.get("allowed_pipelines")
            allowed = tuple(raw_allowed) if raw_allowed is not None else None
            if allowed is not None:
                if pipeline_name == "*" or not pipeline_allowed(pipeline_name, allowed):
                    return False, allowed, "Forbidden"
            return True, allowed, ""

    return False, None, "Unauthorized"


@router.websocket("/{name}/logs/stream")
async def stream_pipeline_logs(
    websocket: WebSocket,
    name: str,
    run_id: str | None = Query(None),
    level: str | None = Query(None),
    tail: int = Query(100, ge=0, le=1000),
):
    """Authenticated live log tail WebSocket for a pipeline (GH #62)."""
    authed, allowed_pipelines, close_reason = _authenticate_websocket(
        websocket, pipeline_name=name
    )
    if not authed:
        await websocket.close(code=1008, reason=close_reason or "Unauthorized")
        return
    if name == "*" and allowed_pipelines is not None:
        await websocket.close(code=1008, reason="Forbidden")
        return

    controller = getattr(websocket.app.state, "controller", None)
    if name != "*" and controller is not None and not controller.manager.exists(name):
        await websocket.close(code=1008, reason="Pipeline not found")
        return

    await websocket.accept()

    from tram.core.log_config import get_log_hub

    hub = get_log_hub()
    pipeline_filter = None if name == "*" else name
    loop = asyncio.get_running_loop()
    sub = hub.subscribe(
        loop,
        pipeline=pipeline_filter,
        run_id=run_id,
        level=level,
    )
    try:
        if tail > 0:
            for entry in hub.tail(
                pipeline=pipeline_filter,
                run_id=run_id,
                level=level,
                limit=tail,
            ):
                await websocket.send_json(entry)

        while True:
            try:
                entry = await asyncio.wait_for(sub.queue.get(), timeout=15.0)
                await websocket.send_json(entry)
            except TimeoutError:
                await websocket.send_json({"type": "heartbeat"})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("WebSocket log stream closed: %s", exc)
    finally:
        hub.unsubscribe(sub)


@router.get("/{name}/alerts/history")
async def get_pipeline_alert_history(
    name: str,
    request: Request,
    limit: int = Query(100, ge=1, le=500),
) -> list[dict]:
    """Return recent alert evaluation history for *name* (GH #62)."""
    controller = request.app.state.controller
    if not controller.manager.exists(name):
        raise HTTPException(status_code=404, detail=f"Pipeline '{name}' not found")
    db = getattr(request.app.state, "db", None)
    if db is None:
        return []
    return db.get_alert_evaluations(pipeline_name=name, limit=limit)
