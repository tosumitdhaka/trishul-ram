"""PipelineExecutor — execution modes: batch_run(), stream_run(), dry_run()."""

from __future__ import annotations

import base64
import gc
import json
import logging
import os
import queue as _queue
import random
import re
import threading
import time
import uuid
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from tram.connectors.file_sink_common import extract_field_paths, validate_template_tokens
from tram.core.config import (
    rpc_max_concurrency,
)
from tram.core.config import (
    stream_flush_interval_seconds as _default_stream_flush_interval,
)
from tram.core.config import (
    stream_flush_records as _default_stream_flush_records,
)
from tram.core.context import PipelineRunContext, RunResult, RunStatus
from tram.core.exceptions import SourceError, TramError, WindowStateIntegrityError
from tram.interfaces.base_sink import SinkCommitReceipt
from tram.interfaces.base_source import AckDisposition, DecodedBatch
from tram.pipeline.state_store import DbTransformStateStore, TransformState
from tram.registry.registry import get_serializer, get_sink, get_source, get_transform
from tram.transforms.filter_rows import _compile_fast_expr as _compile_fast_condition
from tram.transforms.stateful import StatefulTransform

if TYPE_CHECKING:
    from tram.agent.metrics import PipelineStats
    from tram.models.pipeline import PipelineConfig
    from tram.persistence.file_tracker import ProcessedFileTracker
    from tram.pipeline.state_store import TransformStateStore

logger = logging.getLogger(__name__)


# V18-07 (plan E): the cooperative-stop check shared by every run loop. A run
# stops when its ``stop_event`` is set (the mid-run delivery mechanism — a
# drain or an admin stop sets it on the in-flight ``ActiveRun``) OR the single
# monotonic drain deadline has been reached (now + TRAM_DRAIN_TIMEOUT_S, the
# one deadline computed by the worker drain). There is deliberately no
# independent second timeout constant: ``deadline`` is always the plan-E
# deadline threaded from the worker drain.
def _stop_requested(stop_event, deadline: float | None) -> bool:
    if stop_event is not None and stop_event.is_set():
        return True
    return deadline is not None and time.monotonic() >= deadline


# V18-07: the terminal reason an interrupted run carries (V18-01 §8 outcome
# ``aborted`` with a drain reason). Distinguishes the deadline-expired stop
# from a plain cooperative-stop request so the completion payload is honest.
def _stop_reason(stop_event, deadline: float | None) -> str:
    if deadline is not None and time.monotonic() >= deadline:
        return "drained: worker drain deadline exceeded"
    return "interrupted: run stop requested"


def _make_evaluator():
    try:
        from simpleeval import DEFAULT_FUNCTIONS, EvalWithCompoundTypes
        funcs = dict(DEFAULT_FUNCTIONS)
        funcs.update({
            "round": round, "abs": abs, "int": int, "float": float,
            "str": str, "len": len, "min": min, "max": max,
        })
        return EvalWithCompoundTypes, funcs
    except ImportError:
        logger.warning(
            "simpleeval is not installed — condition-based routing is disabled. "
            "Install it with: pip install simpleeval"
        )
        return None, None


_EvalCls, _EVAL_FUNCS = _make_evaluator()


def _open_source_iter(source):
    """Open *source* preferring ``read_batches()`` when the source class implements it."""
    if callable(getattr(type(source), "read_batches", None)):
        return source.read_batches()
    return source.read()


def _payload_size_bytes(payload) -> int:
    """Best-effort byte size for raw source payloads and serialized sink payloads."""
    if payload is None:
        return 0
    if isinstance(payload, DecodedBatch):
        return payload.raw_bytes_len
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return len(payload)
    if isinstance(payload, str):
        return len(payload.encode("utf-8"))
    try:
        return len(json.dumps(payload, default=str).encode("utf-8"))
    except Exception:
        return len(str(payload).encode("utf-8"))


# One evaluator instance PER THREAD (issue #80 cost center 2, mirroring the
# filter_rows transform): the executor shares one instance across
# ``thread_workers`` chunk threads (and ``parallel_sinks`` fan-out threads),
# and simpleeval reads ``.names`` off the shared instance, so per-record name
# binding must never race. Each thread owns its instance; the parsed condition
# trees are immutable and shared read-only.
_thread_local = threading.local()


def _thread_evaluator():
    """Return the calling thread's condition evaluator, creating it lazily."""
    evaluator = getattr(_thread_local, "evaluator", None)
    if evaluator is None:
        evaluator = _EvalCls(names={}, functions=_EVAL_FUNCS)
        _thread_local.evaluator = evaluator
    return evaluator


_TEMPLATE_CACHE_MISS = object()


class _RunMetrics:
    """Per-run bound Prometheus child handles (P10) to avoid repeated .labels() lookups."""

    __slots__ = (
        "records_in",
        "records_out",
        "records_skip",
        "duration",
        "errors",
        "dlq_records",
        "stream_queue_depth",
    )

    def __init__(self, pipeline_name: str) -> None:
        from tram.metrics.registry import (
            DLQ_RECORDS,
            DURATION,
            ERRORS,
            RECORDS_IN,
            RECORDS_OUT,
            RECORDS_SKIP,
            STREAM_QUEUE_DEPTH,
        )

        self.records_in = RECORDS_IN.labels(pipeline=pipeline_name)
        self.records_out = RECORDS_OUT.labels(pipeline=pipeline_name)
        self.records_skip = RECORDS_SKIP.labels(pipeline=pipeline_name)
        self.duration = DURATION.labels(pipeline=pipeline_name)
        self.errors = ERRORS.labels(pipeline=pipeline_name)
        self.dlq_records = DLQ_RECORDS.labels(pipeline=pipeline_name)
        self.stream_queue_depth = STREAM_QUEUE_DEPTH.labels(pipeline=pipeline_name)


def _get_run_metrics(ctx: PipelineRunContext) -> _RunMetrics:
    metrics = getattr(ctx, "_tram_run_metrics", None)
    if metrics is None:
        metrics = _RunMetrics(ctx.pipeline_name)
        try:
            object.__setattr__(ctx, "_tram_run_metrics", metrics)
        except Exception:
            pass
    return metrics


def _ctx_batch_increment(
    ctx: PipelineRunContext,
    *,
    records_in: int = 0,
    records_out: int = 0,
    records_skipped: int = 0,
    bytes_in: int = 0,
    bytes_out: int = 0,
) -> None:
    """Batch multiple PipelineRunContext counter updates under a single lock acquisition."""
    if not (records_in or records_out or records_skipped or bytes_in or bytes_out):
        return
    lock = getattr(ctx, "_lock", None)
    if lock is not None:
        with lock:
            if records_in:
                ctx.records_in += records_in
            if records_out:
                ctx.records_out += records_out
            if records_skipped:
                ctx.records_skipped += records_skipped
            if bytes_in:
                ctx.bytes_in += bytes_in
            if bytes_out:
                ctx.bytes_out += bytes_out
    else:
        if records_in:
            ctx.inc_records_in(records_in)
        if records_out:
            ctx.inc_records_out(records_out)
        if records_skipped:
            ctx.inc_records_skipped(records_skipped)
        if bytes_in:
            ctx.inc_bytes_in(bytes_in)
        if bytes_out:
            ctx.inc_bytes_out(bytes_out)


def _filter_by_condition(
    records: list[dict], condition: str, *, _cache: dict[str, object] | None = None
) -> list[dict]:
    """Return subset of records where condition evaluates to truthy.

    Compile-once with fast-path AST compilation (P1): the condition is parsed
    once and compiled via ``_compile_fast_expr`` into a direct Python callable,
    falling back transparently to cached ``simpleeval`` AST evaluation only for
    expressions outside the fast-path grammar. Parse errors and eval errors
    both surface as ``TramError("Condition eval error: ...")``; empty input
    short-circuits without parsing.
    """
    if _EvalCls is None:
        raise TramError("simpleeval is required for conditional routing")
    if not records:
        # Parity with the per-record-loop implementation: an empty batch never
        # parsed the condition (and so never raised on a syntactically bad one).
        return []
    cache = _cache if _cache is not None else {}
    cached = cache.get(condition)
    if cached is None:
        try:
            parsed = _EvalCls.parse(condition)
        except Exception as exc:
            raise TramError(f"Condition eval error: {condition!r} — {exc}") from exc
        fast_eval = _compile_fast_condition(parsed)
        # Immutable tuple of (parsed AST, compiled callable|None); dict
        # read/assign is GIL-atomic — no lock is needed.
        cache[condition] = (parsed, fast_eval)
    else:
        parsed, fast_eval = cached

    if fast_eval is not None:
        result = []
        append = result.append
        try:
            for record in records:
                if fast_eval(record):
                    append(record)
            return result
        except Exception as exc:
            raise TramError(f"Condition eval error: {condition!r} — {exc}") from exc

    evaluator = _thread_evaluator()
    result = []
    append = result.append
    for record in records:
        evaluator.names = record
        try:
            if evaluator.eval(condition, previously_parsed=parsed):
                append(record)
        except Exception as exc:
            raise TramError(f"Condition eval error: {condition!r} — {exc}") from exc
    return result


_FILE_TEMPLATE_ATTRS = ("filename_template", "key_template", "blob_template")


def _lookup_record_segments(record: dict, segments: tuple[str, ...]) -> str:
    current: object = record
    for segment in segments:
        if not isinstance(current, dict) or segment not in current:
            return "unknown"
        current = current[segment]
    if current in (None, ""):
        return "unknown"
    return str(current)


def _lookup_record_field(record: dict, path: str) -> str:
    return _lookup_record_segments(record, tuple(path.split(".")))


def _compile_template_paths(
    template: str | None,
) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]] | None:
    if not template:
        return None
    field_paths = tuple(extract_field_paths(template))
    if not field_paths:
        return None
    split_paths = tuple(tuple(path.split(".")) for path in field_paths)
    return field_paths, split_paths


def _sink_filename_template(sink_cfg, sink_instance) -> str | None:
    for attr in _FILE_TEMPLATE_ATTRS:
        value = getattr(sink_cfg, attr, None) if sink_cfg is not None else None
        if isinstance(value, str):
            return value
        value = getattr(sink_instance, attr, None)
        if isinstance(value, str):
            return value
    return None


# V18-02: registration-time stash key for broker-unit identities. The stream
# runtimes resolve a broker unit's identity (``source_unit_id(meta)`` when the
# connector declares one, else the meta's broker coordinate fields) exactly
# once, at registration, and stash the resolved key into the meta so the shared
# processing paths (``_process_chunk`` / ``_process_records`` /
# ``_apply_global_transforms``) attribute delivery accounting to the same
# registered unit without carrying the source instance through every call.
_UNIT_KEY_META = "_tram_unit_key"


def _source_unit_key(meta: dict) -> tuple[str, str] | None:
    """Unit identity for delivery accounting / ack disposition.

    A broker unit's key stashed at stream registration (V18-02) is
    authoritative when present; otherwise the file identity
    (``source_path`` / ``source_filename``) decides — unchanged. Metas with
    neither identity register no unit and are never acked.
    """
    stashed = meta.get(_UNIT_KEY_META)
    if stashed is not None:
        return str(stashed[0]), str(stashed[1])
    source_path = str(meta.get("source_path", "") or "").strip()
    source_filename = str(meta.get("source_filename", "") or "").strip()
    if not source_path and not source_filename:
        return None
    return source_path, source_filename


def _broker_meta_unit_key(meta: dict) -> tuple[str, str] | None:
    """Generic broker-record identity from the meta's broker coordinate fields.

    Identity-driven — never by connector name. A meta carries a usable broker
    identity when it has either a record-coordinate family (``{ns}_topic`` +
    ``{ns}_partition`` + ``{ns}_offset`` — the Kafka family: partition/offset/
    epoch) or a delivery handle (``{ns}_delivery_tag`` — the AMQP family). The
    namespace ``ns`` is the shared prefix of the coordinate keys; the identity
    value joins the coordinates so the key is unique per broker record (the
    epoch is included when present so a re-polled record under a new session
    is its own unit).
    """
    for key in meta:
        if not isinstance(key, str) or not key.endswith("_partition"):
            continue
        ns = key[: -len("_partition")]
        if not ns:
            continue
        topic = meta.get(f"{ns}_topic")
        partition = meta.get(key)
        offset = meta.get(f"{ns}_offset")
        if topic is None or partition is None or offset is None:
            continue
        identity = f"{topic}/{partition}/{offset}"
        epoch = meta.get(f"{ns}_epoch")
        if epoch is not None:
            identity = f"{identity}@{epoch}"
        return ns, identity
    for key in meta:
        if not isinstance(key, str) or not key.endswith("_delivery_tag"):
            continue
        ns = key[: -len("_delivery_tag")]
        if not ns:
            continue
        tag = meta.get(key)
        if tag is None:
            continue
        queue = meta.get(f"{ns}_queue")
        identity = f"{queue}/{tag}" if queue is not None else str(tag)
        return ns, identity
    return None


def _stream_source_unit_key(source, meta: dict) -> tuple[str, str] | None:
    """Unit identity for stream unit registration (V18-02).

    File identity is unchanged. Broker coordinates identify each processing
    obligation (Kafka partition/offset/epoch; AMQP delivery tag), while the
    connector-declared durable identity remains the checkpoint key. The
    resolved key is stashed into the meta for shared delivery accounting.
    """
    key = _source_unit_key(meta)
    if key is not None:
        return key
    key = _broker_meta_unit_key(meta)
    if key is not None:
        meta[_UNIT_KEY_META] = key
        return key
    unit_id_fn = getattr(source, "source_unit_id", None)
    if callable(unit_id_fn):
        try:
            unit_id = unit_id_fn(meta)
        except Exception as exc:
            logger.warning(
                "Source unit identity lookup failed",
                extra={"source_type": type(source).__name__, "error": str(exc)},
            )
            unit_id = None
        # The interface contract is ``str | None``; a non-str (e.g. a mock
        # default) is not a usable identity.
        if isinstance(unit_id, str) and unit_id:
            key = ("unit", unit_id)
            meta[_UNIT_KEY_META] = key
            return key
    key = _broker_meta_unit_key(meta)
    if key is not None:
        meta[_UNIT_KEY_META] = key
        return key
    return None


def _stream_batch_broker(meta: dict) -> bool:
    return _broker_meta_unit_key(meta) is not None


def _broker_partition_frontier(meta: dict) -> tuple[tuple, int] | None:
    key = _broker_meta_unit_key(meta)
    if key is None:
        return None
    ns = key[0]
    offset = meta.get(f"{ns}_offset")
    if offset is None:
        return None
    return (ns, meta.get(f"{ns}_topic"), meta.get(f"{ns}_partition")), int(offset)


def _batch_source_unit_key(meta: dict) -> tuple[str, str] | None:
    """Register broker records separately from their durable partition identity."""
    key = _source_unit_key(meta)
    if key is None:
        key = _broker_meta_unit_key(meta)
        if key is not None:
            meta[_UNIT_KEY_META] = key
    return key


def _source_durable_unit_id(source, meta: dict) -> str | None:
    """The connector-declared durable replay identity for a checkpoint.

    Frozen §7 replay matrix: only ``source_unit_id(meta)`` is authoritative
    for the ``delivery_checkpoints`` row key — a unit without a durable
    identity is never delivery-checkpointed (strict retention is rejected at
    validation for such sources). The generic broker-coordinate key used for
    ack accounting is deliberately NOT used here: it embeds the frontier
    (offset), which would mint a new checkpoint row per record instead of
    advancing the ``(pipeline_name, source_unit)`` upsert in place.
    """
    unit_id_fn = getattr(source, "source_unit_id", None)
    if not callable(unit_id_fn):
        return None
    try:
        unit_id = unit_id_fn(meta)
    except Exception as exc:
        logger.warning(
            "Source unit identity lookup failed",
            extra={"source_type": type(source).__name__, "error": str(exc)},
        )
        return None
    if isinstance(unit_id, str) and unit_id:
        return unit_id
    return None


def _checkpoint_frontier(meta: dict) -> tuple[dict, int]:
    """Frontier payload + comparable scalar for a delivery checkpoint (§7).

    Broker units advance the committed offset (the ``{ns}_offset`` meta family
    — Kafka); one-shot/file units are insert-once — their unit identity
    already carries the position — so the scalar is 1.
    """
    for key in meta:
        if not isinstance(key, str) or not key.endswith("_offset"):
            continue
        value = meta.get(key)
        if isinstance(value, int) and value >= 0:
            return {"offset": value}, value
    return {"position": 1}, 1


def _sink_receipt_dict(receipt) -> dict:
    """Serialize one ``SinkCommitReceipt`` for the checkpoint payload."""
    return {
        "sink_key": receipt.sink_key,
        "tier": str(receipt.tier),
        "confirmed": receipt.confirmed,
        "notes": receipt.notes,
    }


def _augment_chunk_meta(meta: dict, ctx: PipelineRunContext) -> dict:
    """Attach stable run-scoped metadata used by sinks and filename templates."""
    enriched = dict(meta)
    enriched["pipeline_name"] = ctx.pipeline_name
    enriched["run_id"] = ctx.run_id
    enriched["run_timestamp"] = ctx.started_at.strftime("%Y%m%dT%H%M%S")
    return enriched


def _partition_records_for_template(
    records: list[dict],
    template: str | None,
    *,
    _compiled_paths: tuple[tuple[str, ...], tuple[tuple[str, ...], ...]] | None = None,
) -> list[tuple[dict[str, str], list[dict]]]:
    if _compiled_paths is not None:
        field_paths, split_paths = _compiled_paths
    else:
        if not template:
            return [({}, records)]
        compiled = _compile_template_paths(template)
        if compiled is None:
            return [({}, records)]
        field_paths, split_paths = compiled

    if not field_paths:
        return [({}, records)]

    if len(split_paths) == 1:
        segs0 = split_paths[0]
        path0 = field_paths[0]
        grouped_single: OrderedDict[str, list[dict]] = OrderedDict()
        for record in records:
            val = _lookup_record_segments(record, segs0)
            bucket = grouped_single.get(val)
            if bucket is None:
                grouped_single[val] = [record]
            else:
                bucket.append(record)
        return [({path0: val}, recs) for val, recs in grouped_single.items()]

    grouped: OrderedDict[tuple[str, ...], list[dict]] = OrderedDict()
    for record in records:
        key = tuple(_lookup_record_segments(record, segs) for segs in split_paths)
        bucket = grouped.get(key)
        if bucket is None:
            grouped[key] = [record]
        else:
            bucket.append(record)
    return [
        (dict(zip(field_paths, key)), recs)
        for key, recs in grouped.items()
    ]


def _dlq_spool_dir() -> str:
    """Directory for spooled DLQ envelopes (review D1 fallback).

    The primary DLQ sink usually fails for the same reason the primary sink
    did (a shared network partition), so a remote DLQ is not a safe last
    resort. When the DLQ write itself fails, the envelope is durably spooled
    to local disk instead of being dropped. Configurable via
    ``TRAM_DLQ_SPOOL_DIR``. In worker mode the default resolves under the
    ``TRAM_DATA_DIR`` root (``<data_dir>/dlq-spool``, following the
    ``TRAM_SCHEMA_DIR``/``TRAM_MIB_DIR`` pattern) so spooled envelopes land on
    the mounted data volume instead of the container overlay; standalone and
    manager mode default under ``~/.tram`` alongside the SQLite fallback DB.
    """
    configured = os.environ.get("TRAM_DLQ_SPOOL_DIR")
    if configured:
        return configured
    if os.environ.get("TRAM_MODE", "standalone").lower() == "worker":
        data_dir = os.environ.get("TRAM_DATA_DIR", "/data")
        return str(Path(data_dir).expanduser() / "dlq-spool")
    return "~/.tram/dlq-spool"


def _spool_dlq_envelope(
    envelope: dict,
    ctx: PipelineRunContext,
    error: str,
) -> str | None:
    """Write a failed DLQ envelope to the local disk spool (review D1).

    Returns the spool file path on success, or ``None`` when even the spool
    failed (then the record is genuinely lost and the failure is logged at
    ERROR with the ``DLQ_WRITE_FAILED`` counter incremented — the loud path,
    never a silent drop).
    """
    from tram.metrics.registry import DLQ_SPOOLED_TOTAL, DLQ_WRITE_FAILED

    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", ctx.pipeline_name)
    filename = (
        f"{safe_name}-{ctx.run_id}-"
        f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%f')}-{uuid.uuid4().hex[:8]}.json"
    )
    payload = dict(envelope)
    payload["_dlq_sink_error"] = str(error)
    try:
        spool_dir = Path(_dlq_spool_dir()).expanduser()
        spool_dir.mkdir(parents=True, exist_ok=True)
        path = spool_dir / filename
        path.write_text(json.dumps(payload))
        DLQ_SPOOLED_TOTAL.labels(pipeline=ctx.pipeline_name).inc()
        logger.error(
            "DLQ write failed — envelope spooled to disk",
            extra={
                "pipeline": ctx.pipeline_name,
                "spool_path": str(path),
                "error": str(error),
            },
        )
        return str(path)
    except Exception as spool_exc:
        DLQ_WRITE_FAILED.labels(pipeline=ctx.pipeline_name).inc()
        logger.error(
            "DLQ write failed and local spool failed — envelope lost",
            extra={
                "pipeline": ctx.pipeline_name,
                "error": str(error),
                "spool_error": str(spool_exc),
            },
        )
        return None


