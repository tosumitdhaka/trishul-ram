"""Logging setup — JSON-structured logs for container environments."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

_RESERVED_RECORD_KEYS: frozenset[str] = frozenset({
    "name", "msg", "args", "levelname", "levelno", "pathname",
    "filename", "module", "exc_info", "exc_text", "stack_info",
    "lineno", "funcName", "created", "msecs", "relativeCreated",
    "thread", "threadName", "processName", "process", "message",
    "taskName",
})

_ctx_request_id: ContextVar[str | None] = ContextVar("tram_request_id", default=None)
_ctx_run_id: ContextVar[str | None] = ContextVar("tram_run_id", default=None)
_ctx_pipeline: ContextVar[str | None] = ContextVar("tram_pipeline", default=None)
_ctx_node_id: ContextVar[str | None] = ContextVar("tram_node_id", default=None)

_CONTEXT_VARS: dict[str, ContextVar[str | None]] = {
    "request_id": _ctx_request_id,
    "run_id": _ctx_run_id,
    "pipeline": _ctx_pipeline,
    "node_id": _ctx_node_id,
}


def set_log_context(
    *,
    request_id: str | None = None,
    run_id: str | None = None,
    pipeline: str | None = None,
    node_id: str | None = None,
) -> dict[str, Token[str | None]]:
    """Bind correlation fields into contextvars and return reset tokens."""
    tokens: dict[str, Token[str | None]] = {}
    updates = {
        "request_id": request_id,
        "run_id": run_id,
        "pipeline": pipeline,
        "node_id": node_id,
    }
    for key, val in updates.items():
        if val is not None:
            tokens[key] = _CONTEXT_VARS[key].set(val)
    return tokens


def reset_log_context(tokens: dict[str, Token[str | None]]) -> None:
    """Reset contextvars using tokens returned by ``set_log_context``."""
    for key, tok in tokens.items():
        var = _CONTEXT_VARS.get(key)
        if var is not None:
            var.reset(tok)


@contextmanager
def log_context(
    *,
    request_id: str | None = None,
    run_id: str | None = None,
    pipeline: str | None = None,
    node_id: str | None = None,
) -> Iterator[None]:
    """Context manager that binds correlation fields for the enclosed block."""
    tokens = set_log_context(
        request_id=request_id,
        run_id=run_id,
        pipeline=pipeline,
        node_id=node_id,
    )
    try:
        yield
    finally:
        reset_log_context(tokens)


def _get_otel_trace_fields() -> tuple[str, str] | None:
    """Return (trace_id_hex, span_id_hex) from the active OTel span if valid."""
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span is None:
            return None
        ctx = span.get_span_context()
        if ctx is None or not getattr(ctx, "is_valid", False):
            return None
        return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    except Exception:
        return None


class JsonFormatter(logging.Formatter):
    """Emit log records as single-line JSON for log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        # Inject contextvars correlation fields when bound
        for key, var in _CONTEXT_VARS.items():
            val = var.get()
            if val is not None:
                payload[key] = val

        # Inject active OTel trace/span IDs when present
        otel_ids = _get_otel_trace_fields()
        if otel_ids is not None:
            payload["trace_id"], payload["span_id"] = otel_ids

        # Merge extra fields attached via logger.info("msg", extra={...})
        for key, val in record.__dict__.items():
            if key not in _RESERVED_RECORD_KEYS:
                payload[key] = val
        return json.dumps(payload, default=str)


def setup_logging(level: str = "INFO", fmt: str = "json") -> None:
    """Configure root logging. Call once at startup."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-8s %(name)s — %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )

    root.handlers.clear()
    root.addHandler(handler)

    # Quiet noisy libraries
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
