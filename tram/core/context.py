"""Pipeline execution context and result dataclasses."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

# Cap per-run stored error strings to prevent OOM on error storms (PR 1.1).
MAX_CONTEXT_ERRORS = 500


class _BoundedErrorList(list[str]):
    """A ``list[str]`` bounded to ``maxlen`` most-recent entries.

    Inherits from ``list`` so callers and tests comparing ``ctx.errors == []``
    or checking ``isinstance(ctx.errors, list)`` keep working while preventing
    unbounded memory growth during error storms.
    """

    def __init__(self, iterable: Iterable[str] = (), *, maxlen: int = MAX_CONTEXT_ERRORS) -> None:
        self.maxlen = maxlen
        items = list(iterable)
        if maxlen >= 0 and len(items) > maxlen:
            items = items[-maxlen:] if maxlen > 0 else []
        super().__init__(items)

    def append(self, item: str) -> None:
        if self.maxlen == 0:
            return
        if self.maxlen > 0 and len(self) >= self.maxlen:
            del self[: len(self) - self.maxlen + 1]
        super().append(item)

    def extend(self, items: Iterable[str]) -> None:
        for item in items:
            self.append(item)


class RunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    ABORTED = "aborted"
    # V18-01 §8 / plan C: a run that delivered part of its records and lost
    # the rest (on_error: continue) reports `partial` — never clean success
    # for failed records. Filtering stays success.
    PARTIAL = "partial"


@dataclass
class PipelineRunContext:
    """Mutable context passed through a single pipeline execution.

    All counter mutations are protected by an internal lock so the context is
    safe to share across multiple worker threads (thread_workers > 1).
    """

    pipeline_name: str
    # Full UUID to avoid birthday-paradox collisions on high-frequency pipelines.
    # A truncated 8-char hex ID has only ~4 billion values; at 1000 runs/day the
    # collision probability becomes material after ~65 000 runs.
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    records_in: int = 0
    records_out: int = 0
    records_skipped: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    dlq_count: int = 0
    errors: list[str] = field(default_factory=lambda: _BoundedErrorList(maxlen=MAX_CONTEXT_ERRORS))
    errors_dropped: int = 0

    def __post_init__(self) -> None:
        # Not a dataclass field — invisible to from_context / to_dict
        object.__setattr__(self, "_lock", threading.Lock())
        if not isinstance(self.errors, _BoundedErrorList):
            initial = list(self.errors)
            overflow = max(0, len(initial) - MAX_CONTEXT_ERRORS)
            if overflow:
                self.errors_dropped += overflow
            self.errors = _BoundedErrorList(initial, maxlen=MAX_CONTEXT_ERRORS)

    def _append_error_locked(self, msg: str) -> None:
        maxlen = getattr(self.errors, "maxlen", MAX_CONTEXT_ERRORS)
        if maxlen is not None and len(self.errors) >= maxlen:
            self.errors_dropped += 1
        self.errors.append(msg)

    # ── Thread-safe counter helpers ──────────────────────────────────────────

    def inc_records_in(self, n: int) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.records_in += n

    def inc_records_out(self, n: int) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.records_out += n

    def inc_records_skipped(self, n: int) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.records_skipped += n

    def inc_bytes_in(self, n: int) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.bytes_in += n

    def inc_bytes_out(self, n: int) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.bytes_out += n

    def record_error(self, msg: str) -> None:
        """Append an error message and increment records_skipped by 1.

        Use this for per-record failures where a single record is being
        abandoned (per-record transform errors, chunk-level processing
        errors). Do **not** call this and then also call
        ``inc_records_skipped`` for the same record — that would double-count
        (issue #84). Sink-write and circuit-breaker failures must use
        ``note_skip`` instead: the chunk loop already counts the whole chunk
        via ``inc_records_skipped`` when ``records_written == 0``. For
        chunk-level skips (e.g. all sinks filtered out an entire chunk), call
        ``inc_records_skipped(len(records))`` and then ``note_skip(msg)``.
        """
        with self._lock:  # type: ignore[attr-defined]
            self._append_error_locked(msg)
            self.records_skipped += 1

    def note_skip(self, msg: str) -> None:
        """Append a skip-reason note to errors without incrementing records_skipped.

        Used when the skip counter has already been bumped (e.g. by
        ``inc_records_skipped``) and you only need to record the reason.
        Keeping the two concerns separate prevents double-counting.
        """
        with self._lock:  # type: ignore[attr-defined]
            self._append_error_locked(msg)

    def record_dlq(self) -> None:
        with self._lock:  # type: ignore[attr-defined]
            self.dlq_count += 1


@dataclass
class RunResult:
    """Immutable result produced at the end of a batch run."""

    run_id: str
    pipeline_name: str
    status: RunStatus
    started_at: datetime
    finished_at: datetime
    records_in: int
    records_out: int
    records_skipped: int
    bytes_in: int = 0
    bytes_out: int = 0
    error: str | None = None
    dlq_count: int = 0
    node_id: str = ""
    errors: list = field(default_factory=list)  # per-record error strings
    # V18-01 §7 / plan C — run-level delivery loss accounting (minimal
    # representation; per-sink disposition surfacing is V18-09). The batch
    # executor fills these from its run-scoped delivery accounting.
    records_failed: int = 0    # records lost (not delivered, filtered, or DLQ'd)
    dlq_succeeded: int = 0     # records durably delivered to the DLQ/spool
    dlq_failed: int = 0        # records whose DLQ delivery failed
    # V18-06: per-sink delivery disposition ({sink_key: {delivered, failed,
    # dlq}}) and DLQ disk-spool outcome ({spooled, failed}) — the maps the
    # worker's completion payload carries so the manager's run-history decode
    # records them. Empty when the run did not deliver/fail/DLQ anything.
    disposition: dict = field(default_factory=dict)
    spool: dict = field(default_factory=dict)

    @classmethod
    def from_context(
        cls,
        ctx: PipelineRunContext,
        status: RunStatus,
        error: str | None = None,
    ) -> RunResult:
        return cls(
            run_id=ctx.run_id,
            pipeline_name=ctx.pipeline_name,
            status=status,
            started_at=ctx.started_at,
            finished_at=datetime.now(UTC),
            records_in=ctx.records_in,
            records_out=ctx.records_out,
            records_skipped=ctx.records_skipped,
            bytes_in=ctx.bytes_in,
            bytes_out=ctx.bytes_out,
            error=error,
            dlq_count=ctx.dlq_count,
            errors=list(ctx.errors),
        )

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "pipeline": self.pipeline_name,
            "status": self.status.value,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "records_in": self.records_in,
            "records_out": self.records_out,
            "records_skipped": self.records_skipped,
            "bytes_in": self.bytes_in,
            "bytes_out": self.bytes_out,
            "dlq_count": self.dlq_count,
            "error": self.error,
            "errors": self.errors,
            "node": self.node_id or None,
            "records_failed": self.records_failed,
            "dlq_succeeded": self.dlq_succeeded,
            "dlq_failed": self.dlq_failed,
            "disposition": self.disposition,
            "spool": self.spool,
        }
