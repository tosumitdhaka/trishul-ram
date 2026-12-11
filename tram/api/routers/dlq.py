"""DLQ spool browser, inspection, replay, and deletion API endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from tram.api.config_schema import SECRET_NAME_TOKENS
from tram.pipeline.executor import PipelineExecutor, _dlq_spool_dir

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/dlq", tags=["dlq"])

_SAFE_ENVELOPE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.json$")
_MASKED_VALUE = "***redacted***"


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in SECRET_NAME_TOKENS)


def _mask_secrets(obj: Any) -> Any:
    """Recursively mask secret-looking fields in a decoded DLQ envelope."""
    if isinstance(obj, dict):
        masked: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _is_secret_key(k) and v not in (None, ""):
                masked[k] = _MASKED_VALUE
            else:
                masked[k] = _mask_secrets(v)
        return masked
    if isinstance(obj, list):
        return [_mask_secrets(item) for item in obj]
    return obj


def _resolve_spool_dir() -> Path:
    return Path(_dlq_spool_dir()).expanduser().resolve()


def _safe_envelope_path(envelope_id: str) -> Path:
    """Resolve *envelope_id* strictly inside the DLQ spool directory."""
    if not envelope_id or "/" in envelope_id or "\\" in envelope_id or ".." in envelope_id:
        raise HTTPException(status_code=400, detail="Invalid DLQ envelope ID")
    if not _SAFE_ENVELOPE_RE.match(envelope_id):
        raise HTTPException(status_code=400, detail="Invalid DLQ envelope filename")
    spool_dir = _resolve_spool_dir()
    candidate = (spool_dir / envelope_id).resolve()
    try:
        candidate.relative_to(spool_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Path escapes DLQ spool directory") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail=f"DLQ envelope '{envelope_id}' not found")
    return candidate


def _read_envelope_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"payload": data}
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Corrupt DLQ envelope JSON: {exc}") from exc


def _list_envelopes_sync(pipeline: str | None, limit: int) -> dict[str, Any]:
    spool_dir = _resolve_spool_dir()
    if not spool_dir.is_dir():
        return {"spool_dir": str(spool_dir), "count": 0, "items": []}

    files = sorted(
        (p for p in spool_dir.iterdir() if p.is_file() and _SAFE_ENVELOPE_RE.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    items: list[dict[str, Any]] = []
    for path in files:
        if len(items) >= limit:
            break
        try:
            stat = path.stat()
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            continue
        pipe_name = str(raw.get("_pipeline") or "")
        if pipeline and pipe_name != pipeline:
            continue
        items.append({
            "id": path.name,
            "pipeline": pipe_name,
            "run_id": str(raw.get("_run_id") or ""),
            "stage": str(raw.get("_stage") or ""),
            "error": str(raw.get("_error") or ""),
            "dlq_sink_error": str(raw.get("_dlq_sink_error") or ""),
            "timestamp": str(raw.get("_timestamp") or ""),
            "size_bytes": stat.st_size,
        })

    return {"spool_dir": str(spool_dir), "count": len(items), "items": items}


def _check_dlq_pipeline_scope(request: Request, pipeline_name: str) -> None:
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        if not pipeline_name or not pipeline_allowed(pipeline_name, allowed_pipes):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: API key not scoped for pipeline '{pipeline_name or '<unknown>'}'",
            )


@router.get("")
async def list_dlq_envelopes(
    request: Request,
    pipeline: str | None = Query(None, description="Optional pipeline name filter"),
    limit: int = Query(100, ge=1, le=500, description="Maximum envelopes to return"),
) -> dict[str, Any]:
    """List spooled DLQ envelopes from ``TRAM_DLQ_SPOOL_DIR`` (newest first)."""
    result = await asyncio.to_thread(_list_envelopes_sync, pipeline, limit)
    auth_ctx = getattr(request.state, "auth_context", None)
    allowed_pipes = getattr(auth_ctx, "allowed_pipelines", None)
    if allowed_pipes is not None:
        from tram.api.auth import pipeline_allowed
        filtered = [
            item for item in result["items"]
            if item.get("pipeline") and pipeline_allowed(item["pipeline"], allowed_pipes)
        ]
        result["items"] = filtered
        result["count"] = len(filtered)
    return result


def _inspect_envelope_sync(envelope_id: str) -> dict[str, Any]:
    path = _safe_envelope_path(envelope_id)
    envelope = _read_envelope_json(path)
    return {
        "id": path.name,
        "size_bytes": path.stat().st_size,
        "envelope": _mask_secrets(envelope),
    }


@router.get("/{envelope_id}")
async def inspect_dlq_envelope(envelope_id: str, request: Request) -> dict[str, Any]:
    """Inspect a single spooled DLQ envelope with secret fields masked."""
    data = await asyncio.to_thread(_inspect_envelope_sync, envelope_id)
    pipe_name = str((data.get("envelope") or {}).get("_pipeline") or "")
    _check_dlq_pipeline_scope(request, pipe_name)
    return data


def _replay_envelope_sync(path: Path, state_config: Any, envelope: dict[str, Any], pipeline_name: str) -> None:
    claim_path = path.with_name(f".{path.name}.claiming-{uuid.uuid4().hex[:8]}")
    try:
        os.replace(path, claim_path)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"DLQ envelope '{path.name}' is already being replayed or was removed",
        ) from exc

    executor = PipelineExecutor()
    dlq_sink = None
    try:
        dlq_sink = executor._build_dlq_sink(state_config)
        replay_payload = {k: v for k, v in envelope.items() if k != "_dlq_sink_error"}
        dlq_sink.write(json.dumps(replay_payload).encode("utf-8"), {"replayed_from_spool": path.name})
    except Exception as exc:
        try:
            os.replace(claim_path, path)
        except OSError:
            pass
        logger.warning(
            "DLQ spool replay failed",
            extra={"envelope_id": path.name, "pipeline": pipeline_name, "error": str(exc)},
        )
        raise HTTPException(status_code=502, detail="DLQ replay write failed; check server logs for details") from exc
    finally:
        if dlq_sink is not None:
            try:
                dlq_sink.close()
            except Exception:
                pass

    claim_path.unlink(missing_ok=True)


@router.post("/{envelope_id}/replay")
async def replay_dlq_envelope(envelope_id: str, request: Request) -> dict[str, Any]:
    """Replay a spooled DLQ envelope to its pipeline's configured DLQ sink."""
    path = await asyncio.to_thread(_safe_envelope_path, envelope_id)
    envelope = await asyncio.to_thread(_read_envelope_json, path)
    pipeline_name = str(envelope.get("_pipeline") or "")
    _check_dlq_pipeline_scope(request, pipeline_name)
    controller = getattr(request.app.state, "controller", None)
    if controller is None:
        raise HTTPException(status_code=503, detail="Pipeline controller not available")
    state = controller.get(pipeline_name) if pipeline_name else None
    if state is None:
        raise HTTPException(
            status_code=404,
            detail=f"Pipeline '{pipeline_name or '<unknown>'}' is not registered",
        )
    if state.config.dlq is None:
        raise HTTPException(
            status_code=409,
            detail=f"Pipeline '{pipeline_name}' has no DLQ sink configured for replay",
        )

    await asyncio.to_thread(_replay_envelope_sync, path, state.config, envelope, pipeline_name)
    return {
        "replayed": True,
        "id": path.name,
        "pipeline": pipeline_name,
    }


def _delete_envelope_sync(envelope_id: str) -> dict[str, Any]:
    path = _safe_envelope_path(envelope_id)
    path.unlink(missing_ok=True)
    return {"deleted": True, "id": path.name}


@router.delete("/{envelope_id}")
async def delete_dlq_envelope(envelope_id: str, request: Request) -> dict[str, Any]:
    """Delete a spooled DLQ envelope from disk."""
    path = await asyncio.to_thread(_safe_envelope_path, envelope_id)
    envelope = await asyncio.to_thread(_read_envelope_json, path)
    _check_dlq_pipeline_scope(request, str(envelope.get("_pipeline") or ""))
    return await asyncio.to_thread(_delete_envelope_sync, envelope_id)
