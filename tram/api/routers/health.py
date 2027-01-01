"""Health, readiness, meta, and plugins endpoints."""

from __future__ import annotations

import inspect
import logging
import sys
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from tram import __version__
from tram.api.config_schema import SCHEMA_FIELDS, schema_version
from tram.api.routers._stream_views import build_cluster_streams, placement_worker_identities
from tram.registry.registry import _serializers, _sinks, _sources, _transforms, list_plugins

router = APIRouter()
logger = logging.getLogger(__name__)


def _current_worker_assignments(controller) -> dict[str, list[str]]:
    assignments: dict[str, set[str]] = {}

    for placement in controller.get_active_broadcast_placements():
        pipeline_name = str(placement.get("pipeline_name", "") or "")
        if not pipeline_name:
            continue
        for slot in placement.get("slots", []):
            worker_url = str(slot.get("worker_url", "") or "")
            if not worker_url:
                continue
            assignments.setdefault(worker_url, set()).add(pipeline_name)

    for run in controller.get_active_batch_runs():
        pipeline_name = str(run.get("pipeline_name", "") or "")
        worker_url = str(run.get("worker_url", "") or "")
        if not pipeline_name or not worker_url:
            continue
        assignments.setdefault(worker_url, set()).add(pipeline_name)

    return {
        worker_url: sorted(pipelines)
        for worker_url, pipelines in assignments.items()
    }


def _ha_telemetry(request: Request) -> dict | None:
    """Extract manager HA role/leader/fencing_epoch when available."""
    controller = getattr(request.app.state, "controller", None)
    config = getattr(request.app.state, "config", None)
    mode = getattr(config, "tram_mode", "standalone") if config else "standalone"
    get_ha = getattr(controller, "get_ha_status", None) if controller is not None else None
    if callable(get_ha):
        ha = get_ha()
        if isinstance(ha, dict) and ha.get("role") in ("leader", "standby"):
            return {
                "role": ha["role"],
                "leader_id": ha.get("leader_id"),
                "fencing_epoch": ha.get("fencing_epoch", 0),
            }
    if mode == "manager":
        node_id = getattr(config, "node_id", None) if config else None
        if not isinstance(node_id, str):
            node_id = None
        return {"role": "leader", "leader_id": node_id, "fencing_epoch": 0}
    return None


@router.get("/api/health")
async def liveness(request: Request) -> dict:
    """Liveness probe — returns 200 if daemon process is running."""
    payload: dict = {"status": "ok"}
    ha = _ha_telemetry(request)
    if ha is not None:
        payload.update(ha)
    return payload


@router.get("/api/ready")
async def readiness(request: Request) -> dict:
    """Readiness probe — returns 200 when daemon is fully initialized and DB is reachable.

    R11 (plan D / frozen §8): manager mode requires a DB — an absent or
    unreachable DB means NOT ready. Worker/standalone readiness keeps the
    legacy behavior (an absent DB is fine; an unreachable configured DB is
    not). Worker journal health is surfaced separately on /agent/status —
    this endpoint reports only the manager's own readiness.
    """
    from fastapi import HTTPException

    controller = request.app.state.controller
    scheduler = request.app.state.scheduler
    db = getattr(request.app.state, "db", None)
    started_at = getattr(request.app.state, "started_at", None)
    config = getattr(request.app.state, "config", None)
    mode = getattr(config, "tram_mode", "standalone") if config else "standalone"
    is_manager = mode == "manager"

    # DB check
    db_status = "ok"
    if is_manager and db is None:
        # R11: manager mode cannot serve without its execution ledger.
        raise HTTPException(status_code=503, detail="Database not configured (manager mode requires a DB)")
    if db is not None and not db.health_check():
        db_status = "unreachable"
        raise HTTPException(status_code=503, detail="Database unreachable")

    ha = _ha_telemetry(request)
    is_standby = ha is not None and ha.get("role") == "standby"

    # Scheduler check (standby managers remain warm without running scheduler jobs)
    if is_standby:
        scheduler_status = "standby"
    else:
        scheduler_status = "running" if getattr(scheduler, "_running", False) else "stopped"
        if scheduler_status == "stopped":
            raise HTTPException(status_code=503, detail="Scheduler stopped")

    # DB engine info — the absolute db_path is intentionally NOT exposed
    # (filesystem layout disclosure, GH #44).
    db_engine = "sqlite"
    if db is not None:
        dialect = db._engine.dialect.name
        db_engine = dialect

    # Uptime
    uptime = None
    if started_at is not None:
        delta = int((datetime.now(UTC) - started_at).total_seconds())
        h, rem = divmod(delta, 3600)
        m, s = divmod(rem, 60)
        uptime = f"{h}h {m}m {s}s" if h else f"{m}m {s}s"

    # Cluster / mode
    worker_pool = getattr(request.app.state, "worker_pool", None)
    if worker_pool is not None:
        healthy = len(worker_pool.healthy_workers())
        total = len(worker_pool._workers)
        cluster = f"manager · {healthy}/{total} workers"
    else:
        cluster = mode

    payload = {
        "status": "ready",
        "db": db_status,
        "db_engine": db_engine,
        "scheduler": scheduler_status,
        "pipelines_loaded": len(controller.list_all()),
        "uptime": uptime,
        "cluster": cluster,
    }
    if ha is not None:
        payload.update(ha)
    return payload


