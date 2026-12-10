"""Logging setup — JSON-structured logs, ring buffer, and live WebSocket log hub."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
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


def _build_record_payload(record: logging.LogRecord, exc_text: str | None = None) -> dict[str, Any]:
    """Build a structured dict from a LogRecord + active contextvars."""
    payload: dict[str, Any] = {
        "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
        "level": record.levelname,
        "logger": record.name,
        "message": record.getMessage(),
    }
    if exc_text:
        payload["exc_info"] = exc_text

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
    return payload


class JsonFormatter(logging.Formatter):
    """Emit log records as single-line JSON for log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        exc_text = self.formatException(record.exc_info) if record.exc_info else None
        payload = _build_record_payload(record, exc_text=exc_text)
        return json.dumps(payload, default=str)


def _parse_levelno(level: str | None) -> int:
    if not level:
        return logging.NOTSET
    resolved = getattr(logging, level.strip().upper(), None)
    return resolved if isinstance(resolved, int) else logging.NOTSET


@dataclass(eq=False)
class LogSubscriber:
    """Async subscriber handle for streaming log entries to a WebSocket client."""

    queue: asyncio.Queue[dict[str, Any]]
    loop: asyncio.AbstractEventLoop
    pipeline: str | None = None
    run_id: str | None = None
    min_levelno: int = logging.NOTSET
    dropped: int = 0
    _closed: bool = field(default=False, repr=False)

    def matches(self, entry: dict[str, Any], levelno: int) -> bool:
        if levelno < self.min_levelno:
            return False
        if self.pipeline is not None and entry.get("pipeline") != self.pipeline:
            return False
        if self.run_id is not None and entry.get("run_id") != self.run_id:
            return False
        return True


def _enqueue_with_backpressure(sub: LogSubscriber, entry: dict[str, Any]) -> None:
    """Enqueue on the subscriber's event loop, dropping oldest on overflow."""
    if sub._closed:
        return
    if sub.queue.full():
        try:
            sub.queue.get_nowait()
            sub.dropped += 1
        except asyncio.QueueEmpty:
            pass
    try:
        sub.queue.put_nowait(entry)
    except asyncio.QueueFull:
        sub.dropped += 1


class LogBufferHub:
    """Thread-safe bounded in-memory ring buffer + async subscriber fan-out hub."""

    def __init__(self, max_entries: int = 1000) -> None:
        self._buffer: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max(1, max_entries))
        self._subscribers: set[LogSubscriber] = set()
        self._lock = threading.Lock()

    def publish(self, entry: dict[str, Any], levelno: int = logging.INFO) -> None:
        with self._lock:
            self._buffer.append((levelno, entry))
            subscribers = list(self._subscribers)

        for sub in subscribers:
            if sub._closed or not sub.matches(entry, levelno):
                continue
            try:
                sub.loop.call_soon_threadsafe(_enqueue_with_backpressure, sub, entry)
            except RuntimeError:
                # Event loop already closed; remove stale subscriber
                self.unsubscribe(sub)

    def tail(
        self,
        *,
        pipeline: str | None = None,
        run_id: str | None = None,
        level: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        min_level = _parse_levelno(level)
        with self._lock:
            snapshot = list(self._buffer)

        matched: list[dict[str, Any]] = []
        for levelno, entry in snapshot:
            if levelno < min_level:
                continue
            if pipeline is not None and entry.get("pipeline") != pipeline:
                continue
            if run_id is not None and entry.get("run_id") != run_id:
                continue
            matched.append(entry)
        return matched[-limit:]

    def subscribe(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        pipeline: str | None = None,
        run_id: str | None = None,
        level: str | None = None,
        maxsize: int = 256,
    ) -> LogSubscriber:
        sub = LogSubscriber(
            queue=asyncio.Queue(maxsize=max(1, maxsize)),
            loop=loop,
            pipeline=pipeline,
            run_id=run_id,
            min_levelno=_parse_levelno(level),
        )
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, subscriber: LogSubscriber) -> None:
        subscriber._closed = True
        with self._lock:
            self._subscribers.discard(subscriber)

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


class RingBufferLogHandler(logging.Handler):
    """Logging handler that publishes structured records into a LogBufferHub."""

    def __init__(self, hub: LogBufferHub) -> None:
        super().__init__()
        self._hub = hub

    def emit(self, record: logging.LogRecord) -> None:
        try:
            exc_text = (
                self.formatter.formatException(record.exc_info)
                if record.exc_info and self.formatter
                else None
            )
            payload = _build_record_payload(record, exc_text=exc_text)
            # Ensure JSON-safe primitive values
            safe_payload = json.loads(json.dumps(payload, default=str))
            self._hub.publish(safe_payload, levelno=record.levelno)
        except Exception:
            self.handleError(record)


_DEFAULT_LOG_HUB = LogBufferHub(max_entries=1000)


def get_log_hub() -> LogBufferHub:
    """Return the process-wide LogBufferHub singleton."""
    return _DEFAULT_LOG_HUB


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
    root.addHandler(RingBufferLogHandler(_DEFAULT_LOG_HUB))

    # Quiet noisy libraries
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