def _write_dlq_envelope(
    dlq_sink,
    ctx: PipelineRunContext,
    *,
    stage: str,
    error: str,
    record=None,
    raw: bytes | None = None,
    delivery=None,
) -> bool:
    """Write a DLQ envelope to the DLQ sink.

    A DLQ sink write failure never silently discards the record (review D1):
    the envelope is spooled to local disk as a durable fallback (replayable
    JSON file), or — when even the spool fails — surfaced via ERROR logs and
    the ``DLQ_WRITE_FAILED`` counter.

    *delivery* (when given) records the disk-spool outcome run-level
    (``record_spool``) so the completion payload can carry the spool/failure
    counters the manager's run-history decode reads.

    Returns True when the envelope is durably handled (DLQ write confirmed OR
    spooled to disk), False when both failed — the caller then treats the
    record as a failed-DLQ disposition (never a DLQ success, never an ack;
    plan C).
    """
    envelope: dict = {
        "_error": error,
        "_stage": stage,
        "_pipeline": ctx.pipeline_name,
        "_run_id": ctx.run_id,
        "_timestamp": datetime.now(UTC).isoformat(),
        "record": record,
    }
    if stage == "parse" and raw is not None:
        envelope["raw"] = base64.b64encode(raw).decode()
    try:
        dlq_sink.write(json.dumps(envelope).encode(), {})
        return True
    except Exception as dlq_exc:
        spooled = _spool_dlq_envelope(envelope, ctx, error=str(dlq_exc))
        if delivery is not None:
            delivery.record_spool(spooled is not None)
        return spooled is not None


def _load_malloc_trim():
    """Resolve ``libc.malloc_trim`` once at module import (Linux/glibc)."""
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6")
        fn = getattr(libc, "malloc_trim", None)
        if fn is None:
            return None
        fn.argtypes = [ctypes.c_size_t]
        fn.restype = ctypes.c_int
        return fn
    except Exception:
        return None


_MALLOC_TRIM = _load_malloc_trim()

_DEFAULT_POST_BATCH_TRIM_BYTES = 64 * 1024 * 1024  # 64 MiB
_batch_cleanup_local = threading.local()


def _post_batch_trim_bytes_threshold() -> int:
    raw = os.environ.get("TRAM_POST_BATCH_TRIM_BYTES")
    if raw is None:
        return _DEFAULT_POST_BATCH_TRIM_BYTES
    try:
        return max(int(raw), 0)
    except ValueError:
        return _DEFAULT_POST_BATCH_TRIM_BYTES