@router.get("/api/meta")
async def meta(request: Request) -> dict:
    """Build and version information."""
    return {
        "version": __version__,
        "build_time": datetime.now(UTC).isoformat(),
        "python_version": sys.version.split()[0],
        "legacy_ui_enabled": bool(getattr(request.app.state, "legacy_ui_enabled", False)),
    }


@router.get("/api/plugins")
async def plugins() -> dict:
    """All registered plugins by category, plus UI-friendly metadata."""
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401

    payload = list_plugins()
    payload["details"] = {
        "sources": _build_plugin_details("source", _sources),
        "sinks": _build_plugin_details("sink", _sinks),
        "serializers": _build_plugin_details("serializer", _serializers),
        "transforms": _build_plugin_details("transform", _transforms),
    }
    payload["schema_mismatch"] = {
        "sources": _schema_mismatch("source", _sources),
        "sinks": _schema_mismatch("sink", _sinks),
        "serializers": _schema_mismatch("serializer", _serializers),
        "transforms": _schema_mismatch("transform", _transforms),
    }
    payload["schema_version"] = schema_version()
    return payload


def _doc_parts(plugin_cls: type) -> tuple[str, str]:
    doc = inspect.getdoc(plugin_cls) or ""
    if not doc:
        return "", ""
    lines = [line.strip() for line in doc.splitlines()]
    summary = lines[0]
    description = " ".join(line for line in lines[1:] if line).strip()
    return summary, description


def _common_field_names(fields: list[dict], *, limit: int = 6) -> list[str]:
    names = []
    for field in fields:
        if field["name"] in {"condition", "serializer_out", "transforms"}:
            continue
        names.append(field["name"])
    return names[:limit]


def _field_descriptors(fields: list[dict]) -> list[dict]:
    return [
        {
            "name": field["name"],
            "type": field["type"],
            "kind": field.get("kind", ""),
            "choices": field.get("choices", []),
            "required": bool(field.get("required")),
            "default": field.get("default"),
            "secret": bool(field.get("secret")),
            "multiline": bool(field.get("multiline")),
            "description": field.get("description", ""),
        }
        for field in fields
        if field["name"] not in {"condition", "serializer_out", "transforms"}
    ]


def _build_plugin_details(category: str, registry: dict[str, type]) -> list[dict]:
    items = []
    for name in sorted(registry.keys()):
        plugin_cls = registry[name]
        summary, description = _doc_parts(plugin_cls)
        fields = SCHEMA_FIELDS.get(category, {}).get(name, [])
        required = [field["name"] for field in fields if field.get("required")]
        optional = [field for field in fields if not field.get("required")]
        items.append(
            {
                "name": name,
                "class_name": plugin_cls.__name__,
                "summary": summary or name,
                "description": description,
                "required_fields": required,
                "common_optional_fields": _common_field_names(optional),
                "fields": _field_descriptors(fields),
                "field_count": len(fields),
            }
        )
    return items


def _schema_mismatch(category: str, registry: dict[str, type]) -> dict[str, list[str]]:
    """Cross-check the Pydantic union (``SCHEMA_FIELDS[category]``) against the
    runtime plugin registry (Issue #24, Option A — both lists are in memory
    here). Flags types present in one list but not the other:

    - ``union_only`` — in the union, so config validation passes, but no class
      is registered: the run fails later with ``PluginNotFoundError``.
    - ``registry_only`` — registered/selectable, but missing from the union:
      a pipeline using it fails Pydantic validation with a discriminator
      error, and the AI context renders it as "(no schema available)".

    Returns a dict with only the non-empty lists; ``{}`` means the two lists
    are in sync for this category."""
    schema_keys = set(SCHEMA_FIELDS.get(category, {}).keys())
    registry_keys = set(registry.keys())
    mismatch: dict[str, list[str]] = {}
    union_only = sorted(schema_keys - registry_keys)
    if union_only:
        mismatch["union_only"] = union_only
    registry_only = sorted(registry_keys - schema_keys)
    if registry_only:
        mismatch["registry_only"] = registry_only
    return mismatch