def _post_batch_trim_rss_mb_threshold() -> int | None:
    raw = os.environ.get("TRAM_POST_BATCH_TRIM_RSS_MB")
    if raw is None or not raw.strip():
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _current_process_rss_mb() -> float | None:
    """Current resident set size in MiB on Linux (``/proc/self/status`` VmRSS)."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) / 1024.0
    except OSError:
        pass
    return None


def _try_trim_process_heap() -> bool:
    """Best-effort release of unused process heap pages after large batch runs."""
    if _MALLOC_TRIM is None:
        return False
    try:
        return bool(_MALLOC_TRIM(0))
    except Exception:
        return False


def _batch_inflight_cap(thread_workers: int) -> int:
    """Bounded in-flight window for the threaded batch path (~2x workers).

    The producer never submits more than this many chunks ahead of completion.
    With ``thread_workers`` worker threads that keeps queued-but-unprocessed
    payloads bounded instead of buffering the entire source (RCA #16: an
    unbounded ``ThreadPoolExecutor`` queue doubles the peak heap at
    ``thread_workers=2`` and OOMKills the worker pod).
    """
    return max(1, thread_workers * 2)


def _effective_stream_flush_records(config: PipelineConfig) -> int:
    """Effective stream micro-batch record threshold (GH #78).

    Per-pipeline ``stream_flush_records`` overrides the
    ``TRAM_STREAM_FLUSH_RECORDS`` environment default (500, mirroring kafka
    ``max_poll_records``). ``1`` restores the pre-v1.6.0 per-message flush.
    """
    if config.stream_flush_records is not None:
        return config.stream_flush_records
    return _default_stream_flush_records()


def _effective_stream_flush_interval(config: PipelineConfig) -> float:
    """Effective stream micro-batch flush interval in seconds (GH #78).

    Per-pipeline ``stream_flush_interval_s`` overrides the
    ``TRAM_STREAM_FLUSH_INTERVAL_SECONDS`` environment default (1.0). This is
    the bounded end-to-end latency budget for buffered records: a flush fires
    when the oldest buffered record has waited this long, even if the record
    threshold has not been reached. ``0`` disables the interval trigger —
    records then flush only on the record threshold or the source batch end.
    """
    if config.stream_flush_interval_s is not None:
        return config.stream_flush_interval_s
    return _default_stream_flush_interval()


class _StreamFlushBuffer:
    """Thread-safe micro-batch buffer for the stream sink path (GH #78).

    Stream records are appended as they arrive (post-parse, post-global-
    transform); the buffer is drained and routed through the batch executor's
    sink path on three triggers:

      1. record threshold (``stream_flush_records``, default 500) — mirrors
         kafka ``max_poll_records``;
      2. flush interval (``stream_flush_interval_s``, default 1s) measured from
         the *oldest* buffered record — the bounded end-to-end latency budget;
      3. ``source_batch_end`` meta (set by the kafka source at each poll-batch
         boundary): replayable sources commit their offsets only once the
         executor resumes the generator past the batch's last message, so
         flushing at the boundary guarantees commit-after-flush (at-least-once,
         GH #78 design care 1).

    ``append`` returns True when a flush is due; the caller (a stream worker or
    the loop thread) then flushes. ``drain`` is atomic — concurrent drains hand
    out disjoint records — but that alone does NOT serialize the sink writes:
    two drains racing (the interval timer thread and a worker that crossed a
    trigger) would both write to the same sink instances concurrently. The
    executor therefore serializes every flush behind a per-run lock held across
    the drain AND the sink write (see ``stream_run``), so a flush is one atomic
    drain-and-write unit.
    """

    def __init__(self, record_threshold: int, interval_s: float) -> None:
        self._lock = threading.Lock()
        self._flush_cond = threading.Condition(self._lock)
        self._active_flushes = 0
        self._records: list[dict] = []
        self._meta: dict | None = None
        self._oldest_at: float | None = None
        self._contributors: list[tuple[dict, list[dict]]] = []
        self._completed: deque[tuple[dict, _UnitOutcome]] = deque()
        self.record_threshold = record_threshold
        self.interval_s = interval_s

    def append(
        self, records: list[dict], meta: dict, *, batch_end: bool = False
    ) -> bool:
        """Append post-transform records; True when the buffer should be flushed.

        The first chunk's (augmented) meta is kept as the flush write's meta —
        the batch sink path writes one batch per meta, so a flush is a
        super-chunk carrying the meta of its first contributing chunk.
        """
        broker_unit = _stream_batch_broker(meta)
        if not records and not batch_end and not broker_unit:
            return False
        with self._lock:
            if broker_unit:
                self._contributors.append((dict(meta), records))
                if self._oldest_at is None:
                    self._oldest_at = time.monotonic()
            if records:
                if not self._records:
                    self._meta = dict(meta)
                    self._oldest_at = time.monotonic()
                self._records.extend(records)
            if not self._records and not self._contributors:
                return False
            return (
                batch_end
                or len(self._records) >= self.record_threshold
                or len(self._contributors) >= self.record_threshold
                or (
                    self.interval_s > 0
                    and time.monotonic() - (self._oldest_at or 0.0) >= self.interval_s
                )
            )

    def due(self) -> bool:
        """True when the interval since the oldest buffered record has elapsed.

        ``interval_s <= 0`` disables the interval trigger (documented semantic:
        records then flush only on the record threshold or the source batch
        end) — a zero interval must not mean "flush every chunk".
        """
        with self._lock:
            return (
                bool(self._records or self._contributors)
                and self.interval_s > 0
                and time.monotonic() - (self._oldest_at or 0.0) >= self.interval_s
            )

    def drain(self, *, track_inflight: bool = False) -> tuple[list[dict], dict] | None:
        """Atomically take the buffered records + their representative meta.

        When *track_inflight* is True (used by ``_flush_stream_buffer``),
        increments ``_active_flushes`` atomically under ``_lock`` so callers of
        ``wait_inflight_flushes()`` block until the drained batch finishes its
        sink write and delivery accounting (Q3). Callers passing
        ``track_inflight=True`` MUST call ``end_flush()`` in a ``finally``
        block whenever ``drain()`` returns non-None.
        """
        with self._lock:
            if not self._records and not self._contributors:
                return None
            records, meta = self._records, self._meta
            meta = dict(meta or {})
            if self._contributors:
                meta["_stream_contributors"] = self._contributors
                self._contributors = []
            self._records = []
            self._meta = None
            self._oldest_at = None
            if track_inflight:
                self._active_flushes += 1
            return records, meta

    def end_flush(self) -> None:
        """Mark one tracked in-flight flush complete and wake waiters."""
        with self._flush_cond:
            if self._active_flushes > 0:
                self._active_flushes -= 1
            if self._active_flushes == 0:
                self._flush_cond.notify_all()

    def wait_inflight_flushes(self) -> None:
        """Block until every tracked in-flight flush has completed."""
        with self._flush_cond:
            while self._active_flushes > 0:
                self._flush_cond.wait()

    def is_idle(self) -> bool:
        """True when no records/contributors are buffered and no flush is in flight."""
        with self._lock:
            return (
                not self._records
                and not self._contributors
                and self._active_flushes == 0
            )

    def complete(self, entries: list[tuple[dict, _UnitOutcome]]) -> None:
        with self._lock:
            self._completed.extend(entries)

    def take_completed(self) -> list[tuple[dict, _UnitOutcome]]:
        with self._lock:
            completed = list(self._completed)
            self._completed.clear()
            return completed

    def has_completed(self) -> bool:
        with self._lock:
            return bool(self._completed)


class _DLQDeliveryError(TramError):
    """A DLQ write AND its local spool fallback both failed.

    Raised under ``on_error: dlq`` so the run pauses/stops and the affected
    source unit stays undecided (never acknowledged) — a failed DLQ is never
    a DLQ success (plan C).
    """


class _UnitOutcome:
    """Per-source-unit delivery accounting for ack disposition (V18-01 §7).

    ``records_in``/``delivered`` are accumulated per chunk by the batch sink
    path; ``filtered`` (condition-routed out — successful intentional
    non-delivery) is the residual after delivered + failed + DLQ'd are
    accounted. The disposition decides whether ``source.ack()`` may run.
    """

    __slots__ = (
        "meta", "records_in", "delivered", "filtered",
        "records_failed", "dlq_succeeded", "dlq_failed",
        "local_filter_eligible", "explicitly_filtered",
    )

    def __init__(self, meta: dict) -> None:
        self.meta = meta
        self.records_in = 0
        self.delivered = 0
        self.filtered = 0
        self.records_failed = 0
        self.dlq_succeeded = 0
        self.dlq_failed = 0
        # Opt-in only for a complete built-in LocalSource, row-filter batch lane.
        self.local_filter_eligible = False
        self.explicitly_filtered = 0

    def finish(self) -> None:
        """Compute the condition-filtered residual after the unit drains."""
        accounted = (
            self.delivered + self.records_failed
            + self.dlq_succeeded + self.dlq_failed
        )
        self.filtered = max(0, self.records_in - accounted)

    def disposition(self, on_error: str, *, allow_explicit_filter: bool = False) -> AckDisposition | None:
        """The unit's decided disposition, or None when undecided (never ack).

        delivered = sinks committed; filtered = condition-routed out (successful
        intentional non-delivery); dlq = durably in the DLQ/spool; dropped =
        explicit loss under ``on_error: continue``. Abort, exhausted retry, and
        failed DLQ leave the unit undecided.
        """
        if self.dlq_failed > 0:
            return None                      # failed-DLQ: undecided
        if self.dlq_succeeded > 0:
            return AckDisposition.DLQ
        if self.records_failed > 0:
            if on_error == "continue":
                return AckDisposition.DROPPED
            return None                      # abort / exhausted retry: undecided
        if self.delivered > 0:
            return AckDisposition.DELIVERED
        if self.records_in > 0:
            return AckDisposition.FILTERED
        if allow_explicit_filter and self.local_filter_eligible and self.explicitly_filtered > 0:
            return AckDisposition.FILTERED
        return None                          # no records — nothing decided


class _RunDeliveryAccounting:
    """Run-scoped delivery loss accounting for the batch path (plan C).

    Tracks per-source-unit outcomes (for ack disposition) AND run-level loss
    counters that decide the terminal outcome (``partial`` under continue).
    One instance per batch attempt; chunk processing mutates it from worker
    threads (thread_workers > 1), so every mutation is lock-protected.

    V18-06: also tracks per-sink delivery disposition (``delivered`` /
    ``failed`` / ``dlq`` per sink key) and the DLQ disk-spool outcome, so the
    completion payload can carry the per-sink disposition/spool maps the
    manager's run-history decode reads.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.units: dict[tuple[str, str], _UnitOutcome] = {}
        self.records_failed = 0
        self.dlq_succeeded = 0
        self.dlq_failed = 0
        # V18-06: DELIVERED units whose manager-authoritative checkpoint did
        # not commit — they stay pending (never acked) and the run can never
        # report clean success.
        self.checkpoint_pending = 0
        self.broker_gaps: dict[tuple, int] = {}
        # The pipeline's transform-state revision this attempt is based on
        # (the frozen §7 CAS base); seeded from hydration, advanced from
        # checkpoint responses.
        self.state_revision = 0
        # Per-sink delivery disposition: {sink_key: {delivered, failed, dlq}}.
        # Filled by the sink write path; emitted in the completion payload.
        self.sinks: dict[str, dict[str, int]] = {}
        # DLQ disk-spool outcome (review D1 fallback): spool_succeeded =
        # envelopes durably spooled after the DLQ sink write failed;
        # spool_failed = envelopes lost entirely (DLQ write AND spool failed).
        self.spool_succeeded = 0
        self.spool_failed = 0

    def register_unit(self, key: tuple[str, str], meta: dict) -> _UnitOutcome:
        with self._lock:
            unit = self.units.get(key)
            if unit is None:
                unit = _UnitOutcome(meta)
                self.units[key] = unit
            return unit

    def take_unit(self, key: tuple[str, str]) -> _UnitOutcome | None:
        """Pop and finish a unit's outcome at its finalize point."""
        with self._lock:
            unit = self.units.pop(key, None)
        if unit is not None:
            unit.finish()
        return unit

    def record_chunk(self, key, records_in: int, delivered: int) -> None:
        """Per-chunk delivery accounting (records delivered to >= 1 sink)."""
        with self._lock:
            unit = self.units.get(key) if key is not None else None
            if unit is not None:
                unit.records_in += records_in
                unit.delivered += delivered

    def record_explicit_filter(self, key, count: int) -> None:
        """Proven intentional non-delivery, distinct from an empty parse/buffer."""
        with self._lock:
            unit = self.units.get(key) if key is not None else None
            if unit is not None and unit.local_filter_eligible:
                unit.explicitly_filtered += count

    def record_loss(
        self,
        key,
        *,
        records_failed: int = 0,
        dlq_succeeded: int = 0,
        dlq_failed: int = 0,
    ) -> None:
        """Record record losses both run-level and on the unit (when keyed)."""
        with self._lock:
            self.records_failed += records_failed
            self.dlq_succeeded += dlq_succeeded
            self.dlq_failed += dlq_failed
            unit = self.units.get(key) if key is not None else None
            if unit is not None:
                unit.records_failed += records_failed
                unit.dlq_succeeded += dlq_succeeded
                unit.dlq_failed += dlq_failed

    def record_sink(
        self,
        sink_key: str,
        *,
        delivered: int = 0,
        failed: int = 0,
        dlq: int = 0,
    ) -> None:
        """Per-sink disposition accounting (delivered/failed/DLQ'd records).

        Keyed by the sink's disposition key (the connector type string);
        ``sink_key`` may be empty (dynamic/legacy sink tuples) — empty keys
        are skipped so the disposition map only names configured sinks.
        """
        if not sink_key:
            return
        with self._lock:
            entry = self.sinks.get(sink_key)
            if entry is None:
                entry = {"delivered": 0, "failed": 0, "dlq": 0}
                self.sinks[sink_key] = entry
            if delivered:
                entry["delivered"] += delivered
            if failed:
                entry["failed"] += failed
            if dlq:
                entry["dlq"] += dlq

    def record_spool(self, spool_ok: bool) -> None:
        """Record one DLQ disk-spool outcome (True = durably spooled)."""
        with self._lock:
            if spool_ok:
                self.spool_succeeded += 1
            else:
                self.spool_failed += 1

    def sink_disposition_map(self) -> dict[str, dict[str, int]]:
        """The per-sink disposition map for the completion payload.

        Drops zero-count keys so a sink that neither delivered, failed, nor
        DLQ'd anything is not named in the payload ("where present").
        """
        with self._lock:
            return {
                key: {k: v for k, v in entry.items() if v}
                for key, entry in self.sinks.items()
                if any(entry.values())
            }

    def spool_counters(self) -> dict[str, int]:
        """The spool/failure counters for the completion payload, or {}."""
        with self._lock:
            counters = {}
            if self.spool_succeeded:
                counters["spooled"] = self.spool_succeeded
            if self.spool_failed:
                counters["failed"] = self.spool_failed
            return counters

    def record_checkpoint_pending(self) -> None:
        """Count a DELIVERED unit whose checkpoint did not commit (strict)."""
        with self._lock:
            self.checkpoint_pending += 1

    def has_pending_checkpoints(self) -> bool:
        with self._lock:
            return self.checkpoint_pending > 0

    def has_loss(self) -> bool:
        with self._lock:
            return self.records_failed > 0 or self.dlq_failed > 0


class CheckpointError(Exception):
    """A delivery-checkpoint POST failed (timeout, HTTP error, rejection).

    The caller decides the disposition: legacy pipelines keep today's
    behavior, strict pipelines leave the unit pending (no ack) so replay
    retries the checkpoint.
    """


class CheckpointResult:
    """Parsed manager response for one checkpoint POST (frozen §7)."""

    __slots__ = ("committed", "already_committed", "checkpoint_id", "state_revision")

    def __init__(
        self,
        *,
        committed: bool,
        already_committed: bool,
        checkpoint_id: str | None,
        state_revision: int | None,
    ) -> None:
        self.committed = committed
        self.already_committed = already_committed
        self.checkpoint_id = checkpoint_id
        self.state_revision = state_revision


class CheckpointClient:
    """Worker-mode delivery-checkpoint client (frozen V18-01 §7).

    POSTs to the manager's ``/api/internal/checkpoint`` authenticated with the
    shared internal API key (the same machine-key mode ``run-complete`` uses).
    The attempt identity (``generation``, ``attempt_id``) is bound at
    construction — the wiring lane builds one client per run from the
    admission. ``transport`` is a test seam (``httpx.MockTransport``).
    """

    _CHECKPOINT_TIMEOUT = 10.0

    def __init__(
        self,
        manager_url: str,
        api_key: str = "",
        *,
        generation: int | None = None,
        attempt_id: str = "",
        transport: httpx.BaseTransport | None = None,
        timeout: float | None = None,
    ) -> None:
        self.manager_url = manager_url.rstrip("/")
        self.api_key = api_key
        self.generation = generation
        self.attempt_id = attempt_id
        self._transport = transport
        self._timeout = timeout if timeout is not None else self._CHECKPOINT_TIMEOUT

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self._timeout, transport=self._transport)

    def _headers(self) -> dict[str, str] | None:
        return {"X-API-Key": self.api_key} if self.api_key else None

    def checkpoint(
        self,
        *,
        pipeline_name: str,
        run_id: str,
        source_unit: str,
        frontier: dict,
        frontier_seq: int,
        sink_receipts: list[dict],
        state: dict,
        config_sha256: str = "",
        state_base_revision: int = 0,
    ) -> CheckpointResult:
        """POST one delivery checkpoint; returns the parsed manager response.

        Raises :class:`CheckpointError` on timeout, HTTP error, or a rejected
        writer (409 stale state revision).
        """
        url = f"{self.manager_url}/api/internal/checkpoint"
        payload = {
            "pipeline_name": pipeline_name,
            "generation": self.generation,
            "attempt_id": self.attempt_id,
            "run_id": run_id,
            "source_unit": source_unit,
            "frontier": frontier,
            "frontier_seq": frontier_seq,
            "sink_receipts": sink_receipts,
            "state": state,
            "config_sha256": config_sha256,
            "state_base_revision": state_base_revision,
        }
        try:
            with self._client() as client:
                resp = client.post(url, json=payload, headers=self._headers())
            if resp.status_code == 409:
                raise CheckpointError(
                    f"checkpoint rejected (stale state revision): {resp.text}"
                )
            resp.raise_for_status()
            data = resp.json()
        except CheckpointError:
            raise
        except Exception as exc:
            raise CheckpointError(f"checkpoint POST failed: {exc}") from exc
        return CheckpointResult(
            committed=not data.get("already_committed", False),
            already_committed=bool(data.get("already_committed", False)),
            checkpoint_id=data.get("checkpoint_id"),
            state_revision=data.get("state_revision"),
        )


class _CheckpointGate:
    """Per-run delivery-checkpoint gate (frozen §7) — the ack gate's manager
    side.

    Assembled once per run (per batch attempt) and threaded to every unit
    finalize point. Wraps the executor's checkpoint client, the run's stateful
    transforms, and the config fingerprint so the ack gate can ask "is this
    DELIVERED unit authoritatively committed?" and, on a duplicate, restore
    the committed state. ``check_unit`` returns True when the ack may proceed;
    for a strict pipeline a checkpoint that cannot be confirmed leaves the
    unit PENDING (never acknowledged) so replay retries it.
    """

    def __init__(
        self,
        executor: PipelineExecutor,
        *,
        config,
        transforms: list,
        config_sha256: str,
    ) -> None:
        self._executor = executor
        self._config = config
        self._transforms = transforms
        self._config_sha256 = config_sha256

    @property
    def strict(self) -> bool:
        """delivery.contract == strict (the executor reads config groups the
        same way it reads every other pipeline group)."""
        delivery = getattr(self._config, "delivery", None)
        return bool(getattr(delivery, "contract", "legacy") == "strict")

    def check_unit(
        self,
        source,
        meta: dict,
        receipts: list,
        ctx: PipelineRunContext,
        delivery: _RunDeliveryAccounting | None,
    ) -> bool:
        """Attempt the delivery checkpoint for one DELIVERED unit.

        Returns True when the ack may proceed: the manager committed the
        checkpoint, the unit was already committed (duplicate — the committed
        state is restored and the ack retried, never a re-transform), or the
        pipeline is legacy (the checkpoint is best-effort and never gates the
        ack). Returns False for a strict pipeline when the checkpoint cannot
        be confirmed — the unit stays pending.
        """
        client = self._executor._checkpoint_client
        if client is None:
            # No checkpoint reachable (standalone offline, unwired lane):
            # legacy keeps today's behavior; strict fails closed — never ack
            # without the manager-authoritative commit.
            if self.strict and delivery is not None:
                delivery.record_checkpoint_pending()
            return not self.strict
        unit_id = _source_durable_unit_id(source, meta)
        if unit_id is None:
            # No durable replay identity — nothing to checkpoint. Legacy acks
            # as today; strict is a validation-rejected configuration and the
            # unit stays pending rather than acking uncommitted.
            if self.strict and delivery is not None:
                delivery.record_checkpoint_pending()
            return not self.strict
        frontier_json, frontier_seq = _checkpoint_frontier(meta)
        state_blob = self._executor._collect_state_blob(self._transforms)
        base_revision = delivery.state_revision if delivery is not None else 0
        try:
            result = client.checkpoint(
                pipeline_name=self._config.name,
                run_id=ctx.run_id,
                source_unit=unit_id,
                frontier=frontier_json,
                frontier_seq=frontier_seq,
                sink_receipts=[_sink_receipt_dict(r) for r in receipts],
                state=state_blob,
                config_sha256=self._config_sha256,
                state_base_revision=base_revision,
            )
        except CheckpointError as exc:
            logger.error(
                "Delivery checkpoint failed — unit stays pending (no ack)",
                extra={
                    "pipeline": self._config.name,
                    "run_id": ctx.run_id,
                    "source_unit": unit_id,
                    "error": str(exc),
                },
            )
            if self.strict and delivery is not None:
                delivery.record_checkpoint_pending()
            return not self.strict
        if delivery is not None:
            delivery.state_revision = (
                result.state_revision
                if result.state_revision is not None
                else base_revision
            )
        if result.already_committed:
            # Duplicate of an earlier commit (e.g. a lost ack retried): the
            # committed state is authoritative — restore it and retry the ack,
            # never reapplying transforms or re-emitting recorded outputs.
            self._executor._restore_committed_state(
                self._config, self._transforms, self._config_sha256
            )
        return True


class PipelineExecutor:
    """Executes pipeline configurations in batch or stream mode."""

    def __init__(
        self,
        file_tracker: ProcessedFileTracker | None = None,
        state_store: TransformStateStore | None = None,
        checkpoint_client: CheckpointClient | None = None,
    ) -> None:
        self._last_refill: float = 0.0
        self._tokens: float = 0.0
        self._rate_lock = threading.Lock()  # guards _tokens and _last_refill
        self._file_tracker = file_tracker
        # Durable transform-state store (design F.1 §3.2b) — None disables
        # persistence entirely (stateful transforms then stay in-memory only,
        # which is correct for single-run manual execution).
        self._state_store = state_store
        # V18-06: the manager-authoritative delivery-checkpoint client (frozen
        # §7). None means no checkpoint reachable — legacy pipelines keep
        # today's behavior; strict pipelines fail closed (never ack a DELIVERED
        # unit without the authoritative commit).
        self._checkpoint_client = checkpoint_client
        # Circuit breaker state: {sink_key: (failure_count, open_until_monotonic)}
        self._cb_state: dict[str, tuple[int, float]] = {}
        self._cb_lock = threading.Lock()
        # Compile-once sink-condition cache: {condition string: parsed AST}.
        # Instance-scoped so growth is bounded by the configured sink
        # conditions of the runs this executor performs.
        self._condition_cache: dict[str, object] = {}
        self._template_paths_cache: dict[
            str, tuple[tuple[str, ...], tuple[tuple[str, ...], ...]] | None
        ] = {}
        # Per-transform locks for stateful transforms or custom transforms that
        # mutate instance attributes inside set_runtime_meta() under thread_workers > 1.
        self._transform_locks: dict[int, threading.RLock] = {}
        self._transform_locks_guard = threading.Lock()

    # ── Rate limiting ────────────────────────────────────────────────────────────

    def _rate_limit(self, rps: float) -> None:
        """Token-bucket rate limiter. Blocks until a token is available.

        Thread-safe: _tokens and _last_refill are protected by _rate_lock.
        Note: rate_limit_rps is approximate when thread_workers > 1 because
        the sleep happens outside the lock to avoid holding it during sleep.

        A non-positive *rps* is a configuration error (rejected by the model's
        ``gt=0`` constraint) — fail loudly as such rather than with a raw
        ZeroDivisionError from the token math.
        """
        if rps is None or rps <= 0:
            raise ValueError(f"rate_limit_rps must be > 0, got {rps!r}")
        with self._rate_lock:
            now = time.monotonic()
            elapsed = now - self._last_refill
            self._tokens = min(rps, self._tokens + elapsed * rps)
            self._last_refill = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                sleep_time = 0.0
            else:
                sleep_time = (1.0 - self._tokens) / rps
                self._tokens = 0.0
                self._last_refill = time.monotonic()
        if sleep_time > 0:
            time.sleep(sleep_time)

    # ── Internal helpers ─────────────────────────────────────────────────────

    def _build_source(self, config: PipelineConfig):
        src_cls = get_source(config.source.type)
        src_conf = config.source.model_dump()
        src_conf["_pipeline_name"] = config.name   # connectors use as default group/queue id
        if config.source.type == "kafka":
            # Intake completion cannot commit records whose delivery is undecided.
            src_conf["_ack_managed"] = True
        if config.source.type == "snmp_poll" and config.schedule.type != "stream":
            src_conf["_completion_managed"] = True
        if self._file_tracker is not None:
            src_conf["_file_tracker"] = self._file_tracker
        return src_cls(src_conf)

    def _build_sinks(self, config: PipelineConfig) -> list[tuple]:
        """Returns list of (sink_instance, condition_str|None, sink_transforms, sink_cfg, per_sink_ser|None)."""
        result = []
        try:
            for sink_cfg in config.sinks:
                sink_cls = get_sink(sink_cfg.type)
                condition = getattr(sink_cfg, "condition", None)
                sink_transforms = []
                pipeline_ctx = {"name": config.name, "source": config.source.model_dump()}
                for t_cfg in getattr(sink_cfg, "transforms", []):
                    t_cls = get_transform(t_cfg.type)
                    d = t_cfg.model_dump(exclude_unset=True)
                    d["_pipeline"] = pipeline_ctx
                    sink_transforms.append(t_cls(d))
                if sink_transforms:
                    from tram.pipeline.transform_fusion import fuse_transforms

                    sink_transforms = fuse_transforms(sink_transforms)
                # Per-sink serializer_out override (None → use global serializer_out)
                per_sink_ser = None
                sink_ser_cfg = getattr(sink_cfg, "serializer_out", None)
                if sink_ser_cfg is not None:
                    ser_cls = get_serializer(sink_ser_cfg.type)
                    per_sink_ser = ser_cls(sink_ser_cfg.model_dump())
                sink_instance = sink_cls(sink_cfg.model_dump())
                template = _sink_filename_template(sink_cfg, sink_instance)
                if template is not None and template not in self._template_paths_cache:
                    self._template_paths_cache[template] = _compile_template_paths(template)
                result.append((sink_instance, condition, sink_transforms, sink_cfg, per_sink_ser))
        except Exception:
            self._close_sinks(result)
            raise
        return result

    def _build_dlq_sink(self, config: PipelineConfig):
        """Build the DLQ sink instance, or None if not configured."""
        if config.dlq is None:
            return None
        sink_cls = get_sink(config.dlq.type)
        return sink_cls(config.dlq.model_dump())

    def _build_serializer_in(self, config: PipelineConfig):
        ser_cls = get_serializer(config.serializer_in.type)
        return ser_cls(config.serializer_in.model_dump())

    def _build_serializer_out(self, config: PipelineConfig):
        if config.serializer_out is None:
            from tram.serializers.json_serializer import JsonSerializer
            return JsonSerializer({})
        ser_cls = get_serializer(config.serializer_out.type)
        return ser_cls(config.serializer_out.model_dump())

    def _build_transforms(self, config: PipelineConfig) -> list:
        pipeline_ctx = {"name": config.name, "source": config.source.model_dump()}
        transforms = []
        for idx, t_cfg in enumerate(config.transforms):
            t_cls = get_transform(t_cfg.type)
            d = t_cfg.model_dump(exclude_unset=True)
            d["_pipeline"] = pipeline_ctx
            transform = t_cls(d)
            if isinstance(transform, StatefulTransform):
                # Stable state blob key: transform type + position in the
                # transforms list (design F.1 §3.2a).
                transform.state_key = f"{t_cfg.type}:{idx}"
            transforms.append(transform)
        from tram.pipeline.transform_fusion import fuse_transforms

        return fuse_transforms(transforms)

    # ── Stateful transform state (design F.1 §3.2c) ────────────────────────

    @staticmethod
    def _stateful_transforms(transforms: list) -> list:
        return [t for t in transforms if isinstance(t, StatefulTransform)]

    @staticmethod
    def _apply_state(transforms: list, blob: dict) -> None:
        """Hydrate stateful transforms from a blob (best-effort per transform)."""
        for transform in transforms:
            if not isinstance(transform, StatefulTransform):
                continue
            try:
                transform.set_state(blob.get(transform.state_key, {}))
            except Exception as exc:
                logger.warning(
                    "Transform state hydration failed",
                    extra={"state_key": transform.state_key, "error": str(exc)},
                )

    def _hydrate_structured_window(
        self, config: PipelineConfig, transforms: list, config_sha256: str
    ) -> TransformState:
        """Preflight before constructing source/sink or entering the run.

        No transparent conversion or remote activation: a true empty row is
        permitted, otherwise a single matching v2 row must decode completely.
        """
        if self._checkpoint_client is not None:
            raise WindowStateIntegrityError("window_aggregate: structured_v2 checkpoint mode unsupported")
        # Resolve actual directory identity (including symlinks), not just YAML
        # strings. v2 is a fresh, isolated one-file input/output workflow.
        source_root = Path(config.source.path).resolve()
        sink_root = Path(config.sinks[0].path).resolve()
        if source_root.is_relative_to(sink_root) or sink_root.is_relative_to(source_root):
            raise WindowStateIntegrityError(
                "window_aggregate: structured_v2 requires separate non-overlapping input/output directories"
            )
        if self._state_store is None:
            return TransformState(state={}, config_sha256="")
        if (
            type(self._state_store) is not DbTransformStateStore
            or not self._state_store.supports_structured_windows
            or not config_sha256
        ):
            raise WindowStateIntegrityError("window_aggregate: structured_v2 requires standalone SQLite and config identity")
        loaded = self._state_store.get_strict(config.name)
        if loaded is None:
            return TransformState(state={}, config_sha256="")
        transform, = transforms
        if (
            loaded.config_sha256 != config_sha256
            or type(loaded.state) is not dict
            or set(loaded.state) != {transform.state_key}
        ):
            raise WindowStateIntegrityError(
                "window_aggregate: existing state/config incompatible; original state retained"
            )
        try:
            transform.set_state(loaded.state[transform.state_key])
        except WindowStateIntegrityError:
            raise
        except Exception as exc:
            raise WindowStateIntegrityError(
                "window_aggregate: invalid structured_v2 state; original state retained"
            ) from exc
        return loaded

    def _save_structured_window(
        self, config: PipelineConfig, transforms: list, config_sha256: str, run_id: str
    ) -> None:
        if self._state_store is None:
            return
        transform, = transforms
        blob = transform.get_state()
        try:
            # Validate the exact format we are about to persist, not a
            # best-effort collection that silently substitutes {}.
            transform._validate_structured_state(blob)
        except Exception as exc:
            raise WindowStateIntegrityError(
                "window_aggregate: invalid state at save; reconcile any sink receipts before retry"
            ) from exc
        self._state_store.put_strict(
            config.name, {transform.state_key: blob}, config_sha256, run_id
        )

    def _hydrate_state_from_store(
        self, config: PipelineConfig, transforms: list, config_sha256: str
    ) -> TransformState:
        """Load the pipeline's durable state and hydrate stateful transforms.

        Returns the *in-run snapshot* (the state as loaded, carrying the
        frozen §7 CAS identity — ``revision``/``generation``) so a retry
        rebuild can re-hydrate from the same snapshot — a failed attempt's
        partial writes are discarded (design §3.2c) — and so the run's
        checkpoint gate adopts the stored revision as its CAS base (a run
        starting against an advanced row sends the hydrated revision, never
        0). Discards the blob on config-sha mismatch (D.2 §6.1 pattern → one
        first-sight interval). Always returns a snapshot (empty when no store
        / no stateful transforms / no state).
        """
        if self._state_store is None or not self._stateful_transforms(transforms):
            return TransformState(state={}, config_sha256="")
        try:
            loaded = self._state_store.get(config.name)
        except Exception as exc:
            logger.warning(
                "Transform state load failed — continuing unhydrated",
                extra={"pipeline": config.name, "error": str(exc)},
            )
            return TransformState(state={}, config_sha256="")
        if loaded is None:
            return TransformState(state={}, config_sha256="")
        if config_sha256 and loaded.config_sha256 != config_sha256:
            logger.info(
                "Transform state discarded — config_sha256 mismatch",
                extra={"pipeline": config.name},
            )
            return TransformState(state={}, config_sha256="")
        self._apply_state(transforms, loaded.state)
        # Normalize the store's return into the snapshot contract (the store
        # Protocol is duck-typed; a minimal/legacy return may omit the CAS
        # identity — treat it as revision 0, generation None).
        return TransformState(
            state=loaded.state,
            config_sha256=getattr(loaded, "config_sha256", ""),
            revision=int(getattr(loaded, "revision", 0) or 0),
            generation=getattr(loaded, "generation", None),
        )

    @staticmethod
    def _collect_state_blob(transforms: list) -> dict:
        """Collect every stateful transform's blob ({state_key: blob}).

        The transform-state payload a delivery checkpoint carries (frozen §7);
        shared with ``_save_state_to_store`` so the checkpointed blob and the
        persisted blob are collected identically. Best-effort per transform.
        """
        blob: dict = {}
        for transform in PipelineExecutor._stateful_transforms(transforms):
            try:
                blob[transform.state_key] = transform.get_state() or {}
            except Exception as exc:
                blob[transform.state_key] = {}
                logger.warning(
                    "Transform state collection failed",
                    extra={"state_key": transform.state_key, "error": str(exc)},
                )
        return blob

    def _restore_committed_state(
        self, config: PipelineConfig, transforms: list, config_sha256: str
    ) -> None:
        """Rehydrate stateful transforms from the manager's committed blob.

        Called when a checkpoint reports ``already_committed``: the unit was
        previously committed and its state is authoritative — restore it
        instead of letting the duplicate pass's in-memory mutations ride
        forward, and never reapply transforms or re-emit recorded outputs.
        Best-effort: a restore failure logs and leaves the transforms as-is
        (the ack still proceeds — the unit IS committed).
        """
        if self._state_store is None:
            return
        try:
            loaded = self._state_store.get(config.name)
        except Exception as exc:
            logger.warning(
                "Committed state restore failed",
                extra={"pipeline": config.name, "error": str(exc)},
            )
            return
        if loaded is None:
            return
        if config_sha256 and loaded.config_sha256 != config_sha256:
            logger.info(
                "Committed state discarded — config_sha256 mismatch",
                extra={"pipeline": config.name},
            )
            return
        self._apply_state(transforms, loaded.state)

    def _save_state_to_store(
        self, config: PipelineConfig, transforms: list, config_sha256: str, run_id: str
    ) -> None:
        """Collect stateful transforms' blobs and persist them (best-effort)."""
        if self._state_store is None:
            return
        if not self._stateful_transforms(transforms):
            return
        blob = self._collect_state_blob(transforms)
        try:
            self._state_store.put(config.name, blob, config_sha256, run_id=run_id)
        except Exception as exc:
            logger.warning(
                "Transform state save failed — counters self-heal over the "
                "longer interval",
                extra={"pipeline": config.name, "error": str(exc)},
            )

    @staticmethod
    def _close_stateful_transforms(
        transforms: list,
        flush: bool = False,
        flush_resolver=None,
    ) -> list:
        """Best-effort ``close(flush)`` on stateful transforms at run end.

        Returns the partial-output records a transform emitted during close
        (``window_aggregate`` returns its flushed open windows on ``flush=True``;
        transforms whose ``close`` is a no-op return ``None``). Batch runs pass
        ``flush=False`` per tick — flushing per tick would emit a partial window
        record and then re-emit the same window after state rehydration (double
        counting); a manual flush run passes ``flush=True`` (authoritative over
        each transform's ``flush_on_close`` field). The stream ``finally``
        passes a ``flush_resolver`` — a callable(transform) → bool consulted
        per transform — so each stateful transform's ``flush_on_close`` field
        gates its graceful-stop flush, and a crash path resolves to ``False``
        (windows stay in state for a redispatch to continue).
        """
        emitted: list = []
        for transform in transforms:
            if not isinstance(transform, StatefulTransform):
                continue
            try:
                effective = flush if flush_resolver is None else flush_resolver(transform)
                out = transform.close(flush=effective)
            except Exception as exc:
                logger.warning(
                    "Stateful transform close failed",
                    extra={"state_key": transform.state_key, "error": str(exc)},
                )
                continue
            if isinstance(out, (list, tuple)):
                emitted.extend(out)
        return emitted

    def _route_stateful_flush_records(
        self,
        config: PipelineConfig,
        flush_records: list,
        serializer_out,
        sinks: list[tuple],
        ctx: PipelineRunContext,
        dlq_sink=None,
        sink_cb_keys: list[str] | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
        strict: bool = False,
    ) -> None:
        """Write partial-window records from ``close(flush=True)`` to the sinks.

        Runs after the chunk loop (in the flush path / stream finally) so a
        stopped or flushed pipeline does not silently lose its open windows.
        Failures are logged, never raised (the run result is already decided).
        """
        if not flush_records:
            return
        try:
            meta = {}
            if strict:
                meta = _augment_chunk_meta(meta, ctx)
                # A completed source publication resets part counters. Put
                # partial close output in a distinct namespace within this
                # uniquely identified run, never reusing a completed filename.
                meta["run_id"] = f"{ctx.run_id}-window-flush"
            delivered = self._process_records(
                flush_records,
                meta,
                [],
                serializer_out,
                sinks,
                ctx,
                config.on_error,
                dlq_sink=dlq_sink,
                parallel_sinks=getattr(config, "parallel_sinks", False),
                sink_cb_keys=sink_cb_keys,
                sink_pool=sink_pool,
            )
            if strict and not delivered:
                raise WindowStateIntegrityError("window_aggregate: partial flush delivery unconfirmed")
        except Exception as exc:
            if strict:
                raise WindowStateIntegrityError("window_aggregate: partial flush delivery failed") from exc
            logger.warning(
                "Stateful flush records not delivered to sinks",
                extra={"pipeline": config.name, "error": str(exc)},
            )

    @staticmethod
    def _post_batch_cleanup(
        config: PipelineConfig,
        *,
        bytes_in: int | None = None,
        force: bool = False,
    ) -> bool:
        """Reclaim temporary batch-run heap without affecting stream workers.

        Skips the expensive full gen-2 ``gc.collect()`` + ``malloc_trim(0)``
        for small/medium batches below ``TRAM_POST_BATCH_TRIM_BYTES`` (default
        64 MiB) when process RSS is also below ``TRAM_POST_BATCH_TRIM_RSS_MB``
        (if configured). Direct calls without ``bytes_in`` (or with
        ``force=True``) always run cleanup.
        """
        if not force:
            effective_bytes = (
                bytes_in
                if bytes_in is not None
                else getattr(_batch_cleanup_local, "bytes_in", None)
            )
            if effective_bytes is not None:
                bytes_threshold = _post_batch_trim_bytes_threshold()
                rss_threshold = _post_batch_trim_rss_mb_threshold()
                rss_exceeded = False
                if rss_threshold is not None:
                    current_rss = _current_process_rss_mb()
                    rss_exceeded = current_rss is not None and current_rss >= rss_threshold
                if effective_bytes < bytes_threshold and not rss_exceeded:
                    logger.debug(
                        "Post-batch cleanup skipped (below threshold)",
                        extra={
                            "pipeline": config.name,
                            "bytes_in": effective_bytes,
                            "threshold_bytes": bytes_threshold,
                        },
                    )
                    return False

        gc.collect()
        trimmed = _try_trim_process_heap()
        logger.debug(
            "Post-batch cleanup completed",
            extra={"pipeline": config.name, "heap_trimmed": trimmed},
        )
        return True

    @staticmethod
    def _set_transform_runtime_meta(transform, meta: dict) -> None:
        """Pass per-chunk metadata to transforms that opt into it."""
        setter = getattr(transform, "set_runtime_meta", None)
        if callable(setter):
            setter(meta)

    def _get_transform_lock(self, transform) -> threading.RLock:
        """Return a stable RLock for a stateful or non-thread-safe transform."""
        own_lock = getattr(transform, "_state_lock", None)
        if own_lock is not None:
            return own_lock
        key = id(transform)
        with self._transform_locks_guard:
            lock = self._transform_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._transform_locks[key] = lock
            return lock

    def _apply_transform(self, transform, records: list[dict], meta: dict) -> list[dict]:
        """Apply *transform* safely across worker threads without _meta races.

        Stateful transforms and custom transforms implementing ``set_runtime_meta``
        without thread-local storage serialize ``set_runtime_meta`` + ``apply``
        under a per-transform lock. Transforms advertising ``_thread_safe_meta``
        (e.g. ``InjectMetaTransform``) run lock-free with thread-local metadata.
        """
        is_stateful = isinstance(transform, StatefulTransform)
        has_setter = callable(getattr(transform, "set_runtime_meta", None))
        needs_lock = is_stateful or (
            has_setter and not getattr(transform, "_thread_safe_meta", False)
        )
        if needs_lock:
            with self._get_transform_lock(transform):
                if has_setter:
                    self._set_transform_runtime_meta(transform, meta)
                return transform.apply(records)
        if has_setter:
            self._set_transform_runtime_meta(transform, meta)
        return transform.apply(records)

    @staticmethod
    def _make_sink_cb_key(config: PipelineConfig, index: int) -> str:
        """Stable circuit-breaker key that survives object re-creation.

        Keyed by (pipeline_name, sink_type, sink_index) rather than
        ``id(sink_instance)`` to prevent misidentification when a sink object
        is garbage-collected and a new one lands at the same memory address.
        """
        sink_type = config.sinks[index].type if index < len(config.sinks) else "unknown"
        return f"{config.name}:{sink_type}:{index}"

    @staticmethod
    def _finalize_source_for_sinks(
        sinks: list[tuple],
        meta: dict,
        *,
        success: bool,
        ctx: PipelineRunContext | None = None,
    ) -> bool:
        """Run each sink's ``finalize_source`` hook, degrading on failure.

        Return whether all applicable hooks succeeded. Legacy dispositions are
        unchanged; a new proof-based ACK must not overlook a failed hook.

        A sink finalize failure (e.g. a staged-file rename) after all chunks
        were drained must NOT flip the whole run to FAILED (review B11): the
        data is already written, so the error is logged loudly and recorded on
        the run context as a note — the run stays on its decided result with
        the error attached, consistent with the at-least-once story.
        """
        ok = True
        for sink_tuple in sinks:
            sink_instance = sink_tuple[0]
            finalize = getattr(sink_instance, "finalize_source", None)
            if not callable(finalize):
                continue
            try:
                finalize(meta, success)
            except Exception as exc:
                ok = False
                msg = f"Sink finalize failed: {exc}"
                logger.error(
                    msg,
                    extra={
                        "sink_type": type(sink_instance).__name__,
                        "success": success,
                        "source_path": meta.get("source_path"),
                        "source_filename": meta.get("source_filename"),
                    },
                )
                if ctx is not None:
                    ctx.note_skip(msg)
        return ok

    @staticmethod
    def _commit_failure(
        sinks: list[tuple],
        ctx: PipelineRunContext,
        on_error: str,
        msg: str,
        cause: BaseException,
    ) -> bool:
        """Handle a sink commit/latched failure per the error policy (plan C).

        abort/retry/dlq raise — a latched or commit failure must never produce
        clean success (the retry loop or the FAILED result handles it).
        continue records the failure and returns False so the run can finish
        with a PARTIAL outcome and the affected unit stays undecided (never
        acknowledged).
        """
        logger.error(
            msg,
            extra={
                "pipeline": ctx.pipeline_name,
                "run_id": ctx.run_id,
                "on_error": on_error,
            },
        )
        if on_error == "continue":
            ctx.note_skip(msg)
            return False
        raise TramError(msg) from cause

    @staticmethod
    def _commit_sinks_receipts(
        sinks: list[tuple],
        ctx: PipelineRunContext,
        *,
        on_error: str,
    ) -> list[SinkCommitReceipt] | None:
        """Delivery commit barrier for every matched sink (V18-01 §6/§7).

        Calls ``commit(deadline=None)`` on each sink and collects the
        ``SinkCommitReceipt``s, then checks every sink's ``latched_error()``
        (buffered/background writers surface latched failures here). Returns
        the receipts when every sink confirmed, None when a commit or latched
        failure occurred (``_commit_failure`` raises or records the skip per
        the error policy). Deadline plumbing (one monotonic deadline) is
        V18-07.
        """
        receipts: list[SinkCommitReceipt] = []
        for sink_tuple in sinks:
            sink_instance = sink_tuple[0]
            commit = getattr(sink_instance, "commit", None)
            if not callable(commit):
                continue
            try:
                receipts.append(commit(deadline=None))
            except Exception as exc:
                PipelineExecutor._commit_failure(
                    sinks, ctx, on_error,
                    f"Sink commit failed: {exc}",
                    exc,
                )
                return None
        for receipt in receipts:
            if isinstance(receipt, SinkCommitReceipt) and not receipt.confirmed:
                exc = TramError(f"Sink commit unconfirmed: {receipt.sink_key}: {receipt.notes}")
                PipelineExecutor._commit_failure(sinks, ctx, on_error, str(exc), exc)
                return None
        for sink_tuple in sinks:
            sink_instance = sink_tuple[0]
            latched_error = getattr(sink_instance, "latched_error", None)
            if not callable(latched_error):
                continue
            try:
                latched = latched_error()
            except Exception as exc:
                PipelineExecutor._commit_failure(
                    sinks, ctx, on_error,
                    f"Sink latched_error check failed: {exc}",
                    exc,
                )
                return None
            if isinstance(latched, BaseException):
                PipelineExecutor._commit_failure(
                    sinks, ctx, on_error,
                    f"Sink has a latched delivery failure: {latched}",
                    latched,
                )
                return None
        if receipts:
            logger.debug(
                "Sink commit barrier confirmed",
                extra={
                    "pipeline": ctx.pipeline_name,
                    "receipts": [
                        {
                            "sink_key": r.sink_key,
                            "tier": str(r.tier),
                            "confirmed": r.confirmed,
                        }
                        for r in receipts
                    ],
                },
            )
        return receipts

    @staticmethod
    def _commit_sinks(
        sinks: list[tuple],
        ctx: PipelineRunContext,
        *,
        on_error: str,
    ) -> bool:
        """True when every matched sink confirmed its commit barrier."""
        return (
            PipelineExecutor._commit_sinks_receipts(sinks, ctx, on_error=on_error)
            is not None
        )

    @staticmethod
    def _ack_source_unit(source, meta: dict, disposition: AckDisposition) -> None:
        """Transitional ack gate (V18-01 §6): ack() only for DECIDED units.

        Abort, exhausted retry, and failed DLQ never ack (undecided units are
        left for replay). An ack failure is logged, never raised: the sink
        commit already confirmed the writes, so a failed ack only risks
        duplicate delivery on replay (at-least-once), never loss.
        """
        ack = getattr(source, "ack", None)
        if not callable(ack):
            return
        try:
            ack(meta, disposition)
        except Exception as exc:
            logger.error(
                "Source ack failed",
                extra={
                    "source_type": type(source).__name__,
                    "disposition": disposition.value,
                    "source_path": meta.get("source_path"),
                    "source_filename": meta.get("source_filename"),
                    "error": str(exc),
                },
            )

    @staticmethod
    def _can_prove_local_filter(config, source, serializer_in, transforms: list) -> bool:
        """Conservative proof domain: whole local NDJSON files, explicit row
        filters and one-to-one projections, abort policy, no partial batches.
        Unknown plugins and delayed/stateful emissions are not evidence of an
        intentionally consumed file merely because no rows have been emitted.
        """
        if (
            config.on_error != "abort" or config.dlq is not None
            or config.batch_size is not None or config.record_chunk_size is not None
        ):
            return False
        from tram.connectors.local.source import LocalSource
        from tram.pipeline.transform_fusion import FusedTransformStage
        from tram.serializers.ndjson_serializer import NdjsonSerializer
        from tram.transforms.filter_rows import FilterRowsTransform
        from tram.transforms.project import ProjectTransform

        if (
            type(source) is not LocalSource or source.mmap_chunk_bytes is not None
            or type(serializer_in) is not NdjsonSerializer
        ):
            return False
        originals = [
            stage
            for item in transforms
            for stage in (item.originals if type(item) is FusedTransformStage else [item])
        ]
        return (
            any(type(stage) is FilterRowsTransform for stage in originals)
            and all(type(stage) in (FilterRowsTransform, ProjectTransform) for stage in originals)
        )

    @staticmethod
    def _arm_local_filter_proof(unit: _UnitOutcome, raw, meta: dict, eligible: bool) -> None:
        unit.local_filter_eligible = (
            eligible and type(raw) is bytes and bool(meta.get("source_path"))
            and "chunk_index" not in meta and _broker_meta_unit_key(meta) is None
        )

    @staticmethod
    def _finalize_batch_source_unit(
        sinks: list[tuple],
        source,
        delivery: _RunDeliveryAccounting | None,
        key: tuple[str, str],
        meta: dict,
        unit: _UnitOutcome | None,
        ctx: PipelineRunContext,
        on_error: str,
        *,
        finalize_source: bool,
        checkpointer: _CheckpointGate | None = None,
        allow_explicit_filter: bool = False,
    ) -> None:
        """Delivery barrier + checkpoint gate + ack + legacy finalize for one
        batch source unit.

        Ordering (V18-01 §6/§7): commit every matched sink and check latched
        errors BEFORE any source finalization; then the sink's
        ``finalize_source`` hook; then — for DELIVERED units — the
        manager-authoritative delivery checkpoint (V18-06); then
        ``source.ack(meta, disposition)`` for decided units only; then the
        legacy ``source.finalize(success)`` on its existing schedule.
        Filtered/DLQ/dropped units record their disposition but are never
        delivery-checkpointed. A strict pipeline whose checkpoint does not
        commit leaves the unit PENDING (no ack) so replay retries it.
        ``finalize_source`` is False for a batch_size boundary stop — the
        incomplete file is never marked done and its unit is never
        acknowledged.
        """
        receipts = PipelineExecutor._commit_sinks_receipts(sinks, ctx, on_error=on_error)
        commit_ok = receipts is not None
        hooks_ok = PipelineExecutor._finalize_source_for_sinks(
            sinks, meta, success=commit_ok, ctx=ctx
        )
        if delivery is not None:
            unit = delivery.take_unit(key) or unit
        checkpoint_ok = True
        disposition: AckDisposition | None = None
        if commit_ok and finalize_source and unit is not None:
            disposition = unit.disposition(
                on_error, allow_explicit_filter=allow_explicit_filter and hooks_ok is True
            )
            if disposition is not None:
                if disposition == AckDisposition.DELIVERED and checkpointer is not None:
                    checkpoint_ok = bool(
                        checkpointer.check_unit(source, meta, receipts, ctx, delivery)
                    )
                    if checkpoint_ok:
                        PipelineExecutor._ack_source_unit(source, meta, disposition)
                else:
                    PipelineExecutor._ack_source_unit(source, meta, disposition)
        if finalize_source:
            if unit is None:
                finalize_success = bool(commit_ok and checkpoint_ok)
            else:
                clean_empty = (
                    unit.records_in == 0
                    and unit.records_failed == 0
                    and unit.dlq_failed == 0
                )
                finalize_success = bool(
                    commit_ok
                    and checkpoint_ok
                    and (disposition is not None or clean_empty)
                )
            if not finalize_success:
                logger.warning(
                    "Source unit finalization marked unsuccessful — retaining source unit",
                    extra={
                        "pipeline": ctx.pipeline_name,
                        "run_id": ctx.run_id,
                        "source_path": meta.get("source_path"),
                        "source_filename": meta.get("source_filename"),
                        "commit_ok": commit_ok,
                        "checkpoint_ok": checkpoint_ok,
                        "disposition": str(disposition) if disposition is not None else None,
                    },
                )
            source.finalize(meta, success=finalize_success)

    @staticmethod
    def _batch_outcome(
        on_error: str,
        delivery: _RunDeliveryAccounting,
        *,
        commit_failed: bool,
    ) -> RunStatus:
        """Terminal batch outcome per plan C / V18-01 §8.

        ``continue`` with lost records (or an unconfirmed commit barrier)
        reports PARTIAL — never clean success for failed records. Filtering
        stays success; abort/retry/dlq keep today's FAILED/SUCCESS semantics
        (their failures already raise out of the run). ``retry`` is included
        in the PARTIAL check as the safety net for loss paths that are
        swallowed at chunk level (e.g. transform errors): a run that lost
        records under retry must never report clean success.
        """
        if commit_failed:
            return RunStatus.PARTIAL
        if on_error in ("continue", "retry") and delivery.has_loss():
            return RunStatus.PARTIAL
        # V18-06: DELIVERED units whose manager-authoritative checkpoint did
        # not commit stay pending (never acked) — the run can never report
        # clean success while delivery is uncommitted.
        if delivery.has_pending_checkpoints():
            return RunStatus.PARTIAL
        return RunStatus.SUCCESS

    @staticmethod
    def _close_sinks(sinks: list[tuple], dlq_sink=None) -> None:
        """Best-effort, idempotent close of sink instances after a batch run.

        Releases run-scoped resources (timers, buffers, connections) that sinks
        otherwise pin for the process lifetime (e.g. the ClickHouse flush
        timer/buffer). close() failures are logged but never mask the run result.
        """
        instances = [sink_tuple[0] for sink_tuple in sinks]
        if dlq_sink is not None:
            instances.append(dlq_sink)
        for sink_instance in instances:
            close = getattr(sink_instance, "close", None)
            if not callable(close):
                continue
            try:
                close()
            except Exception as exc:
                logger.warning(
                    "Sink close failed",
                    extra={"sink_type": type(sink_instance).__name__, "error": str(exc)},
                )

    @staticmethod
    def _close_source(source) -> None:
        """Best-effort close of a batch-run source instance.

        File sources keep their connection open across read()/finalize() and
        release it here. close() failures are logged but never mask the run
        result.
        """
        close = getattr(source, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception as exc:
            logger.warning(
                "Source close failed",
                extra={"source_type": type(source).__name__, "error": str(exc)},
            )

    def _apply_global_transforms(
        self,
        records: list[dict],
        transforms: list,
        meta: dict,
        ctx: PipelineRunContext,
        on_error: str,
        *,
        dlq_sink=None,
        stats: PipelineStats | None = None,
        delivery: _RunDeliveryAccounting | None = None,
    ) -> list:
        """Run the top-level transform chain over the records, per record.

        Shared by the batch chunk path (``_process_records``) and the stream
        arrival path (``_process_chunk`` with a flush buffer): on the stream
        path the survivors are buffered for the next micro-batch flush instead
        of being written immediately, so transform semantics are identical to
        the per-chunk application. A failing record follows ``on_error``:
        abort raises; continue/dlq DLQs it (when configured) and counts it via
        ``record_error`` (one skip — true skipped = in − out, GH #84).
        """
        from tram.metrics.registry import DLQ_RECORDS

        if not records or not transforms:
            return records

        key = _source_unit_key(meta)

        def _handle_record_error(record: dict, exc: Exception) -> None:
            if on_error == "abort":
                # GH #48 §2.9: abort must fail the run like the parse and
                # sink-write abort paths, not silently DLQ+continue.
                raise TramError(f"Transform error: {exc}") from exc
            dlq_ok = True
            if dlq_sink is not None:
                dlq_ok = _write_dlq_envelope(
                    dlq_sink, ctx,
                    stage="transform", error=str(exc), record=record,
                    delivery=delivery,
                )
                ctx.record_dlq()
                DLQ_RECORDS.labels(pipeline=ctx.pipeline_name).inc()
                if delivery is not None:
                    delivery.record_loss(
                        key, dlq_succeeded=int(dlq_ok), dlq_failed=int(not dlq_ok)
                    )
                if not dlq_ok and on_error in ("dlq", "retry") and delivery is not None:
                    raise _DLQDeliveryError(
                        f"DLQ delivery failed for transform error: {exc}"
                    ) from exc
            elif delivery is not None:
                delivery.record_loss(key, records_failed=1)
            ctx.record_error(str(exc))
            if stats is not None:
                stats.increment(
                    skipped=1,
                    dlq=1 if dlq_sink is not None else 0,
                    errors=[str(exc)],
                )

        from tram.pipeline.transform_fusion import FusedTransformStage

        current = list(records)
        for t in transforms:
            if not current:
                break
            # Stateful transforms under non-abort error policies process under
            # a single lock acquisition so a mid-batch bad record cannot cause
            # earlier valid records to be re-applied / double-counted. Prefer
            # the batch-native ``apply_batch`` protocol when implemented.
            if isinstance(t, StatefulTransform) and on_error != "abort" and len(current) > 1:
                apply_batch = getattr(t, "apply_batch", None)
                with self._get_transform_lock(t):
                    has_setter = callable(getattr(t, "set_runtime_meta", None))
                    if has_setter:
                        self._set_transform_runtime_meta(t, meta)
                    if callable(apply_batch):
                        current = apply_batch(current, on_record_error=_handle_record_error)
                    else:
                        next_records: list[dict] = []
                        for record in current:
                            try:
                                next_records.extend(t.apply([record]))
                            except Exception as exc:
                                _handle_record_error(record, exc)
                        current = next_records
                continue

            try:
                current = self._apply_transform(t, current, meta)
            except Exception as exc:
                if on_error == "abort":
                    raise TramError(f"Transform error: {exc}") from exc
                if isinstance(t, FusedTransformStage):
                    # Fall back to running the original unfused transforms in
                    # order with per-record error isolation for exact error/DLQ
                    # parity.
                    sub_current = current
                    for orig in t.originals:
                        if not sub_current:
                            break
                        try:
                            sub_current = self._apply_transform(orig, sub_current, meta)
                        except Exception:
                            next_records = []
                            for record in sub_current:
                                try:
                                    next_records.extend(
                                        self._apply_transform(orig, [record], meta)
                                    )
                                except Exception as rec_exc:
                                    _handle_record_error(record, rec_exc)
                            sub_current = next_records
                    current = sub_current
                elif len(current) == 1:
                    _handle_record_error(current[0], exc)
                    current = []
                else:
                    # Isolate failing record(s) so valid records in the batch
                    # survive under on_error != 'abort'.
                    next_records = []
                    for record in current:
                        try:
                            next_records.extend(self._apply_transform(t, [record], meta))
                        except Exception as rec_exc:
                            _handle_record_error(record, rec_exc)
                    current = next_records
        return current

    def _process_records(
        self,
        records: list[dict],
        meta: dict,
        transforms: list,
        serializer_out,
        sinks: list[tuple],
        ctx: PipelineRunContext,
        on_error: str,
        rate_limit_rps: float | None = None,
        dlq_sink=None,
        parallel_sinks: bool = False,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        *,
        count_records_in: bool = True,
        rate_limit_per_record: bool = False,
        delivery: _RunDeliveryAccounting | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
        flush_lock: threading.Lock | None = None,
        _bytes_in_pending: int = 0,
    ) -> bool:
        """Process one decoded record batch.

        *count_records_in* is False on the stream micro-batch flush path (GH
        #78): records_in is counted once at arrival (``_process_chunk`` buffer
        mode), so the flush must not bump it again — the GH #84 identity
        (skipped = in − out) holds across flush boundaries.

        *rate_limit_per_record* restores v1.5.1 stream semantics on the
        micro-batch flush path: pre-#78 the stream consumed one rate-limit
        token per message, but a flush of up to 500 records now took a single
        token, silently raising throughput up to ~500× at the same
        ``rate_limit_rps``. With the flag set the flush consumes one token per
        record that reaches a sink write; the batch path keeps its per-chunk
        behavior (changing it would alter existing deployments).
        """
        metrics = _get_run_metrics(ctx)
        t_start = time.monotonic()
        key = _source_unit_key(meta)

        try:
            if count_records_in:
                _ctx_batch_increment(
                    ctx,
                    records_in=len(records),
                    bytes_in=_bytes_in_pending,
                )
                metrics.records_in.inc(len(records))
                if stats is not None:
                    stats.increment(records_in=len(records), bytes_in=_bytes_in_pending)
            elif _bytes_in_pending:
                _ctx_batch_increment(ctx, bytes_in=_bytes_in_pending)
                if stats is not None:
                    stats.increment(bytes_in=_bytes_in_pending)

            # ── Per-record global transforms ─────────────────────────────────
            before_transform_count = len(records)
            records = self._apply_global_transforms(
                records, transforms, meta, ctx, on_error,
                dlq_sink=dlq_sink, stats=stats, delivery=delivery,
            )

            # ── Multi-sink routing with per-sink transforms ───────────────────

            def _write_one_sink(sink_tuple, records_in, sink_index):
                """Process one sink entry. Returns the number of records the
                sink actually wrote (0 if nothing was written)."""
                # Accept 3-tuple (legacy/test), 4-tuple, or 5-tuple (current with per-sink ser)
                if len(sink_tuple) == 5:
                    sink_instance, condition, sink_transforms, sink_cfg, per_sink_ser = sink_tuple
                elif len(sink_tuple) == 4:
                    sink_instance, condition, sink_transforms, sink_cfg = sink_tuple
                    per_sink_ser = None
                else:
                    sink_instance, condition, sink_transforms = sink_tuple
                    sink_cfg = None
                    per_sink_ser = None
                # V18-06: per-sink disposition key for the completion payload —
                # the connector type string (the stable per-sink identity), or
                # the class name for legacy/test sink tuples without a config.
                disposition_key = (
                    sink_cfg.type if sink_cfg is not None else type(sink_instance).__name__
                )

                if condition:
                    filtered = _filter_by_condition(
                        records_in, condition, _cache=self._condition_cache
                    )
                elif not sink_transforms:
                    filtered = records_in
                else:
                    filtered = list(records_in)

                if not filtered:
                    return 0, 0

                # Apply per-sink transforms
                sink_records = filtered
                sink_transform_failed = False
                for t in sink_transforms:
                    pre_transform = sink_records
                    try:
                        sink_records = self._apply_transform(t, sink_records, meta)
                    except Exception as exc:
                        if on_error == "abort":
                            # GH #48 §2.9 parity: a failing sink-level transform
                            # under abort must fail the run like the global
                            # transform and sink-write abort paths — not
                            # silently DLQ and continue.
                            raise TramError(f"Transform error: {exc}") from exc
                        dlq_ok = True
                        if dlq_sink is not None:
                            dlq_ok = _write_dlq_envelope(
                                dlq_sink, ctx,
                                stage="transform", error=str(exc), record=pre_transform,
                                delivery=delivery,
                            )
                            ctx.record_dlq()
                            metrics.dlq_records.inc()
                            if delivery is not None:
                                delivery.record_loss(
                                    key, dlq_succeeded=int(dlq_ok), dlq_failed=int(not dlq_ok)
                                )
                            if not dlq_ok and on_error in ("dlq", "retry") and delivery is not None:
                                raise _DLQDeliveryError(
                                    f"DLQ delivery failed for sink transform error: {exc}"
                                ) from exc
                        elif delivery is not None:
                            delivery.record_loss(key, records_failed=1)
                        ctx.record_error(str(exc))
                        if stats is not None:
                            stats.increment(
                                skipped=1,
                                dlq=1 if dlq_sink is not None else 0,
                                errors=[str(exc)],
                            )
                        sink_transform_failed = True
                        break

                if sink_transform_failed or not sink_records:
                    return 0, 0

                active_ser = per_sink_ser if per_sink_ser is not None else serializer_out

                if rate_limit_rps is not None:
                    if rate_limit_per_record:
                        # Stream flush path (GH #78): one token per record that
                        # reaches the sink write — v1.5.1 stream semantics.
                        # Without this a 500-record flush consumed a single
                        # token, throttling at up to 500× the configured rate
                        # (v1.6.0 independent review finding 6).
                        for _ in sink_records:
                            self._rate_limit(rate_limit_rps)
                    else:
                        self._rate_limit(rate_limit_rps)

                # Circuit breaker check — use stable string key, not id()
                cb_threshold = getattr(sink_cfg, "circuit_breaker_threshold", 0)
                sink_key = (
                    sink_cb_keys[sink_index]
                    if sink_cb_keys and sink_index < len(sink_cb_keys)
                    else f"__dynamic:{sink_index}"
                )
                if cb_threshold > 0:
                    with self._cb_lock:
                        failures, open_until = self._cb_state.get(sink_key, (0, 0.0))
                    if open_until > time.monotonic():
                        logger.warning(
                            "Circuit breaker open — skipping sink",
                            extra={"pipeline": ctx.pipeline_name},
                        )
                        # Issue #84: the chunk-level skip accounting below counts
                        # the records when no sink wrote them — record_error
                        # would double-count. note_skip records the reason only.
                        ctx.note_skip("Circuit breaker open")
                        if delivery is not None:
                            delivery.record_loss(key, records_failed=len(records_in))
                        if stats is not None:
                            stats.increment(errors=["Circuit breaker open"])
                        return 0, 0

                # Per-sink retry loop
                retry_count = getattr(sink_cfg, "retry_count", 0)
                retry_delay = getattr(sink_cfg, "retry_delay_seconds", 1.0)
                written = 0
                sink_bytes_out = 0
                template = _sink_filename_template(sink_cfg, sink_instance)
                if template is None:
                    partitions = [({}, sink_records)]
                else:
                    compiled_paths = self._template_paths_cache.get(
                        template, _TEMPLATE_CACHE_MISS
                    )
                    if compiled_paths is _TEMPLATE_CACHE_MISS:
                        compiled_paths = _compile_template_paths(template)
                        self._template_paths_cache[template] = compiled_paths
                    if compiled_paths is None:
                        partitions = [({}, sink_records)]
                    else:
                        partitions = _partition_records_for_template(
                            sink_records, template, _compiled_paths=compiled_paths
                        )
                for field_values, partition_records in partitions:
                    serialized = active_ser.serialize(partition_records)
                    sink_meta = dict(meta)
                    if field_values:
                        sink_meta["field_values"] = dict(field_values)
                    sink_meta["serializer_type"] = str(active_ser.config.get("type", "json"))
                    sink_meta["serializer_config"] = dict(active_ser.config)
                    sink_meta["output_record_count"] = len(partition_records)
                    sink_meta.pop("_clickhouse_admitted_write", None)

                    last_exc = None
                    partition_succeeded = False
                    for attempt in range(retry_count + 1):
                        sink_meta["_sink_write_retry_attempt"] = attempt
                        try:
                            if flush_lock is not None:
                                with flush_lock:
                                    sink_instance.write(serialized, sink_meta)
                            else:
                                sink_instance.write(serialized, sink_meta)
                            # Count total sink egress, not logical record size. If the same
                            # batch fans out to multiple sinks, bytes_out includes each
                            # successful sink write because load scoring cares about total I/O.
                            sink_bytes_out += _payload_size_bytes(serialized)
                            # Reset circuit breaker on success
                            if cb_threshold > 0:
                                with self._cb_lock:
                                    self._cb_state[sink_key] = (0, 0.0)
                            written += len(partition_records)
                            partition_succeeded = True
                            break
                        except Exception as exc:
                            last_exc = exc
                            if attempt < retry_count:
                                delay = retry_delay * (2 ** attempt) + random.uniform(0, 0.5)
                                logger.warning(
                                    "Sink write failed, retrying",
                                    extra={
                                        "pipeline": ctx.pipeline_name,
                                        "attempt": attempt + 1,
                                        "retry_count": retry_count,
                                        "delay": delay,
                                    },
                                )
                                time.sleep(delay)

                    if partition_succeeded:
                        continue

                    # All retries exhausted for this partition
                    if cb_threshold > 0:
                        with self._cb_lock:
                            failures, _ = self._cb_state.get(sink_key, (0, 0.0))
                            failures += 1
                            if failures >= cb_threshold:
                                cb_window = float(
                                    getattr(sink_cfg, "circuit_breaker_window_seconds", 60.0)
                                    or 60.0
                                )
                                open_until = time.monotonic() + cb_window
                                logger.warning(
                                    "Circuit breaker tripped — disabling sink "
                                    f"for {cb_window:g}s",
                                    extra={
                                        "pipeline": ctx.pipeline_name,
                                        "failures": failures,
                                        "window_seconds": cb_window,
                                    },
                                )
                            else:
                                open_until = 0.0
                            self._cb_state[sink_key] = (failures, open_until)

                    if dlq_sink is not None:
                        dlq_ok = _write_dlq_envelope(
                            dlq_sink, ctx,
                            stage="sink", error=str(last_exc), record=partition_records,
                            delivery=delivery,
                        )
                        ctx.record_dlq()
                        metrics.dlq_records.inc()
                        if delivery is not None:
                            delivery.record_loss(
                                key,
                                dlq_succeeded=int(dlq_ok),
                                dlq_failed=int(not dlq_ok),
                            )
                            delivery.record_sink(
                                disposition_key,
                                dlq=int(dlq_ok),
                                failed=int(not dlq_ok),
                            )
                        if not dlq_ok and on_error in ("dlq", "retry") and delivery is not None:
                            # Failed-DLQ: pause/stop and leave the input
                            # unacknowledged (plan C) — never a DLQ success.
                            # Under retry the failure hands the unit to the
                            # run/unit retry loop instead of being swallowed.
                            raise _DLQDeliveryError(
                                f"DLQ delivery failed for sink error: {last_exc}"
                            ) from last_exc
                    elif delivery is not None:
                        delivery.record_loss(key, records_failed=len(partition_records))
                        delivery.record_sink(disposition_key, failed=len(partition_records))
                    if on_error == "abort":
                        raise TramError(f"Sink write error: {last_exc}") from last_exc
                    if on_error == "retry" and (dlq_sink is None or not dlq_ok):
                        # Sink retry (the per-sink ``retry_count`` loop) is
                        # distinct from unit/run retry (``config.retry_count``,
                        # plan C error-policy table): its exhaustion is a
                        # permanent failure of this chunk and hands the run to
                        # the unit/run retry loop — never a swallowed
                        # SUCCESS-with-loss. A durably DLQ'd partition is a
                        # decided DLQ disposition and does not raise.
                        raise TramError(f"Sink write error: {last_exc}") from last_exc
                    # Issue #84: the chunk-level skip accounting below
                    # (inc_records_skipped when records_written == 0) already
                    # counts these records — record_error would double-count.
                    # note_skip keeps the error message without bumping the
                    # counter, so true skipped = records_in - records_out.
                    ctx.note_skip(str(last_exc))
                    if stats is not None:
                        stats.increment(
                            dlq=1 if dlq_sink is not None else 0,
                            errors=[str(last_exc)],
                        )
                    # A partition failure stops this sink; earlier partitions
                    # that already wrote still count toward records_out.
                    if delivery is not None:
                        delivery.record_sink(disposition_key, delivered=written)
                    return written, sink_bytes_out

                if delivery is not None:
                    delivery.record_sink(disposition_key, delivered=written)
                return written, sink_bytes_out

            if parallel_sinks and len(sinks) > 1:
                # V18-08 (plan F): the parallel-sink executor is pooled per
                # run — one ThreadPoolExecutor for the whole run instead of
                # one per chunk (thread churn per chunk on streams). When no
                # run-scoped pool is provided (direct callers) the per-chunk
                # pool is created and shut down exactly as before.
                pool = sink_pool if sink_pool is not None else ThreadPoolExecutor(
                    max_workers=len(sinks),
                    thread_name_prefix="tram-sink",
                )
                try:
                    futures = [
                        pool.submit(_write_one_sink, s, records, i)
                        for i, s in enumerate(sinks)
                    ]
                    sink_results = []
                    for f in futures:
                        try:
                            sink_results.append(f.result())
                        except TramError:
                            raise
                        except Exception as exc:
                            # GH #48 §2.16: unexpected exceptions from
                            # _write_one_sink (e.g. a serializer bug outside
                            # the per-partition retry loop) escape the error
                            # taxonomy and would bypass on_error=retry. Fold
                            # them into TramError so the retry/abort paths in
                            # the run loop apply, preserving the cause.
                            raise TramError(f"Sink write error: {exc}") from exc
                finally:
                    if sink_pool is None:
                        pool.shutdown(wait=True)
            else:
                sink_results = [
                    _write_one_sink(sink_tuple, records, i)
                    for i, sink_tuple in enumerate(sinks)
                ]

            written_counts = [w for w, _ in sink_results]
            total_bytes_out = sum(b for _, b in sink_results)

            # records_out counts records delivered to at least one sink (per
            # record, not per sink-fanout — multi-sink pipelines must not
            # inflate it). Each sink reports how many records it actually
            # wrote; the largest single-sink count is the delivered set when
            # sinks overlap (the common case) and a conservative lower bound
            # otherwise. Condition-filtered or failed sinks no longer bump the
            # count for records they never wrote (review D4).
            records_written = max(written_counts) if written_counts else 0
            if delivery is not None:
                delivery.record_chunk(key, len(records), records_written)
                if before_transform_count and not records:
                    delivery.record_explicit_filter(key, before_transform_count)
            if records_written > 0:
                _ctx_batch_increment(
                    ctx,
                    records_out=records_written,
                    bytes_out=total_bytes_out,
                )
                metrics.records_out.inc(records_written)
                if stats is not None:
                    stats.increment(records_out=records_written, bytes_out=total_bytes_out)
            elif records:
                # Issue #84: only count a chunk as skipped when it actually
                # carried records that no sink wrote. Empty/no-op chunks
                # (records == []) must not emit the "no sink wrote" error or
                # bump the skip counter — true skipped = records_in - records_out.
                _ctx_batch_increment(
                    ctx,
                    records_skipped=len(records),
                    bytes_out=total_bytes_out,
                )
                metrics.records_skip.inc(len(records))
                if stats is not None:
                    stats.increment(skipped=len(records), bytes_out=total_bytes_out)
                skip_msg = (
                    "Records skipped — no sink wrote successfully "
                    "(condition filtered all records or every sink failed/circuit-open)"
                )
                ctx.note_skip(skip_msg)
                logger.warning(
                    skip_msg,
                    extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id,
                           "skipped": len(records)},
                )
            elif total_bytes_out:
                _ctx_batch_increment(ctx, bytes_out=total_bytes_out)
                if stats is not None:
                    stats.increment(bytes_out=total_bytes_out)

            duration = time.monotonic() - t_start
            metrics.duration.observe(duration)
            return True

        except TramError as exc:
            if on_error == "abort" or isinstance(exc, _DLQDeliveryError):
                raise
            if on_error == "retry" and delivery is not None and delivery.has_loss():
                # Plan C error-policy table: a chunk error that lost records
                # under on_error=retry must never be swallowed into clean
                # success — hand it to the run/unit retry loop (retried to
                # success, or the exhausted retries report the loss visibly).
                raise
            msg = f"Processing error: {exc}"
            logger.error(msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id})
            metrics.errors.inc()
            ctx.record_error(msg)
            if stats is not None:
                stats.increment(skipped=1, errors=[msg])
            return False

    def _process_chunk(
        self,
        raw: bytes,
        meta: dict,
        serializer_in,
        transforms: list,
        serializer_out,
        sinks: list[tuple],
        ctx: PipelineRunContext,
        on_error: str,
        rate_limit_rps: float | None = None,
        dlq_sink=None,
        parallel_sinks: bool = False,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        flush_buffer: _StreamFlushBuffer | None = None,
        passthrough: bool = False,
        byte_passthrough: bool = False,
        columnar_lane: bool = False,
        delivery: _RunDeliveryAccounting | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> bool:
        """Process one (raw, meta) chunk. Returns True on success.

        Thread-safe: all ctx mutations go through locked helper methods.

        When *flush_buffer* is given (stream micro-batching, GH #78) the sink
        write is deferred: the chunk is parsed, counted, transformed, and
        appended to the buffer, and the return value means "flush the buffer
        now" (record threshold / flush interval / ``source_batch_end``
        triggers). Without a buffer the chunk is written to the sinks
        immediately and True means success.

        When *passthrough* is True (validated same-schema Protobuf
        passthrough, v1.7.0 pilot B) the chunk is dispatched to the
        protobuf_passthrough module: every frame is validated, the original
        message bytes are preserved and re-framed, and the payload is written
        through the sinks without the dictionary round trip. The flag is only
        set after the run-start eligibility re-check passed.
        """
        metrics = _get_run_metrics(ctx)

        meta = _augment_chunk_meta(meta, ctx)
        key = _source_unit_key(meta)
        is_decoded_batch = isinstance(raw, DecodedBatch)
        if passthrough and not is_decoded_batch:
            from tram.pipeline.protobuf_passthrough import (
                process_chunk as _protobuf_passthrough_chunk,
            )

            return _protobuf_passthrough_chunk(
                self, raw, meta, serializer_in, serializer_out, sinks, ctx,
                on_error, rate_limit_rps=rate_limit_rps,
                parallel_sinks=parallel_sinks, sink_cb_keys=sink_cb_keys,
                stats=stats,
                delivery=delivery,
            )
        if byte_passthrough and flush_buffer is None and not is_decoded_batch:
            from tram.pipeline.byte_passthrough import (
                try_process_chunk as _byte_passthrough_chunk,
            )

            bp_result = _byte_passthrough_chunk(
                self, raw, meta, serializer_in, serializer_out, sinks, ctx,
                on_error, rate_limit_rps=rate_limit_rps,
                parallel_sinks=parallel_sinks, sink_cb_keys=sink_cb_keys,
                stats=stats,
                delivery=delivery,
            )
            if bp_result is not None:
                return bp_result
        if columnar_lane and flush_buffer is None and not is_decoded_batch:
            from tram.pipeline.columnar_lane import (
                try_process_chunk as _columnar_lane_chunk,
            )

            cl_result = _columnar_lane_chunk(
                self, raw, meta, serializer_in, transforms, serializer_out, sinks, ctx,
                on_error, rate_limit_rps=rate_limit_rps,
                parallel_sinks=parallel_sinks, sink_cb_keys=sink_cb_keys,
                stats=stats,
                delivery=delivery,
            )
            if cl_result is not None:
                return cl_result
        try:
            raw_size = _payload_size_bytes(raw)

            # ── Parse (bypassed for pre-decoded batches) ────────────────────────
            if is_decoded_batch:
                records = raw.records
            else:
                try:
                    records = serializer_in.parse(raw)
                except Exception as exc:
                    _ctx_batch_increment(ctx, bytes_in=raw_size)
                    dlq_ok = True
                    if dlq_sink is not None:
                        dlq_ok = _write_dlq_envelope(
                            dlq_sink, ctx,
                            stage="parse", error=str(exc), record=None, raw=raw,
                            delivery=delivery,
                        )
                        ctx.record_dlq()
                        metrics.dlq_records.inc()
                    if delivery is not None:
                        if dlq_sink is not None:
                            delivery.record_loss(
                                key, dlq_succeeded=int(dlq_ok), dlq_failed=int(not dlq_ok)
                            )
                        else:
                            delivery.record_loss(key, records_failed=1)
                    if not dlq_ok and on_error in ("dlq", "retry") and delivery is not None:
                        if stats is not None:
                            stats.increment(bytes_in=raw_size)
                        raise _DLQDeliveryError(
                            f"DLQ delivery failed for unparseable chunk: {exc}"
                        ) from exc
                    if stats is not None:
                        stats.increment(
                            bytes_in=raw_size,
                            dlq=1 if dlq_sink is not None else 0,
                            errors=[f"Parse error: {exc}"],
                        )
                    raise TramError(f"Parse error: {exc}") from exc

            if flush_buffer is not None:
                # Stream micro-batching (GH #78): count bytes_in + records_in
                # together under one lock acquisition and apply global transforms
                # at arrival, deferring the sink write to the micro-batch flush.
                _ctx_batch_increment(ctx, bytes_in=raw_size, records_in=len(records))
                metrics.records_in.inc(len(records))
                if stats is not None:
                    stats.increment(bytes_in=raw_size, records_in=len(records))
                if delivery is not None and _broker_meta_unit_key(meta) is not None:
                    delivery.record_chunk(key, max(1, len(records)), 0)
                survivors = self._apply_global_transforms(
                    records, transforms, meta, ctx, on_error,
                    dlq_sink=dlq_sink, stats=stats, delivery=delivery,
                )
                return flush_buffer.append(
                    survivors, meta, batch_end=bool(meta.get("source_batch_end"))
                )
            return self._process_records(
                records, meta, transforms, serializer_out, sinks, ctx, on_error,
                rate_limit_rps, dlq_sink, parallel_sinks, sink_cb_keys, stats,
                delivery=delivery, sink_pool=sink_pool,
                _bytes_in_pending=raw_size,
            )

        except TramError as exc:
            if on_error == "abort" or isinstance(exc, _DLQDeliveryError):
                raise
            if on_error == "retry" and delivery is not None and delivery.has_loss():
                raise
            msg = f"Processing error: {exc}"
            logger.error(msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id})
            metrics.errors.inc()
            ctx.record_error(msg)
            if stats is not None:
                stats.increment(skipped=1, errors=[msg])
            if flush_buffer is not None and _stream_batch_broker(meta):
                return flush_buffer.append(
                    [], meta, batch_end=bool(meta.get("source_batch_end")),
                )
            return False

    def _process_chunk_incrementally(
        self,
        raw: bytes,
        meta: dict,
        serializer_in,
        transforms: list,
        serializer_out,
        sinks: list[tuple],
        ctx: PipelineRunContext,
        on_error: str,
        record_chunk_size: int,
        batch_size: int | None = None,
        rate_limit_rps: float | None = None,
        dlq_sink=None,
        parallel_sinks: bool = False,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        delivery: _RunDeliveryAccounting | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> bool:
        """Process one raw chunk through serializer-provided record batches."""
        from tram.metrics.registry import DLQ_RECORDS, ERRORS

        meta = _augment_chunk_meta(meta, ctx)
        key = _source_unit_key(meta)

        try:
            raw_size = _payload_size_bytes(raw)
            ctx.inc_bytes_in(raw_size)
            if stats is not None:
                stats.increment(bytes_in=raw_size)

            try:
                if isinstance(raw, DecodedBatch):
                    record_batches = (
                        raw.records[i : i + record_chunk_size]
                        for i in range(0, len(raw.records), record_chunk_size)
                    )
                else:
                    record_batches = serializer_in.parse_chunks(raw, record_chunk_size)
                for records in record_batches:
                    remaining = (batch_size - ctx.records_in) if batch_size is not None else None
                    if remaining is not None and remaining <= 0:
                        return True
                    if remaining is not None and len(records) > remaining:
                        records = records[:remaining]
                    if not records:
                        continue
                    self._process_records(
                        records, meta, transforms, serializer_out, sinks, ctx, on_error,
                        rate_limit_rps, dlq_sink, parallel_sinks, sink_cb_keys, stats,
                        delivery=delivery, sink_pool=sink_pool,
                    )
                    if batch_size and ctx.records_in >= batch_size:
                        return True
                return True
            except TramError:
                raise
            except Exception as exc:
                dlq_ok = True
                if dlq_sink is not None:
                    dlq_ok = _write_dlq_envelope(
                        dlq_sink, ctx,
                        stage="parse", error=str(exc), record=None, raw=raw,
                        delivery=delivery,
                    )
                    ctx.record_dlq()
                    DLQ_RECORDS.labels(pipeline=ctx.pipeline_name).inc()
                if delivery is not None:
                    if dlq_sink is not None:
                        delivery.record_loss(
                            key, dlq_succeeded=int(dlq_ok), dlq_failed=int(not dlq_ok)
                        )
                    else:
                        delivery.record_loss(key, records_failed=1)
                if not dlq_ok and on_error in ("dlq", "retry") and delivery is not None:
                    raise _DLQDeliveryError(
                        f"DLQ delivery failed for unparseable chunk: {exc}"
                    ) from exc
                if stats is not None:
                    stats.increment(
                        dlq=1 if dlq_sink is not None else 0,
                        errors=[f"Parse error: {exc}"],
                    )
                raise TramError(f"Parse error: {exc}") from exc
        except TramError as exc:
            if on_error == "abort" or isinstance(exc, _DLQDeliveryError):
                raise
            if on_error == "retry" and delivery is not None and delivery.has_loss():
                raise
            msg = f"Processing error: {exc}"
            logger.error(msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id})
            ERRORS.labels(pipeline=ctx.pipeline_name).inc()
            ctx.record_error(msg)
            if stats is not None:
                stats.increment(skipped=1, errors=[msg])
            return False

    # ── Stream micro-batch flush (GH #78) ─────────────────────────────────

    def _flush_stream_buffer(
        self,
        flush_buffer: _StreamFlushBuffer,
        serializer_out,
        sinks: list[tuple],
        ctx: PipelineRunContext,
        on_error: str,
        rate_limit_rps: float | None,
        dlq_sink,
        parallel_sinks: bool,
        sink_cb_keys: list[str] | None,
        stats: PipelineStats | None,
        delivery: _RunDeliveryAccounting | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
        flush_lock: threading.Lock | None = None,
    ) -> bool:
        """Drain the stream micro-batch buffer through the shared sink path (GH #78).

        The batch executor's sink write path (``_process_records``) is reused,
        not duplicated: one serialization + one sink write per flush. Records
        are flushed with the buffer's representative meta (the first chunk's
        augmented meta) — a flush is a super-chunk.

        Counter semantics (GH #84) hold across flush boundaries: records_in was
        already counted at arrival, so the flush only counts records_out /
        records_skipped, and the "no sink wrote" error fires only for a flush
        that actually carried records. The local-sink part cap (GH #77) is
        consumed per flush: ``max_index`` advances one part per flush, and a
        past-cap flush raises exactly like a past-cap batch chunk (run never
        reports clean success).

        Per-sink error handling is batch-scoped: one flush is one sink-write
        unit, exactly like a batch chunk. Under ``on_error: continue`` a
        failing sink's flush records are counted once (via the chunk-level
        skip accounting when no sink delivered them), noted in the run errors,
        DLQ'd when a DLQ sink is configured, and dropped — the sink's own
        ``retry_count`` loop still applies per flush. ``on_error: abort``
        raises out of the flush.

        Returns True when a batch was flushed, False for an empty buffer.
        """
        entry = flush_buffer.drain(track_inflight=True)
        if entry is None:
            return False
        try:
            records, meta = entry
            contributors = meta.pop("_stream_contributors", [])
            cohort_key = None
            if contributors and delivery is not None:
                cohort_key = ("stream-flush", uuid.uuid4().hex)
                meta[_UNIT_KEY_META] = cohort_key
                delivery.register_unit(cohort_key, meta)
            try:
                self._process_records(
                    records, meta, [], serializer_out, sinks, ctx, on_error,
                    rate_limit_rps, dlq_sink, parallel_sinks, sink_cb_keys, stats,
                    count_records_in=False,
                    # One rate-limit token per record on the flush path — a flush of
                    # up to 500 records must not bypass the configured rate (finding 6).
                    rate_limit_per_record=True,
                    delivery=delivery,
                    sink_pool=sink_pool,
                    flush_lock=flush_lock,
                )
            except Exception:
                # Q5: always remove synthetic cohort_key so it never leaks in
                # delivery.units or deadlocks broker offset frontiers.
                if contributors and delivery is not None:
                    cohort = delivery.take_unit(cohort_key)
                    if on_error == "continue":
                        failed_completed = []
                        with delivery._lock:
                            for unit_meta, survivors in contributors:
                                key = _source_unit_key(unit_meta)
                                unit = delivery.units.get(key)
                                if unit is None:
                                    continue
                                if survivors:
                                    inc_failed = (
                                        cohort.records_failed
                                        if cohort is not None and cohort.records_failed > 0
                                        else len(survivors)
                                    )
                                    unit.records_failed += inc_failed
                                    if cohort is not None:
                                        unit.dlq_succeeded += cohort.dlq_succeeded
                                        unit.dlq_failed += cohort.dlq_failed
                                failed_completed.append((unit_meta, unit))
                        if failed_completed:
                            flush_buffer.complete(failed_completed)
                raise
            if contributors and delivery is not None:
                cohort = delivery.take_unit(cohort_key)
                # P1: evaluate sink routing outside delivery._lock and apply all
                # contributor counter updates under a single lock acquisition.
                has_unconditional_sink = any(not sink[1] for sink in sinks)
                cohort_delivered = bool(cohort is not None and cohort.delivered)
                prepared: list[tuple[dict, tuple[str, str] | None, list[dict], int]] = []
                for unit_meta, survivors in contributors:
                    key = _source_unit_key(unit_meta)
                    delivered_inc = 0
                    if survivors and cohort_delivered:
                        if has_unconditional_sink:
                            delivered_inc = len(survivors)
                        else:
                            selected = any(
                                _filter_by_condition(
                                    survivors, sink[1], _cache=self._condition_cache,
                                )
                                for sink in sinks
                            )
                            if selected:
                                delivered_inc = len(survivors)
                    prepared.append((unit_meta, key, survivors, delivered_inc))
                completed = []
                with delivery._lock:
                    for unit_meta, key, survivors, delivered_inc in prepared:
                        unit = delivery.units.get(key)
                        if unit is None:
                            continue
                        if survivors and cohort is not None:
                            # Failure belongs to the entire flush obligation;
                            # arbitrary sink transforms cannot prove finer provenance.
                            unit.records_failed += cohort.records_failed
                            unit.dlq_succeeded += cohort.dlq_succeeded
                            unit.dlq_failed += cohort.dlq_failed
                            if delivered_inc:
                                unit.delivered += delivered_inc
                        completed.append((unit_meta, unit))
                flush_buffer.complete(completed)
            return True
        finally:
            flush_buffer.end_flush()

    # ── Batch run ────────────────────────────────────────────────────────────

    def _finalize_stream_broker_units(
        self,
        flush_buffer,
        sinks,
        source,
        delivery,
        ctx,
        on_error,
        checkpointer,
        *,
        flush_lock: threading.Lock | None = None,
        broker_decide_lock: threading.Lock | None = None,
    ) -> None:
        """Decide completed cohorts at a drained source batch boundary.

        One output barrier covers the cohort; each partition checkpoint uses
        its highest decided frontier before any contributor is acknowledged.
        A flush failure applies to every contributing survivor, with explicit
        dropped dispositions under continue and retained inputs otherwise.

        Lock ordering (P2): ``broker_decide_lock`` (if provided) serializes
        frontier decisions, HTTP checkpointing, and source acks. ``flush_lock``
        is acquired ONLY around ``_commit_sinks_receipts()`` (so stateful sinks
        never observe concurrent write/commit) and released immediately before
        manager HTTP checkpointing and ``source.ack``/``finalize``.
        """
        def _run() -> None:
            completed = flush_buffer.take_completed()
            if not completed:
                return
            ready_keys = {_source_unit_key(meta) for meta, _ in completed}
            # P2: O(M) min-pending frontier map per partition, then O(1) check per unit.
            min_pending: dict[object, int] = {}
            with delivery._lock:
                for key, unit in delivery.units.items():
                    if key in ready_keys:
                        continue
                    earlier = _broker_partition_frontier(unit.meta)
                    if earlier is not None:
                        part, off = earlier
                        prev = min_pending.get(part)
                        if prev is None or off < prev:
                            min_pending[part] = off
            if min_pending:
                for meta, _ in completed:
                    frontier = _broker_partition_frontier(meta)
                    if frontier is not None:
                        part, off = frontier
                        min_off = min_pending.get(part)
                        if min_off is not None and min_off < off:
                            # A later worker can finish first. Keep its bounded cohort
                            # until the earlier admitted input has a decided outcome.
                            flush_buffer.complete(completed)
                            return
            # Serialize sink commit receipts under flush_lock, then release
            # flush_lock before manager HTTP checkpointing and source acks.
            if flush_lock is not None:
                with flush_lock:
                    receipts = self._commit_sinks_receipts(sinks, ctx, on_error=on_error)
            else:
                receipts = self._commit_sinks_receipts(sinks, ctx, on_error=on_error)
            if receipts is None:
                delivery.record_checkpoint_pending()
            decisions = []
            for meta, unit in completed:
                unit = delivery.take_unit(_source_unit_key(meta)) or unit
                decisions.append((meta, unit.disposition(on_error)))
            for meta, disposition in decisions:
                frontier = _broker_partition_frontier(meta)
                if frontier is not None and (receipts is None or disposition is None):
                    partition, offset = frontier
                    delivery.broker_gaps[partition] = min(
                        offset, delivery.broker_gaps.get(partition, offset),
                    )
            checkpoint_ok = receipts is not None
            if any(
                frontier is not None and delivery.broker_gaps.get(frontier[0], frontier[1] + 1) <= frontier[1]
                for frontier in (_broker_partition_frontier(meta) for meta, _ in decisions)
            ):
                checkpoint_ok = False
                delivery.record_checkpoint_pending()
            if checkpointer.strict and (
                delivery.has_pending_checkpoints()
                or any(disposition is None for _, disposition in decisions)
            ):
                checkpoint_ok = False
                delivery.record_checkpoint_pending()
            if checkpoint_ok:
                partitions = {}
                delivered_partitions = set()
                for meta, disposition in decisions:
                    identity = _source_durable_unit_id(source, meta) or _source_unit_key(meta)
                    current = partitions.get(identity)
                    if current is None or _checkpoint_frontier(meta)[1] > _checkpoint_frontier(current)[1]:
                        partitions[identity] = meta
                    if disposition == AckDisposition.DELIVERED:
                        delivered_partitions.add(identity)
                for identity in delivered_partitions:
                    meta = partitions[identity]
                    if not checkpointer.check_unit(source, meta, receipts, ctx, delivery):
                        checkpoint_ok = False
                        break
            for meta, disposition in decisions:
                if checkpoint_ok and disposition is not None:
                    self._ack_source_unit(source, meta, disposition)
                source.finalize(meta, success=receipts is not None)

        if broker_decide_lock is not None:
            with broker_decide_lock:
                _run()
        else:
            _run()

    def batch_run(
        self,
        config: PipelineConfig,
        run_id: str | None = None,
        stats: PipelineStats | None = None,
        config_sha256: str = "",
        flush: bool = False,
        *,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> RunResult:
        """Execute one discrete batch run.

        *config_sha256* is the D.2 §6.1 YAML fingerprint used to discard stale
        transform state on config change (design F.1 §3.2d).

        *flush* is the manual flush-run flag (design §5): ``close(flush=True)``
        then emits any open windows as partials (``window_complete: false``)
        and clears them from state before the final PUT — the saved blob
        reflects the cleared windows, so the partials are never re-emitted.

        V18-07 (plan E): ``stop_event`` and ``deadline`` are the cooperative
        stop / single monotonic drain deadline. When either fires, the run
        finishes the CURRENT source unit cleanly (commit barrier + checkpoint
        + ack) and stops, reporting ``aborted`` with the drain/stop reason —
        never clean success for an interrupted run.
        """
        import contextlib
        try:
            from tram.telemetry.tracing import get_tracer
            tracer = get_tracer()
            span_ctx = tracer.start_as_current_span("batch_run")
        except Exception:
            span_ctx = contextlib.nullcontext()

        with span_ctx:
            return self._batch_run_inner(
                config, run_id=run_id, stats=stats, config_sha256=config_sha256,
                flush=flush, stop_event=stop_event, deadline=deadline,
            )

    def _batch_run_inner(
        self,
        config: PipelineConfig,
        run_id: str | None = None,
        stats: PipelineStats | None = None,
        config_sha256: str = "",
        flush: bool = False,
        *,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> RunResult:
        kw = {"run_id": run_id} if run_id else {}
        ctx = PipelineRunContext(pipeline_name=config.name, **kw)
        logger.info(
            "Batch run started",
            extra={"pipeline": config.name, "run_id": ctx.run_id},
        )

        structured = config.uses_structured_window_keys()
        if structured:
            try:
                config.check_structured_window_keys()
                transforms = self._build_transforms(config)
                in_run_snapshot = self._hydrate_structured_window(config, transforms, config_sha256)
            except Exception as exc:
                reason = (
                    str(exc) if isinstance(exc, WindowStateIntegrityError) else
                    "structured_v2 preflight failed: invalid configuration or state; original retained"
                )
                logger.error("Structured window state preflight refused; no source or sink opened",
                             extra={"pipeline": config.name, "error": reason})
                return RunResult.from_context(ctx, RunStatus.FAILED, error=reason)
        source = self._build_source(config)
        bind_control = getattr(source, "bind_run_control", None)
        if callable(bind_control):
            bind_control(stop_event, deadline)
        sinks = self._build_sinks(config)
        serializer_in = self._build_serializer_in(config)
        serializer_out = self._build_serializer_out(config)
        if not structured:
            transforms = self._build_transforms(config)
        dlq_sink = self._build_dlq_sink(config)
        # Pre-compute stable circuit-breaker keys for all sinks.
        sink_cb_keys = [self._make_sink_cb_key(config, i) for i in range(len(sinks))]
        # V18-08 (plan F): one pooled parallel-sink executor per run — the
        # sink fan-out threads are created once and reused across every chunk
        # instead of one ThreadPoolExecutor (and N threads) per chunk. The
        # size is bounded by the frozen TRAM_RPC_MAX_CONCURRENCY cap; per-sink
        # write ordering/commit semantics are unchanged (the pool only
        # parallelizes independent sink writes within a chunk).
        sink_pool: ThreadPoolExecutor | None = None
        if getattr(config, "parallel_sinks", False) and len(sinks) > 1:
            sink_pool = ThreadPoolExecutor(
                max_workers=min(len(sinks), rpc_max_concurrency()),
                thread_name_prefix="tram-sink",
            )
        # Load the durable state once at run start and hydrate; retries re-hydrate
        # from this same in-run snapshot (failed attempts persist nothing). The
        # snapshot's revision is the run's frozen §7 CAS base — each attempt's
        # delivery accounting seeds ``state_revision`` from it, so the first
        # checkpoint of a run starting against an advanced row sends the
        # hydrated revision instead of 0.
        if not structured:
            in_run_snapshot = self._hydrate_state_from_store(config, transforms, config_sha256)

        retry_count = config.retry_count if config.on_error == "retry" else 0
        retry_delay = config.retry_delay_seconds

        result = RunResult.from_context(ctx, RunStatus.FAILED, error="Max retries exceeded")
        try:
            for attempt in range(max(1, retry_count + 1)):
                # One delivery-accounting instance per attempt (matches the
                # rebuilt ctx): a failed attempt's losses never leak into the
                # final attempt's outcome.
                delivery = _RunDeliveryAccounting()
                delivery.state_revision = in_run_snapshot.revision
                # V18-06: one checkpoint gate per attempt — its transforms
                # reference the attempt's rebuilt instances and its base state
                # revision tracks the attempt's committed checkpoints.
                checkpointer = _CheckpointGate(
                    self, config=config, transforms=transforms,
                    config_sha256=config_sha256,
                )
                try:
                    self._run_batch_chunks(
                        config, source, sinks, serializer_in, serializer_out,
                        transforms, dlq_sink, ctx, sink_cb_keys=sink_cb_keys, stats=stats,
                        delivery=delivery, checkpointer=checkpointer,
                        stop_event=stop_event, deadline=deadline,
                        sink_pool=sink_pool,
                    )

                    # V18-07 (plan E): a cooperative stop (drain stop_event or
                    # the single monotonic deadline) already finished the
                    # current source unit inside the loop — the run reports
                    # ABORTED with the drain/stop reason, never clean success.
                    drained = _stop_requested(stop_event, deadline)

                    if flush:
                        # Manual flush run (design §5): emit open windows as
                        # partials (window_complete: false) and clear them from
                        # state BEFORE the save, so the persisted blob reflects
                        # the cleared windows — a later run rehydrates empty
                        # windows and never re-emits the partials (no double
                        # counting).
                        flush_records = (
                            transforms[0].close(flush=True) if structured else
                            self._close_stateful_transforms(transforms, flush=True)
                        )
                        if flush_records:
                            self._route_stateful_flush_records(
                                config, flush_records, serializer_out, sinks,
                                ctx, dlq_sink=dlq_sink, sink_cb_keys=sink_cb_keys,
                                sink_pool=sink_pool, strict=structured,
                            )

                    # V18-01 §6/§7: the delivery barrier sits before run
                    # success is constructed — a latched or commit failure must
                    # never produce clean success (replaces the success-before-
                    # close ordering). Under continue a barrier failure yields a
                    # PARTIAL outcome instead of raising.
                    commit_ok = self._commit_sinks(sinks, ctx, on_error=config.on_error)
                    if commit_ok and not drained:
                        completion_error = getattr(source, "completion_error", None)
                        if callable(completion_error):
                            message = completion_error()
                            if isinstance(message, str) and message:
                                raise SourceError(message)
                    if drained:
                        status = RunStatus.ABORTED
                        error = _stop_reason(stop_event, deadline)
                    else:
                        status = self._batch_outcome(
                            config.on_error, delivery, commit_failed=not commit_ok
                        )
                        error = None
                    result = RunResult.from_context(ctx, status, error=error)
                    result.records_failed = delivery.records_failed
                    result.dlq_succeeded = delivery.dlq_succeeded
                    result.dlq_failed = delivery.dlq_failed
                    # V18-06: the completion payload's per-sink disposition
                    # and spool maps — "where present" only (empty maps are
                    # omitted by the payload builder).
                    result.disposition = delivery.sink_disposition_map()
                    result.spool = delivery.spool_counters()
                    # Persist transform state only on the success path: a failed
                    # run keeps the previous snapshot intact (counters are
                    # cumulative, so a lost update spans the gap correctly).
                    if structured:
                        if status is RunStatus.SUCCESS:
                            self._save_structured_window(config, transforms, config_sha256, ctx.run_id)
                    else:
                        self._save_state_to_store(
                            config, transforms, config_sha256, ctx.run_id
                        )
                    logger.info(
                        "Batch run completed",
                        extra={
                            "pipeline": config.name,
                            "run_id": ctx.run_id,
                            "status": status.value,
                            "records_in": ctx.records_in,
                            "records_out": ctx.records_out,
                            "records_skipped": ctx.records_skipped,
                            "records_failed": result.records_failed,
                            "dlq_succeeded": result.dlq_succeeded,
                            "dlq_failed": result.dlq_failed,
                        },
                    )
                    return result

                except TramError as exc:
                    if config.on_error == "retry" and attempt < retry_count:
                        logger.warning(
                            "Run failed, retrying",
                            extra={
                                "pipeline": config.name,
                                "attempt": attempt + 1,
                                "retry_count": retry_count,
                                "error": str(exc),
                            },
                        )
                        time.sleep(retry_delay)
                        # Close per-attempt resources from the failed attempt
                        # before rebuilding, so sinks from failed attempts
                        # (e.g. ClickHouse flush timers) and source connections
                        # do not leak across retries.
                        self._close_sinks(sinks, dlq_sink)
                        self._close_source(source)
                        # Reset counters and rebuild ALL components for a clean retry.
                        # Rebuilding only the source on retry would reuse a potentially
                        # broken sink connection that caused the original failure.
                        # Keep the ORIGINAL run_id across the rebuild so the final
                        # RunResult (and the worker run-complete callback) carry the
                        # run_id the trigger returned (E.2 §4.1 contract).
                        ctx = PipelineRunContext(pipeline_name=config.name, run_id=ctx.run_id)
                        if stats is not None:
                            # Retry parity: the context is rebuilt for the new
                            # attempt, so the stats accumulator must be reset
                            # alongside it — otherwise live totals accumulate
                            # across attempts and can exceed the final
                            # run-history numbers (which come from the last
                            # attempt's context).
                            stats.reset()
                        source = self._build_source(config)
                        bind_control = getattr(source, "bind_run_control", None)
                        if callable(bind_control):
                            bind_control(stop_event, deadline)
                        sinks = self._build_sinks(config)
                        serializer_in = self._build_serializer_in(config)
                        serializer_out = self._build_serializer_out(config)
                        transforms = self._build_transforms(config)
                        dlq_sink = self._build_dlq_sink(config)
                        sink_cb_keys = [self._make_sink_cb_key(config, i) for i in range(len(sinks))]
                        # Re-hydrate the rebuilt transforms from the in-run
                        # snapshot — never from a fresh GET — so a failed
                        # attempt's partial writes are discarded.
                        self._apply_state(transforms, in_run_snapshot.state)
                        continue

                    result = RunResult.from_context(ctx, RunStatus.FAILED, error=str(exc))
                    result.records_failed = delivery.records_failed
                    result.dlq_succeeded = delivery.dlq_succeeded
                    result.dlq_failed = delivery.dlq_failed
                    result.disposition = delivery.sink_disposition_map()
                    result.spool = delivery.spool_counters()
                    logger.error(
                        "Batch run failed",
                        extra={"pipeline": config.name, "run_id": ctx.run_id, "error": str(exc)},
                    )
                    return result
            return result
        finally:
            self._close_stateful_transforms(transforms)
            # V18-08: shut the pooled parallel-sink executor down BEFORE the
            # sink close so no in-flight sink.write() races the teardown
            # (shutdown(wait=True) drains any straggler futures first).
            if sink_pool is not None:
                sink_pool.shutdown(wait=True)
            self._close_sinks(sinks, dlq_sink)
            self._close_source(source)
            if getattr(config, "post_batch_cleanup", False):
                _batch_cleanup_local.bytes_in = ctx.bytes_in
                try:
                    self._post_batch_cleanup(config)
                finally:
                    _batch_cleanup_local.bytes_in = None

    def _run_batch_chunks(
        self,
        config: PipelineConfig,
        source,
        sinks,
        serializer_in,
        serializer_out,
        transforms,
        dlq_sink,
        ctx: PipelineRunContext,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        delivery: _RunDeliveryAccounting | None = None,
        checkpointer: _CheckpointGate | None = None,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> None:
        """Inner loop: read source chunks and process with optional thread pool."""
        passthrough = False
        if getattr(config, "protobuf_passthrough", False) is True:
            # Runtime re-check of the registration-time eligibility gate
            # (v1.7.0 pilot B): belt and braces against schema files changing
            # on disk, plus runtime-mode conditions the config gate cannot see
            # (record_chunk_size). Any unmet condition falls back to the
            # existing dictionary path with one WARNING.
            from tram.pipeline.protobuf_passthrough import protobuf_passthrough_runtime_reasons

            reasons = protobuf_passthrough_runtime_reasons(
                config, record_chunk_size=getattr(config, "record_chunk_size", None)
            )
            if reasons:
                logger.warning(
                    "protobuf_passthrough enabled but not eligible at runtime — "
                    "falling back to the dictionary path",
                    extra={
                        "pipeline": config.name,
                        "reasons": "; ".join(reasons),
                    },
                )
            else:
                passthrough = True
        byte_passthrough = False
        if not passthrough:
            from tram.pipeline.byte_passthrough import byte_passthrough_eligible

            byte_passthrough = byte_passthrough_eligible(
                config, record_chunk_size=getattr(config, "record_chunk_size", None)
            )
        columnar_lane = False
        if not passthrough and not byte_passthrough:
            from tram.pipeline.columnar_lane import columnar_lane_eligible

            columnar_lane = columnar_lane_eligible(
                config, record_chunk_size=getattr(config, "record_chunk_size", None)
            )
        _process_workers = getattr(config, "process_workers", 1)
        if isinstance(_process_workers, int) and _process_workers > 1:
            from tram.pipeline.process_sharding import (
                process_sharding_eligible,
                run_batch_chunks_multiprocess,
            )

            if process_sharding_eligible(
                config, passthrough=passthrough, byte_passthrough=byte_passthrough
            ):
                handled = run_batch_chunks_multiprocess(
                    self, config, source, sinks, serializer_in, serializer_out,
                    transforms, dlq_sink, ctx, sink_cb_keys=sink_cb_keys, stats=stats,
                    delivery=delivery, checkpointer=checkpointer,
                    stop_event=stop_event, deadline=deadline, sink_pool=sink_pool,
                    columnar_lane=columnar_lane,
                )
                if handled:
                    return
        if config.thread_workers > 1:
            self._run_batch_chunks_threaded(
                config, source, sinks, serializer_in, serializer_out,
                transforms, dlq_sink, ctx, sink_cb_keys=sink_cb_keys, stats=stats,
                passthrough=passthrough, byte_passthrough=byte_passthrough,
                columnar_lane=columnar_lane,
                delivery=delivery, checkpointer=checkpointer,
                stop_event=stop_event, deadline=deadline, sink_pool=sink_pool,
            )
            return
        if getattr(config, "pipelined_io", False) is True and not passthrough and not byte_passthrough:
            self._run_batch_chunks_pipelined(
                config, source, sinks, serializer_in, serializer_out,
                transforms, dlq_sink, ctx, sink_cb_keys=sink_cb_keys, stats=stats,
                columnar_lane=columnar_lane,
                delivery=delivery, checkpointer=checkpointer,
                stop_event=stop_event, deadline=deadline, sink_pool=sink_pool,
            )
            return
        self._run_batch_chunks_sequential(
            config, source, sinks, serializer_in, serializer_out,
            transforms, dlq_sink, ctx, sink_cb_keys=sink_cb_keys, stats=stats,
            passthrough=passthrough, byte_passthrough=byte_passthrough,
            columnar_lane=columnar_lane,
            delivery=delivery, checkpointer=checkpointer,
            stop_event=stop_event, deadline=deadline, sink_pool=sink_pool,
        )

    def _run_batch_chunks_pipelined(
        self,
        config: PipelineConfig,
        source,
        sinks,
        serializer_in,
        serializer_out,
        transforms,
        dlq_sink,
        ctx: PipelineRunContext,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        columnar_lane: bool = False,
        delivery: _RunDeliveryAccounting | None = None,
        checkpointer: _CheckpointGate | None = None,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> None:
        """3-stage bounded pipelined batch loop (v1.10.3 Wave 4)."""
        from tram.pipeline.pipelined_io import run_batch_chunks_pipelined

        run_batch_chunks_pipelined(
            self,
            config,
            source,
            sinks,
            serializer_in,
            serializer_out,
            transforms,
            dlq_sink,
            ctx,
            sink_cb_keys=sink_cb_keys,
            stats=stats,
            columnar_lane=columnar_lane,
            delivery=delivery,
            checkpointer=checkpointer,
            stop_event=stop_event,
            deadline=deadline,
            sink_pool=sink_pool,
        )

    def _run_batch_chunks_sequential(
        self,
        config: PipelineConfig,
        source,
        sinks,
        serializer_in,
        serializer_out,
        transforms,
        dlq_sink,
        ctx: PipelineRunContext,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        passthrough: bool = False,
        byte_passthrough: bool = False,
        columnar_lane: bool = False,
        delivery: _RunDeliveryAccounting | None = None,
        checkpointer: _CheckpointGate | None = None,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> None:
        """Single-threaded batch loop. Each chunk is fully processed before the
        next one is pulled, so source finalize runs strictly after the chunk
        writes complete.

        V18-07 (plan E): a cooperative stop (``stop_event`` set or the single
        monotonic ``deadline`` reached) stops the read at the next chunk
        boundary and finishes the CURRENT source unit cleanly — the in-loop
        finalize runs with the commit barrier + checkpoint + ack so the unit is
        never left undecided by a drain.
        """
        batch_size = config.batch_size
        record_chunk_size = getattr(config, "record_chunk_size", None)
        on_error = config.on_error
        rate_limit_rps = config.rate_limit_rps
        parallel_sinks = getattr(config, "parallel_sinks", False)

        current_source_key: tuple[str, str] | None = None
        current_source_meta: dict | None = None
        current_unit: _UnitOutcome | None = None
        stopped_early = False
        drain_stopped = False
        can_prove_local_filter = (
            delivery is not None and not (passthrough or byte_passthrough or columnar_lane)
            and self._can_prove_local_filter(config, source, serializer_in, transforms)
        )
        source_iter = iter(_open_source_iter(source))
        try:
            for raw, meta in source_iter:
                if _stop_requested(stop_event, deadline):
                    logger.info(
                        "Batch run stop requested — finishing current source unit",
                        extra={"pipeline": config.name},
                    )
                    drain_stopped = True
                    break
                meta = _augment_chunk_meta(meta, ctx)
                source_key = _batch_source_unit_key(meta)
                if source_key is not None:
                    if meta.get("source_path") or meta.get("source_filename"):
                        meta["enable_safe_finalize"] = True
                    if current_source_key is not None and source_key != current_source_key:
                        self._finalize_batch_source_unit(
                            sinks, source, delivery, current_source_key,
                            current_source_meta, current_unit, ctx, on_error,
                            finalize_source=True, checkpointer=checkpointer,
                            allow_explicit_filter=True,  # observed next source unit
                        )
                        current_source_key = None
                        current_source_meta = None
                        current_unit = None
                    if current_source_key is None:
                        current_source_key = source_key
                        if delivery is not None:
                            current_unit = delivery.register_unit(source_key, dict(meta))
                            self._arm_local_filter_proof(current_unit, raw, meta, can_prove_local_filter)
                    elif current_unit is not None:
                        # A repeated source key is not a whole-file proof.
                        current_unit.local_filter_eligible = False
                    current_source_meta = dict(meta)

                if record_chunk_size:
                    self._process_chunk_incrementally(
                        raw, meta, serializer_in, transforms,
                        serializer_out, sinks, ctx, on_error, record_chunk_size,
                        batch_size, rate_limit_rps, dlq_sink,
                        parallel_sinks, sink_cb_keys, stats,
                        delivery=delivery, sink_pool=sink_pool,
                    )
                else:
                    self._process_chunk(
                        raw, meta, serializer_in, transforms,
                        serializer_out, sinks, ctx, on_error,
                        rate_limit_rps, dlq_sink, parallel_sinks, sink_cb_keys, stats,
                        passthrough=passthrough,
                        byte_passthrough=byte_passthrough,
                        columnar_lane=columnar_lane,
                        delivery=delivery, sink_pool=sink_pool,
                    )
                if source_key is not None and _broker_meta_unit_key(meta) is not None:
                    self._finalize_batch_source_unit(
                        sinks, source, delivery, source_key, meta, current_unit,
                        ctx, on_error, finalize_source=True, checkpointer=checkpointer,
                    )
                    current_source_key = None
                    current_source_meta = None
                    current_unit = None
                if batch_size and ctx.records_in >= batch_size:
                    logger.info(
                        "batch_size limit reached, stopping source read",
                        extra={"pipeline": config.name, "batch_size": batch_size},
                    )
                    stopped_early = True
                    break
        except Exception:
            if current_source_meta is not None:
                self._finalize_source_for_sinks(
                    sinks, current_source_meta, success=False, ctx=ctx
                )
                source.finalize(current_source_meta, success=False)
            raise
        else:
            if current_source_meta is not None:
                self._finalize_batch_source_unit(
                    sinks, source, delivery, current_source_key,
                    current_source_meta, current_unit, ctx, on_error,
                    # V18-07: a drain stop finalizes the current unit cleanly
                    # (commit barrier + checkpoint + ack) — only a batch_size
                    # boundary keeps the incomplete file unmarked.
                    finalize_source=not stopped_early or drain_stopped,
                    checkpointer=checkpointer,
                    allow_explicit_filter=not (stopped_early or drain_stopped),
                )
        finally:
            close = getattr(source_iter, "close", None)
            if callable(close):
                close()

    def _run_batch_chunks_threaded(
        self,
        config: PipelineConfig,
        source,
        sinks,
        serializer_in,
        serializer_out,
        transforms,
        dlq_sink,
        ctx: PipelineRunContext,
        sink_cb_keys: list[str] | None = None,
        stats: PipelineStats | None = None,
        passthrough: bool = False,
        byte_passthrough: bool = False,
        columnar_lane: bool = False,
        delivery: _RunDeliveryAccounting | None = None,
        checkpointer: _CheckpointGate | None = None,
        stop_event: threading.Event | None = None,
        deadline: float | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
    ) -> None:
        """Multi-threaded batch loop: bounded in-flight chunks + deferred finalize.

        Chunks are submitted in read order, but once ``_batch_inflight_cap``
        futures are outstanding the oldest one is drained (blocking) before the
        source generator is advanced again. This bounds queued-but-unprocessed
        payloads (~2x thread_workers) instead of buffering the entire source
        (RCA #16).

        Source units (files) are finalized only after every chunk they yielded
        has been drained — never while writes are still pending — so
        move/delete/mark happen strictly after the chunks were actually written
        (code review A2). On abort the in-flight unit is left untouched so a
        retry can reprocess it.
        """
        batch_size = config.batch_size
        on_error = config.on_error
        cap = _batch_inflight_cap(config.thread_workers)
        parallel_sinks = getattr(config, "parallel_sinks", False)
        record_chunk_size = getattr(config, "record_chunk_size", None)

        in_flight: deque[tuple[Future, tuple | None, dict]] = deque()
        # Source units in submission order; each entry:
        # [source_key, first_chunk_meta, remaining_chunks, fully_submitted]
        units: deque[list] = deque()

        def _submit(raw: bytes, meta: dict) -> None:
            meta = _augment_chunk_meta(meta, ctx)
            # Register the unit's outcome BEFORE the future can start on a
            # worker thread — the worker's record_chunk/record_loss must find
            # the tracker already in the dict (a submit-then-register order
            # races the first `_process_records` of the unit).
            key = _batch_source_unit_key(meta)
            if key is not None:
                if meta.get("source_path") or meta.get("source_filename"):
                    meta["enable_safe_finalize"] = True
                if units and units[-1][0] == key:
                    units[-1][2] += 1
                else:
                    if units:
                        units[-1][3] = True  # previous unit fully submitted
                    unit = delivery.register_unit(key, dict(meta)) if delivery is not None else None
                    complete_record = _broker_meta_unit_key(meta) is not None
                    units.append([key, dict(meta), 1, complete_record, unit])
            if record_chunk_size:
                # GH #48 §2.10: honor record_chunk_size on the threaded path
                # too — parse_chunks bounds the fan-out per chunk instead of
                # materializing the whole split (asn1) in one parse(). The
                # in-flight cap is unchanged (futures are what get bounded);
                # batch_size truncation stays approximate like the sequential
                # path's accepted over-submission.
                fut = pool.submit(
                    self._process_chunk_incrementally,
                    raw, meta, serializer_in, transforms,
                    serializer_out, sinks, ctx, on_error,
                    record_chunk_size, batch_size, config.rate_limit_rps,
                    dlq_sink, parallel_sinks, sink_cb_keys, stats,
                    delivery=delivery, sink_pool=sink_pool,
                )
            else:
                fut = pool.submit(
                    self._process_chunk,
                    raw, meta, serializer_in, transforms,
                    serializer_out, sinks, ctx, on_error,
                    config.rate_limit_rps, dlq_sink, parallel_sinks, sink_cb_keys, stats,
                    passthrough=passthrough,
                    byte_passthrough=byte_passthrough,
                    columnar_lane=columnar_lane,
                    delivery=delivery, sink_pool=sink_pool,
                )
            in_flight.append((fut, key, meta))

        def _drain_one() -> None:
            fut, key, _meta = in_flight.popleft()
            try:
                fut.result()
            except TramError as exc:
                if on_error == "abort":
                    raise
                if on_error == "retry" and delivery is not None and delivery.has_loss():
                    # Sink/unit failure with recorded loss under retry: hand it
                    # to the run/unit retry loop — never a swallowed
                    # SUCCESS-with-loss (plan C).
                    raise
                ctx.record_error(str(exc))
                if stats is not None:
                    stats.increment(skipped=1, errors=[str(exc)])
            if key is not None and units and units[0][0] == key:
                units[0][2] -= 1
                if units[0][2] == 0 and units[0][3]:
                    finished = units.popleft()
                    self._finalize_batch_source_unit(
                        sinks, source, delivery, finished[0], finished[1],
                        finished[4], ctx, on_error, finalize_source=True,
                        checkpointer=checkpointer,
                    )

        with ThreadPoolExecutor(max_workers=config.thread_workers) as pool:
            source_iter = iter(_open_source_iter(source))
            try:
                stopped_early = False
                drain_stopped = False
                for raw, meta in source_iter:
                    if _stop_requested(stop_event, deadline):
                        logger.info(
                            "Batch run stop requested — finishing current source unit",
                            extra={"pipeline": config.name},
                        )
                        drain_stopped = True
                        break
                    _submit(raw, meta)
                    while len(in_flight) >= cap:
                        _drain_one()
                    # batch_size is checked after ctx.records_in is updated by
                    # workers; slight over-submission is acceptable.
                    if batch_size and ctx.records_in >= batch_size:
                        logger.info(
                            "batch_size limit reached, stopping source read",
                            extra={"pipeline": config.name, "batch_size": batch_size},
                        )
                        stopped_early = True
                        break
                if units and not stopped_early and not drain_stopped:
                    # Natural end of the source: the last unit is fully
                    # submitted, so it may be finalized once its chunks drain.
                    # On a batch_size stop or mid-file drain stop the generator
                    # was abandoned before EOF, so an incomplete file unit must
                    # stay unmarked (already-complete broker records already have
                    # units[-1][3] == True).
                    units[-1][3] = True
                while in_flight:
                    _drain_one()
            except Exception:
                # Abort or source error: never finalize units whose chunks were
                # not all drained — their files stay unmarked/unmoved so a retry
                # can reprocess them. Cancel what can be cancelled; the pool
                # shutdown in the with-block waits for any running futures.
                for fut, _key, _meta in in_flight:
                    fut.cancel()
                raise
            finally:
                close = getattr(source_iter, "close", None)
                if callable(close):
                    close()

    # ── Stream run ────────────────────────────────────────────────────────────

    def stream_run(
        self,
        config: PipelineConfig,
        stop_event: threading.Event,
        stats: PipelineStats | None = None,
        config_sha256: str = "",
        *,
        deadline: float | None = None,
    ) -> RunResult | None:
        """Run indefinitely until stop_event is set.

        *config_sha256* is the D.2 §6.1 YAML fingerprint used to discard stale
        transform state on config change (design F.1 §3.2d). When the pipeline
        sets ``state_persist_interval_s``, the durable state blob is PUT
        periodically (timed with the chunk loop, not a new thread) so a D.2
        redispatch that hydrates recovers the state up to the last snapshot.

        V18-07 (plan E): ``deadline`` is the single monotonic drain deadline.
        The reader is interrupted when it is reached (the cooperative stop path
        — drain the micro-batch buffer, close hooks, persist state — runs
        exactly like a stop request); the run then returns an ``aborted``
        ``RunResult`` carrying the drain reason so the completion recorded by
        the caller is honest.

        V18-09: the run ALWAYS returns a ``RunResult`` — a natural end or a
        plain stop_event stop report ``success`` (the caller's previous
        behavior for those exits), the drain deadline reports ``aborted``.
        Either way the result carries the run-scoped delivery accounting
        (``records_failed`` / ``dlq_succeeded`` / ``dlq_failed`` plus the
        per-sink ``disposition`` and ``spool`` maps) so the caller's completion
        payload records the same per-sink/spool data the batch path carries.
        """
        if config.uses_structured_window_keys():
            return RunResult.from_context(
                PipelineRunContext(pipeline_name=config.name), RunStatus.FAILED,
                error="structured_v2 window keys do not support stream execution",
            )

        logger.info("Stream run started", extra={"pipeline": config.name})

        source = self._build_source(config)
        sinks = self._build_sinks(config)
        serializer_in = self._build_serializer_in(config)
        serializer_out = self._build_serializer_out(config)
        transforms = self._build_transforms(config)
        dlq_sink = self._build_dlq_sink(config)
        sink_cb_keys = [self._make_sink_cb_key(config, i) for i in range(len(sinks))]
        # V18-08 (plan F): one pooled parallel-sink executor per stream run
        # (see ``_batch_run_inner``) — fan-out threads created once, reused
        # across every flush instead of per-chunk pool churn. Bounded by the
        # frozen TRAM_RPC_MAX_CONCURRENCY cap.
        sink_pool: ThreadPoolExecutor | None = None
        if getattr(config, "parallel_sinks", False) and len(sinks) > 1:
            sink_pool = ThreadPoolExecutor(
                max_workers=min(len(sinks), rpc_max_concurrency()),
                thread_name_prefix="tram-sink",
            )

        if getattr(config, "protobuf_passthrough", False) is True:
            # v1.7.0 pilot B: stream mode always uses the micro-batch flush
            # buffer (GH #78), which passthrough does not support — the run
            # falls back to the dictionary path with one WARNING. The batch
            # path re-checks eligibility per run in _run_batch_chunks.
            from tram.pipeline.protobuf_passthrough import protobuf_passthrough_runtime_reasons

            reasons = protobuf_passthrough_runtime_reasons(config)
            reasons.append(
                "stream mode uses the micro-batch flush buffer — passthrough "
                "writes chunks immediately and is not supported on the buffered "
                "stream path"
            )
            logger.warning(
                "protobuf_passthrough enabled but not eligible at runtime — "
                "falling back to the dictionary path",
                extra={"pipeline": config.name, "reasons": "; ".join(reasons)},
            )

        ctx = PipelineRunContext(pipeline_name=config.name)

        # Per-run delivery accounting for the stream paths (V18-01 §7): source
        # units are decided at unit boundaries by the executor loop — never by
        # the interval flusher — so per-unit ack dispositions come from the
        # same _UnitOutcome machinery as the batch path.
        delivery = _RunDeliveryAccounting()

        # V18-06: one checkpoint gate per stream run (transforms are never
        # rebuilt on the stream path); its base state revision tracks the run's
        # committed checkpoints.
        checkpointer = _CheckpointGate(
            self, config=config, transforms=transforms, config_sha256=config_sha256,
        )

        # Hydrate stateful transforms at run start; a D.2 redispatch then
        # recovers state up to the last persisted snapshot. The snapshot's
        # revision seeds the run's frozen §7 CAS base — a stream resuming
        # against an advanced row checkpoints with the hydrated revision,
        # never 0.
        snapshot = self._hydrate_state_from_store(config, transforms, config_sha256)
        delivery.state_revision = snapshot.revision

        persist_interval = float(getattr(config, "state_persist_interval_s", 0) or 0)
        last_persist = time.monotonic()

        def _maybe_persist_state() -> None:
            nonlocal last_persist
            if persist_interval <= 0:
                return
            if time.monotonic() - last_persist >= persist_interval:
                self._save_state_to_store(config, transforms, config_sha256, ctx.run_id)
                last_persist = time.monotonic()

        # Stream micro-batching (GH #78): buffer records and flush to sinks per
        # batch (record threshold OR flush interval, mirroring kafka
        # max_poll_records) instead of one serialized sink write per message.
        # The interval timer thread bounds the end-to-end latency of buffered
        # records when the source is quieter than the record threshold; it is
        # joined in the finally before the sinks close.
        flush_buffer = _StreamFlushBuffer(
            record_threshold=_effective_stream_flush_records(config),
            interval_s=_effective_stream_flush_interval(config),
        )
        flusher_stop = threading.Event()
        # Serializes every flush of this run: the interval timer thread, the
        # chunk-loop flush, the threaded workers, and the final/crash drains
        # all funnel into _flush_now, and the lock is held across the drain AND
        # the sink write. Without it two concurrent drains would hand out
        # disjoint records and write both to the same sink instances at once —
        # an unlocked RollingWriter would then allocate the same {part} path
        # twice (silent overwrite) and KafkaSink's lazy producer init would
        # race (v1.6.0 independent review finding 1).
        flush_lock = threading.Lock()
        broker_decide_lock = threading.Lock()
        flusher_errors: _queue.Queue = _queue.Queue()

        def _raise_flusher_error() -> None:
            if not flusher_errors.empty():
                raise flusher_errors.get_nowait()

        def _flush_now() -> bool:
            # Drain and rate-limit outside flush_lock so _rate_limit sleeps do
            # not stall other workers or broker finalization; flush_lock is
            # acquired only around the actual sink.write() calls.
            return self._flush_stream_buffer(
                flush_buffer, serializer_out, sinks, ctx, config.on_error,
                config.rate_limit_rps, dlq_sink,
                getattr(config, "parallel_sinks", False), sink_cb_keys, stats,
                delivery=delivery, sink_pool=sink_pool, flush_lock=flush_lock,
            )

        def _drain_and_wait() -> None:
            """Drain buffered records and wait for all in-flight flushes (Q3)."""
            while True:
                if _flush_now():
                    continue
                flush_buffer.wait_inflight_flushes()
                if flush_buffer.is_idle():
                    break

        def _decide_brokers() -> None:
            if not flush_buffer.has_completed():
                return
            self._finalize_stream_broker_units(
                flush_buffer, sinks, source, delivery, ctx,
                config.on_error, checkpointer,
                flush_lock=flush_lock,
                broker_decide_lock=broker_decide_lock,
            )

        def _interval_flusher() -> None:
            wake = max(flush_buffer.interval_s / 2, 0.05)
            while not flusher_stop.wait(wake):
                if not flush_buffer.due():
                    continue
                try:
                    _flush_now()
                except Exception as exc:
                    logger.error(
                        "Stream interval flush failed",
                        extra={"pipeline": config.name, "error": str(exc)},
                    )
                    if (
                        config.on_error == "abort"
                        or isinstance(exc, _DLQDeliveryError)
                        or (config.on_error == "retry" and delivery.has_loss())
                    ):
                        flusher_errors.put(exc)
                        flusher_stop.set()
                        stop_event.set()
                        return

        flusher_thread = threading.Thread(
            target=_interval_flusher, daemon=True, name="tram-stream-flusher"
        )
        flusher_thread.start()

        # Watcher: when the APScheduler stop_event fires OR the drain deadline
        # expires (Q13), call source.stop() so blocking sources unblock immediately.
        # The local stream_exit event ends the watcher when the stream run exits
        # any other way (crash/exception path), so a crash-looping stream never
        # accumulates one leaked watcher thread per cycle.
        stream_exit = threading.Event()

        def _stop_watcher() -> None:
            while not stream_exit.is_set():
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    wait_s = min(0.25, remaining)
                else:
                    wait_s = 0.25
                if stop_event.wait(wait_s):
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
            if stream_exit.is_set():
                return
            if hasattr(source, "stop"):
                try:
                    source.stop()
                except Exception:
                    pass

        watcher = threading.Thread(target=_stop_watcher, daemon=True, name="tram-stop-watcher")
        watcher.start()

        graceful_stop = False
        source_iter = None
        try:
            source_iter = iter(_open_source_iter(source))
            if config.thread_workers > 1:
                self._stream_run_threaded(
                    config, source, sinks, serializer_in, serializer_out,
                    transforms, dlq_sink, ctx, stop_event, stats,
                    sink_cb_keys=sink_cb_keys,
                    on_persist=_maybe_persist_state,
                    flush_buffer=flush_buffer,
                    flush_lock=flush_lock,
                    delivery=delivery,
                    checkpointer=checkpointer,
                    deadline=deadline,
                    sink_pool=sink_pool,
                    source_iter=source_iter,
                    broker_decide_lock=broker_decide_lock,
                    flusher_errors=flusher_errors,
                )
            else:
                current_source_key: tuple[str, str] | None = None
                current_source_meta: dict | None = None
                current_unit: _UnitOutcome | None = None
                stopped = False
                for raw, meta in source_iter:
                    _raise_flusher_error()
                    if stop_event.is_set():
                        logger.info("Stream stop requested", extra={"pipeline": config.name})
                        stopped = True
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        logger.info(
                            "Stream drain deadline reached — interrupting reader",
                            extra={"pipeline": config.name},
                        )
                        stopped = True
                        break
                    source_key = _stream_source_unit_key(source, meta)
                    broker_record = _stream_batch_broker(meta)
                    if broker_record:
                        delivery.register_unit(source_key, dict(meta))
                    elif source_key is not None:
                        if current_source_key is not None and source_key != current_source_key:
                            # Q3: drain micro-batch buffer AND wait for any
                            # concurrent interval flush to complete before
                            # finalizing the previous source unit.
                            _drain_and_wait()
                            _raise_flusher_error()
                            # Delivery barrier + ack gate + legacy finalize for
                            # the finished unit (V18-01 §7): commit every
                            # matched sink and check latched errors BEFORE any
                            # ack — a commit failure never acks and never marks
                            # the unit done. Ack decisions belong to the
                            # executor's unit disposition, never the interval
                            # flusher.
                            self._finalize_batch_source_unit(
                                sinks, source, delivery, current_source_key,
                                current_source_meta, current_unit, ctx,
                                config.on_error, finalize_source=True,
                                checkpointer=checkpointer,
                            )
                            current_source_key = None
                            current_source_meta = None
                            current_unit = None
                        if current_source_key is None:
                            current_source_key = source_key
                            if delivery is not None:
                                current_unit = delivery.register_unit(source_key, dict(meta))
                        current_source_meta = dict(meta)
                    if self._process_chunk(
                        raw, meta, serializer_in, transforms,
                        serializer_out, sinks, ctx, config.on_error,
                        config.rate_limit_rps, dlq_sink,
                        getattr(config, "parallel_sinks", False),
                        sink_cb_keys,
                        stats,
                        flush_buffer=flush_buffer,
                        delivery=delivery,
                        sink_pool=sink_pool,
                    ):
                        # Record threshold / flush interval / source-batch-end.
                        _flush_now()
                    if broker_record and meta.get("source_batch_end"):
                        _drain_and_wait()
                        _raise_flusher_error()
                        _decide_brokers()
                    _maybe_persist_state()
                _raise_flusher_error()
                # On a stop the generator was abandoned mid-file; the current
                # file stays unmarked (matches the pre-hook behavior). On a
                # natural end, drain the micro-batch buffer AND wait for any
                # in-flight interval flushes BEFORE finalizing the current
                # source unit (GH #78, Q3).
                if current_source_meta is not None and not stopped:
                    _drain_and_wait()
                    _raise_flusher_error()
                    self._finalize_batch_source_unit(
                        sinks, source, delivery, current_source_key,
                        current_source_meta, current_unit, ctx,
                        config.on_error, finalize_source=True,
                        checkpointer=checkpointer,
                    )
            # The chunk loop drained (or was stopped) without an exception:
            # drain the micro-batch buffer and wait for any in-flight flushes
            # so records counted in at arrival are never silently stranded.
            _drain_and_wait()
            _raise_flusher_error()
            _decide_brokers()
            graceful_stop = True
        except Exception as exc:
            logger.error(
                "Stream run error",
                extra={"pipeline": config.name, "error": str(exc)},
                exc_info=True,
            )
            # Crash path: best-effort drain so buffered-but-unflushed records
            # are surfaced (flushed to the sinks, or counted as skipped with the
            # error recorded) instead of silently vanishing with the run.
            try:
                _flush_now()
            except Exception as flush_exc:
                logger.error(
                    "Stream crash-path buffer drain failed",
                    extra={"pipeline": config.name, "error": str(flush_exc)},
                )
            raise
        finally:
            close = getattr(source_iter, "close", None)
            if callable(close):
                close()
            # End the stop-watcher as early as possible: on the crash path the
            # stop_event never fires, so without this the watcher thread would
            # leak (one per crash cycle). On the graceful path the controller
            # already set stop_event and the source was unblocked, so the
            # watcher has nothing left to do.
            stream_exit.set()
            # Stop the interval flusher before the final drains / sink close so
            # no concurrent flush races the stateful-transform flush records or
            # the sink teardown. The join is unbounded on purpose: the flusher
            # is daemon and its flush is bounded by the sink write timeouts
            # (e.g. kafka future.get(timeout=10)), so waiting it out guarantees
            # no in-flight sink.write() is still running when _close_sinks runs
            # (v1.6.0 independent review finding 4 — a 2s cap could be outlived
            # by a slow flush and tear down the sink under it).
            flusher_stop.set()
            flusher_thread.join(timeout=30.0)
            # Graceful stop: close hooks honoring each stateful transform's
            # flush_on_close field (window_aggregate emits its open windows as
            # partials, then the final state blob reflects the cleared windows
            # — no double emission after a redispatch). An exception/crash
            # path never flushes: partials are not emitted and the open
            # windows stay in the saved state so a redispatch continues them
            # (the D.2 snapshot-recovery story).
            if graceful_stop:
                flush_records = self._close_stateful_transforms(
                    transforms,
                    flush_resolver=lambda t: bool(
                        getattr(t, "flush_on_close", False)
                    ),
                )
            else:
                flush_records = self._close_stateful_transforms(
                    transforms, flush=False
                )
            if flush_records:
                self._route_stateful_flush_records(
                    config, flush_records, serializer_out, sinks, ctx,
                    dlq_sink=dlq_sink, sink_cb_keys=sink_cb_keys,
                    sink_pool=sink_pool,
                )
            self._save_state_to_store(config, transforms, config_sha256, ctx.run_id)
            # V18-08: shut the pooled parallel-sink executor down BEFORE the
            # sink close (no in-flight sink.write() may race the teardown).
            if sink_pool is not None:
                sink_pool.shutdown(wait=True)
            # Close sinks AFTER flush-record routing (the flush writes ride the
            # same sink instances) and BEFORE the source — mirrors the batch
            # finally. Releases run-scoped resources (ClickHouse flush
            # timer/buffer, SFTP/AMQP/NATS connections) that a stopped or
            # crashed stream would otherwise pin for the process lifetime.
            self._close_sinks(sinks, dlq_sink)
            self._close_source(source)
            watcher.join(timeout=1)
            logger.info(
                "Stream run ended",
                extra={
                    "pipeline": config.name,
                    "records_in": ctx.records_in,
                    "records_out": ctx.records_out,
                    "records_skipped": ctx.records_skipped,
                },
            )

        # V18-07: a reader interrupted by the single monotonic drain deadline
        # reports ABORTED with the drain reason (the graceful-stop finally above
        # already drained the buffer and closed hooks). A natural end and a
        # plain stop_event stop finish the same graceful-stop path and report
        # SUCCESS — both exits keep the caller's prior behavior, now with a
        # result to carry the run-scoped delivery accounting.
        if deadline is not None and time.monotonic() >= deadline:
            result = RunResult.from_context(
                ctx,
                RunStatus.ABORTED,
                error="drained: worker drain deadline exceeded",
            )
        else:
            result = RunResult.from_context(
                ctx, self._batch_outcome(config.on_error, delivery, commit_failed=False),
            )
        # V18-09: surface the stream's run-scoped delivery accounting on the
        # completion exactly like the batch path — the per-sink disposition and
        # spool maps plus the delivery counters the worker's completion payload
        # records ("where present": empty maps stay absent from the payload).
        result.records_failed = delivery.records_failed
        result.dlq_succeeded = delivery.dlq_succeeded
        result.dlq_failed = delivery.dlq_failed
        result.disposition = delivery.sink_disposition_map()
        result.spool = delivery.spool_counters()
        return result

    def _stream_run_threaded(
        self,
        config: PipelineConfig,
        source,
        sinks,
        serializer_in,
        serializer_out,
        transforms,
        dlq_sink,
        ctx: PipelineRunContext,
        stop_event: threading.Event,
        stats: PipelineStats | None = None,
        sink_cb_keys: list[str] | None = None,
        on_persist=None,
        flush_buffer: _StreamFlushBuffer | None = None,
        flush_lock: threading.Lock | None = None,
        delivery: _RunDeliveryAccounting | None = None,
        checkpointer: _CheckpointGate | None = None,
        deadline: float | None = None,
        sink_pool: ThreadPoolExecutor | None = None,
        source_iter=None,
        broker_decide_lock: threading.Lock | None = None,
        flusher_errors: _queue.Queue | None = None,
    ) -> None:
        """Stream mode with N worker threads. Producer reads; workers process.

        With a *flush_buffer* (stream micro-batching, GH #78) workers defer the
        sink write to the micro-batch flush: parse/transform at arrival, one
        serialized sink write per flush. *flush_lock* is the run's flush
        serialization lock (see ``stream_run``): worker flushes and the reader
        thread's drain-before-finalize must not interleave sink writes with the
        interval timer thread. The final drain of whatever is left in the
        buffer happens in ``stream_run`` after the workers have joined.
        Broker-identity metas (Kafka partition/offset/epoch, AMQP delivery
        tag/message id) register per-record units (V18-02): each decided unit
        is committed and ``source.ack(meta, disposition)`` runs at its boundary
        — never from the workers — so a kafka ``ack()`` only records completion
        and the poll loop (reader thread) issues the consolidated per-partition
        commit (the legacy poll-batch commit path is unchanged for legacy
        pipelines).
        """
        # Bounded queue gives backpressure: producer blocks if workers are slow
        chunk_q: _queue.Queue = _queue.Queue(maxsize=config.thread_workers * 2)
        on_error = config.on_error
        worker_errors: _queue.Queue = _queue.Queue()
        workers_stop = threading.Event()

        def _check_errors() -> None:
            if not worker_errors.empty():
                raise worker_errors.get_nowait()
            if flusher_errors is not None and not flusher_errors.empty():
                raise flusher_errors.get_nowait()

        def _flush_now() -> bool:
            return self._flush_stream_buffer(
                flush_buffer, serializer_out, sinks, ctx, on_error,
                config.rate_limit_rps, dlq_sink,
                getattr(config, "parallel_sinks", False), sink_cb_keys, stats,
                delivery=delivery, sink_pool=sink_pool, flush_lock=flush_lock,
            )

        def _drain_before_finalize() -> None:
            """Mirror the single-threaded drain-before-finalize (Q3).

            A file must never be marked processed while its records still sit
            in the chunk queue, in the micro-batch buffer, or in an in-flight
            flush (e.g. ``_interval_flusher``). ``chunk_q.join()`` waits for
            workers to finish parsing/appending, then we drain any buffered
            records and wait on ``flush_buffer.wait_inflight_flushes()`` until
            all concurrent flushes complete.
            """
            chunk_q.join()
            _check_errors()
            if flush_buffer is not None:
                while True:
                    if _flush_now():
                        continue
                    flush_buffer.wait_inflight_flushes()
                    if flush_buffer.is_idle():
                        break
            _check_errors()

        def _decide_brokers() -> None:
            if not flush_buffer.has_completed():
                return
            self._finalize_stream_broker_units(
                flush_buffer, sinks, source, delivery, ctx, on_error, checkpointer,
                flush_lock=flush_lock,
                broker_decide_lock=broker_decide_lock,
            )

        def _worker() -> None:
            while True:
                try:
                    item = chunk_q.get(timeout=0.1)
                except _queue.Empty:
                    if workers_stop.is_set():
                        return
                    continue
                if item is None:
                    chunk_q.task_done()
                    return
                raw, meta = item
                try:
                    if _stream_batch_broker(meta):
                        # The reader flushes the poll boundary after all of
                        # its workers finish; the last queued record may finish first.
                        meta = dict(meta)
                        meta["source_batch_end"] = False
                    needs_flush = self._process_chunk(
                        raw, meta, serializer_in, transforms,
                        serializer_out, sinks, ctx, on_error,
                        config.rate_limit_rps, dlq_sink,
                        getattr(config, "parallel_sinks", False),
                        sink_cb_keys,
                        stats,
                        flush_buffer=flush_buffer,
                        delivery=delivery,
                        sink_pool=sink_pool,
                    )
                    if flush_buffer is not None and needs_flush:
                        _flush_now()
                except Exception as exc:
                    worker_errors.put(exc)
                    logger.error(
                        "Stream worker error",
                        extra={"pipeline": config.name, "error": str(exc)},
                    )
                finally:
                    chunk_q.task_done()

        threads = [
            threading.Thread(target=_worker, daemon=True, name=f"tram-stream-{i}")
            for i in range(config.thread_workers)
        ]
        for t in threads:
            t.start()

        try:
            queue_depth_gauge = _get_run_metrics(ctx).stream_queue_depth
        except Exception:
            queue_depth_gauge = None
        queue_sample_counter = 0

        try:
            current_source_key: tuple[str, str] | None = None
            current_source_meta: dict | None = None
            current_unit: _UnitOutcome | None = None
            stopped = False
            for raw, meta in source_iter if source_iter is not None else _open_source_iter(source):
                _check_errors()
                if stop_event.is_set():
                    logger.info("Stream stop requested", extra={"pipeline": config.name})
                    stopped = True
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    logger.info(
                        "Stream drain deadline reached — interrupting reader",
                        extra={"pipeline": config.name},
                    )
                    stopped = True
                    break
                source_key = _stream_source_unit_key(source, meta)
                broker_record = _stream_batch_broker(meta)
                if broker_record:
                    delivery.register_unit(source_key, dict(meta))
                elif source_key is not None:
                    if current_source_key is not None and source_key != current_source_key:
                        _drain_before_finalize()
                        # Delivery barrier + ack gate + legacy finalize
                        # (V18-01 §7): commit every matched sink and check
                        # latched errors BEFORE any ack — a commit failure
                        # never acks and never marks the unit done. The
                        # interval flusher is not an owner of this decision.
                        self._finalize_batch_source_unit(
                            sinks, source, delivery, current_source_key,
                            current_source_meta, current_unit, ctx, on_error,
                            finalize_source=True, checkpointer=checkpointer,
                        )
                        current_source_key = None
                        current_source_meta = None
                        current_unit = None
                    if current_source_key is None:
                        current_source_key = source_key
                        if delivery is not None:
                            current_unit = delivery.register_unit(source_key, dict(meta))
                    current_source_meta = dict(meta)
                # Interruptible backpressure: check stop_event, deadline, and
                # worker errors while waiting for queue space so stalled or
                # failed workers never deadlock the producer.
                enqueued = False
                while not enqueued:
                    _check_errors()
                    if stop_event.is_set() or (
                        deadline is not None and time.monotonic() >= deadline
                    ):
                        stopped = True
                        break
                    try:
                        chunk_q.put((raw, meta), timeout=0.1)
                        enqueued = True
                    except _queue.Full:
                        continue
                if not enqueued:
                    break
                if broker_record and meta.get("source_batch_end"):
                    _drain_before_finalize()
                    _decide_brokers()
                if on_persist is not None:
                    on_persist()
                if queue_depth_gauge is not None:
                    queue_sample_counter += 1
                    if queue_sample_counter & 15 == 0:
                        try:
                            queue_depth_gauge.set(chunk_q.qsize())
                        except Exception:
                            pass
            _check_errors()
            if current_source_meta is not None and not stopped:
                _drain_before_finalize()
                self._finalize_batch_source_unit(
                    sinks, source, delivery, current_source_key,
                    current_source_meta, current_unit, ctx, on_error,
                    finalize_source=True, checkpointer=checkpointer,
                )
        finally:
            # Signal all workers to stop without blocking on a full queue
            # (deadlock-safe even if workers exited early or stalled).
            workers_stop.set()
            for _ in threads:
                try:
                    chunk_q.put_nowait(None)
                except _queue.Full:
                    break
            join_deadline = time.monotonic() + 30.0
            for t in threads:
                remaining = max(0.0, join_deadline - time.monotonic())
                t.join(timeout=remaining)
            _check_errors()
            if queue_depth_gauge is not None:
                try:
                    queue_depth_gauge.set(0)
                except Exception:
                    pass

    # ── Dry run ─────────────────────────────────────────────────────────────

    def dry_run(self, config: PipelineConfig) -> dict:
        """Validate pipeline wiring without performing any I/O.

        Successfully built source/sink instances are closed best-effort before
        returning (in a finally), so a dry-run of e.g. a ClickHouse-sink
        pipeline does not leak its self-rescheduling flush timer — the API
        router builds a fresh PipelineExecutor per request.
        """
        issues = []
        built_source = None
        built_sinks: list[tuple] = []
        built_dlq = None

        try:
            try:
                built_source = self._build_source(config)
            except Exception as exc:
                issues.append(f"source: {exc}")

            try:
                built_sinks = self._build_sinks(config)
            except Exception as exc:
                issues.append(f"sinks: {exc}")

            try:
                self._build_serializer_in(config)
            except Exception as exc:
                issues.append(f"serializer_in: {exc}")

            try:
                self._build_serializer_out(config)
            except Exception as exc:
                issues.append(f"serializer_out: {exc}")

            try:
                self._build_transforms(config)
            except Exception as exc:
                issues.append(f"transforms: {exc}")

            if config.dlq is not None:
                try:
                    built_dlq = self._build_dlq_sink(config)
                except Exception as exc:
                    issues.append(f"dlq: {exc}")

            issues.extend(self._validate_sink_templates(config))
        finally:
            # Best-effort close of successfully built instances only — a
            # constructor failure leaves the variable None/[] and close errors
            # are swallowed, so cleanup never masks the validation result.
            self._close_sinks(built_sinks, built_dlq)
            if built_source is not None:
                self._close_source(built_source)

        return {"valid": len(issues) == 0, "issues": issues}

    def _validate_sink_templates(self, config: PipelineConfig) -> list[str]:
        issues: list[str] = []
        sink_entries = [(sink.type, sink) for sink in config.sinks]
        if config.dlq is not None:
            sink_entries.append(("dlq", config.dlq))
        for sink_label, sink_cfg in sink_entries:
            for attr in _FILE_TEMPLATE_ATTRS:
                template = getattr(sink_cfg, attr, None)
                if not isinstance(template, str):
                    continue
                for issue in validate_template_tokens(template):
                    issues.append(f"{sink_label}.{attr}: {issue}")
        return issues