@router.get("/api/cluster/nodes")
async def cluster_nodes(request: Request) -> dict:
    """Worker pool status (manager mode) or standalone indicator.

    Returns ``{"mode": "standalone"}`` when no worker pool is configured.
    In manager mode returns health and active-run counts for each worker.
    """
    worker_pool = getattr(request.app.state, "worker_pool", None)
    config = getattr(request.app.state, "config", None)
    controller = request.app.state.controller
    mode = getattr(config, "tram_mode", "standalone") if config else "standalone"

    ha = _ha_telemetry(request)
    if worker_pool is None:
        payload: dict = {"mode": mode, "workers": []}
        if ha is not None:
            payload.update(ha)
        return payload

    # worker_pool.status() fans out blocking /agent/status probes — offload it
    # so one slow worker cannot stall the event loop (plan D.6).
    workers = await run_in_threadpool(worker_pool.status)
    # Health gate: healthy_workers() is the hysteresis-backed health state — a
    # worker only drops after N consecutive failed health polls (plan A.6) — so
    # a single failed poll (health or the one-shot /agent/status probe inside
    # status()) must not blank a worker's row (RCA #17, plan D.3). Reconcile
    # each row's ok flag against that state instead of the probe result.
    healthy = set(worker_pool.healthy_workers())
    current_assignments = _current_worker_assignments(controller)
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    from tram.api.auth import filter_worker_for_scope

    scoped_workers: list[dict] = []
    for worker in workers:
        w = dict(worker)
        w["ok"] = w.get("url") in healthy
        w["assigned_pipelines"] = current_assignments.get(w.get("url"), [])
        if allowed_pipes is not None:
            w = filter_worker_for_scope(w, allowed_pipes)
        scoped_workers.append(w)
    workers = scoped_workers

    payload = {
        "mode": mode,
        "workers": workers,
    }
    if ha is not None:
        payload.update(ha)
    return payload


@router.get("/api/cluster/streams")
async def cluster_streams(request: Request) -> dict:
    """Active stream placement and throughput view."""
    db = getattr(request.app.state, "db", None)
    controller = request.app.state.controller
    stats_store = getattr(request.app.state, "stats_store", None)
    config = getattr(request.app.state, "config", None)
    mode = getattr(config, "tram_mode", "standalone") if config else "standalone"
    worker_pool = getattr(request.app.state, "worker_pool", None)

    if db is not None:
        placements = db.get_active_broadcast_placements()
    else:
        placements = controller.get_active_broadcast_placements()

    streams = build_cluster_streams(
        placements,
        stats_store,
        # Blocking per-worker /agent/status fan-out — off the event loop
        # (plan D.6).
        await run_in_threadpool(worker_pool.live_streams) if worker_pool is not None else None,
        worker_identities=placement_worker_identities(placements, worker_pool),
    )
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        streams = [
            s for s in streams
            if s.get("pipeline_name") and pipeline_allowed(s["pipeline_name"], allowed_pipes)
        ]

    return {
        "mode": mode,
        "streams": streams,
    }


async def _parse_json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return body


@router.post("/api/cluster/nodes/drain")
async def cluster_drain_worker(request: Request) -> dict:
    """Trigger graceful drain on a specific worker in manager mode."""
    worker_pool = getattr(request.app.state, "worker_pool", None)
    if worker_pool is None:
        raise HTTPException(status_code=503, detail="Worker drain is only available in manager mode")
    body = await _parse_json_object(request)
    worker_url = str(body.get("worker_url") or "").strip()
    if not worker_url:
        raise HTTPException(status_code=400, detail="worker_url is required")
    try:
        result = await run_in_threadpool(worker_pool.drain_worker, worker_url)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning(
            "Worker drain failed",
            extra={"worker_url": worker_url, "error": str(exc)},
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Worker drain failed; check server logs for details",
        ) from exc
    return {"ok": True, "worker_url": worker_url, "result": result}


@router.post("/api/cluster/nodes/resume")
async def cluster_resume_worker(request: Request) -> dict:
    """Resume admission on a previously drained worker in manager mode."""
    worker_pool = getattr(request.app.state, "worker_pool", None)
    if worker_pool is None:
        raise HTTPException(status_code=503, detail="Worker resume is only available in manager mode")
    body = await _parse_json_object(request)
    worker_url = str(body.get("worker_url") or "").strip()
    if not worker_url:
        raise HTTPException(status_code=400, detail="worker_url is required")
    try:
        result = await run_in_threadpool(worker_pool.resume_worker, worker_url)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning(
            "Worker resume failed",
            extra={"worker_url": worker_url, "error": str(exc)},
            exc_info=True,
        )
        raise HTTPException(
            status_code=502,
            detail="Worker resume failed; check server logs for details",
        ) from exc
    return {"ok": True, "worker_url": worker_url, "result": result}
