"""3-stage bounded pipelined I/O overlap for batch execution (v1.10.3 Wave 4).

Stage 1 (ReaderThread)     -> Q1(maxsize=2)
Stage 2 (Main thread)      -> parse + transforms (incl. StatefulTransform) + serde -> Q2(maxsize=2)
Stage 3 (SinkWriterThread) -> sink.write() + source-unit finalization

Preserves strict FIFO chunk ordering and single-threaded stateful transform
execution while overlapping source I/O, CPU transform/serde, and sink write
I/O. Propagates exceptions cleanly from any stage and joins both helper
threads on exit.
"""

from __future__ import annotations

import logging
import queue as _queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from tram.connectors.file_sink_common import extract_field_paths
from tram.core.exceptions import TramError
from tram.interfaces.base_source import DecodedBatch

if TYPE_CHECKING:
    from tram.core.context import PipelineRunContext
    from tram.core.stats import PipelineStats
    from tram.models.pipeline import PipelineConfig

logger = logging.getLogger(__name__)


def run_batch_chunks_pipelined(
    executor,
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
    delivery=None,
    checkpointer=None,
    stop_event: threading.Event | None = None,
    deadline: float | None = None,
    sink_pool: ThreadPoolExecutor | None = None,
) -> None:
    """Execute batch chunks using a 3-stage bounded pipeline."""
    from tram.metrics.registry import (
        DLQ_RECORDS,
        DURATION,
        ERRORS,
        RECORDS_IN,
        RECORDS_OUT,
        RECORDS_SKIP,
    )
    from tram.pipeline.byte_passthrough import _write_sinks as _write_preserialized_sinks
    from tram.pipeline.executor import (
        _augment_chunk_meta,
        _batch_source_unit_key,
        _broker_meta_unit_key,
        _DLQDeliveryError,
        _open_source_iter,
        _payload_size_bytes,
        _sink_filename_template,
        _source_unit_key,
        _stop_requested,
        _write_dlq_envelope,
    )

    batch_size = config.batch_size
    record_chunk_size = getattr(config, "record_chunk_size", None)
    on_error = config.on_error
    rate_limit_rps = config.rate_limit_rps
    parallel_sinks = getattr(config, "parallel_sinks", False)

    # Can Stage 2 pre-serialize output bytes so Stage 3 only does sink I/O?
    can_preserialize = (
        dlq_sink is None
        and not record_chunk_size
        and all(
            (not s[1])
            and (not s[2])
            and (len(s) < 5 or s[4] is None)
            and not extract_field_paths(
                _sink_filename_template(s[3] if len(s) >= 4 else None, s[0]) or ""
            )
            for s in sinks
        )
    )
    out_ser_type = str(getattr(serializer_out, "config", {}).get("type", "json"))

    sentinel = object()
    q1: _queue.Queue = _queue.Queue(maxsize=2)
    q2: _queue.Queue = _queue.Queue(maxsize=2)
    abort_event = threading.Event()
    reader_error: list[BaseException] = []
    writer_error: list[BaseException] = []

    def _put_interruptible(q: _queue.Queue, item) -> bool:
        while not abort_event.is_set():
            try:
                q.put(item, timeout=0.05)
                return True
            except _queue.Full:
                continue
        return False

    def _put_sentinel_force(q: _queue.Queue) -> None:
        for _ in range(100):
            try:
                q.put(sentinel, timeout=0.05)
                return
            except _queue.Full:
                try:
                    q.get_nowait()
                except _queue.Empty:
                    pass

    def _reader_loop() -> None:
        source_iter = iter(_open_source_iter(source))
        try:
            for raw, meta in source_iter:
                if abort_event.is_set() or _stop_requested(stop_event, deadline):
                    break
                if not _put_interruptible(q1, (raw, meta)):
                    break
        except BaseException as exc:
            reader_error.append(exc)
            abort_event.set()
        finally:
            close = getattr(source_iter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            # A full queue on normal EOF is backpressure, not permission to
            # evict an admitted chunk. Only an aborted run may force closure.
            if not _put_interruptible(q1, sentinel):
                _put_sentinel_force(q1)

    def _writer_loop() -> None:
        try:
            while True:
                item = q2.get()
                if item is sentinel:
                    break
                kind = item[0]
                if kind == "serialized":
                    _, out_bytes, rec_in, rec_out, ser_type, meta, t_start = item
                    key = _source_unit_key(meta)
                    try:
                        written_counts = _write_preserialized_sinks(
                            executor,
                            out_bytes,
                            rec_out,
                            ser_type,
                            meta,
                            serializer_out,
                            sinks,
                            ctx,
                            on_error,
                            rate_limit_rps=rate_limit_rps,
                            parallel_sinks=parallel_sinks,
                            sink_cb_keys=sink_cb_keys,
                            stats=stats,
                            delivery=delivery,
                        )
                        records_written = max(written_counts) if written_counts else 0
                        if delivery is not None:
                            delivery.record_chunk(key, rec_in, records_written)
                        if records_written > 0:
                            ctx.inc_records_out(records_written)
                            RECORDS_OUT.labels(pipeline=ctx.pipeline_name).inc(records_written)
                            if stats is not None:
                                stats.increment(records_out=records_written)
                        else:
                            ctx.inc_records_skipped(rec_out)
                            RECORDS_SKIP.labels(pipeline=ctx.pipeline_name).inc(rec_out)
                            if stats is not None:
                                stats.increment(skipped=rec_out)
                        DURATION.labels(pipeline=ctx.pipeline_name).observe(
                            time.monotonic() - t_start
                        )
                    except TramError as exc:
                        if on_error == "abort" or isinstance(exc, _DLQDeliveryError):
                            raise
                        if on_error == "retry" and delivery is not None and delivery.has_loss():
                            raise
                        msg = f"Processing error: {exc}"
                        logger.error(
                            msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id}
                        )
                        ERRORS.labels(pipeline=ctx.pipeline_name).inc()
                        ctx.record_error(msg)
                        if stats is not None:
                            stats.increment(skipped=1, errors=[msg])
                elif kind == "records":
                    _, survivors, meta = item
                    executor._process_records(
                        survivors,
                        meta,
                        [],
                        serializer_out,
                        sinks,
                        ctx,
                        on_error,
                        rate_limit_rps,
                        dlq_sink,
                        parallel_sinks,
                        sink_cb_keys,
                        stats,
                        count_records_in=False,
                        delivery=delivery,
                        sink_pool=sink_pool,
                    )
                elif kind == "finalize_unit":
                    _, src_key, src_meta, unit, finalize_src = item
                    executor._finalize_batch_source_unit(
                        sinks,
                        source,
                        delivery,
                        src_key,
                        src_meta,
                        unit,
                        ctx,
                        on_error,
                        finalize_source=finalize_src,
                        checkpointer=checkpointer,
                    )
                elif kind == "finalize_unit_error":
                    _, src_meta = item
                    executor._finalize_source_for_sinks(sinks, src_meta, success=False, ctx=ctx)
                    source.finalize(src_meta, success=False)
        except BaseException as exc:
            writer_error.append(exc)
            abort_event.set()
            # Stage 2 might have checked writer_error immediately before
            # blocking on an empty q1. Wake that consumer without evicting
            # admitted input; a full q1 already has a wakeup available.
            try:
                q1.put_nowait(sentinel)
            except _queue.Full:
                pass

    reader_thread = threading.Thread(
        target=_reader_loop, name=f"tram-reader-{config.name}", daemon=True
    )
    writer_thread = threading.Thread(
        target=_writer_loop, name=f"tram-writer-{config.name}", daemon=True
    )
    reader_thread.start()
    writer_thread.start()

    def _enqueue_writer_close_item(item) -> bool:
        # Even during normal EOF the writer can fail with its queue full.
        # Drain accepted work in FIFO order, but never wait on a dead consumer.
        while not writer_error and writer_thread.is_alive():
            try:
                q2.put(item, timeout=0.05)
                return True
            except _queue.Full:
                continue
        return False

    current_source_key: tuple[str, str] | None = None
    current_source_meta: dict | None = None
    current_unit = None
    stopped_early = False
    drain_stopped = False
    sentinel_sent = False

    try:
        while True:
            if writer_error:
                raise writer_error[0]
            item = q1.get()
            if item is sentinel:
                break
            if _stop_requested(stop_event, deadline):
                drain_stopped = True
                abort_event.set()
                break

            raw, meta = item
            meta = _augment_chunk_meta(meta, ctx)
            source_key = _batch_source_unit_key(meta)
            if source_key is not None:
                if meta.get("source_path") or meta.get("source_filename"):
                    meta["enable_safe_finalize"] = True
                if current_source_key is not None and source_key != current_source_key:
                    if not _put_interruptible(
                        q2,
                        (
                            "finalize_unit",
                            current_source_key,
                            current_source_meta,
                            current_unit,
                            True,
                        ),
                    ):
                        break
                    current_source_key = None
                    current_source_meta = None
                    current_unit = None
                if current_source_key is None:
                    current_source_key = source_key
                    if delivery is not None:
                        current_unit = delivery.register_unit(source_key, dict(meta))
                current_source_meta = dict(meta)

            key = _source_unit_key(meta)
            is_decoded_batch = isinstance(raw, DecodedBatch)
            t_start = time.monotonic()

            # Try columnar fast lane on Stage 2 (produces pre-serialized bytes for Stage 3).
            if columnar_lane and not is_decoded_batch and not record_chunk_size:
                from tram.pipeline.columnar_lane import transform_chunk_columnar

                col_res = transform_chunk_columnar(raw, serializer_in, transforms, serializer_out)
                if col_res is not None:
                    out_bytes, rec_in, rec_out, col_ser_type = col_res
                    raw_size = len(raw)
                    ctx.inc_bytes_in(raw_size)
                    if stats is not None:
                        stats.increment(bytes_in=raw_size)
                    if rec_in > 0:
                        ctx.inc_records_in(rec_in)
                        RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(rec_in)
                        if stats is not None:
                            stats.increment(records_in=rec_in)
                    if rec_out > 0:
                        if not _put_interruptible(
                            q2,
                            (
                                "serialized",
                                out_bytes,
                                rec_in,
                                rec_out,
                                col_ser_type,
                                meta,
                                t_start,
                            ),
                        ):
                            break
                    elif delivery is not None and rec_in > 0:
                        delivery.record_chunk(key, rec_in, 0)
                    if batch_size and ctx.records_in >= batch_size:
                        stopped_early = True
                        abort_event.set()
                        break
                    continue

            # Standard Stage 2: parse + global transforms (single-threaded on main thread)
            try:
                raw_size = _payload_size_bytes(raw)
                ctx.inc_bytes_in(raw_size)
                if stats is not None:
                    stats.increment(bytes_in=raw_size)

                if record_chunk_size:
                    if is_decoded_batch:
                        batches = (
                            raw.records[i : i + record_chunk_size]
                            for i in range(0, len(raw.records), record_chunk_size)
                        )
                    else:
                        batches = serializer_in.parse_chunks(raw, record_chunk_size)
                    for rec_batch in batches:
                        remaining = (
                            (batch_size - ctx.records_in) if batch_size is not None else None
                        )
                        if remaining is not None and remaining <= 0:
                            stopped_early = True
                            abort_event.set()
                            break
                        if remaining is not None and len(rec_batch) > remaining:
                            rec_batch = rec_batch[:remaining]
                        if not rec_batch:
                            continue
                        ctx.inc_records_in(len(rec_batch))
                        RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(len(rec_batch))
                        if stats is not None:
                            stats.increment(records_in=len(rec_batch))
                        survivors = executor._apply_global_transforms(
                            rec_batch,
                            transforms,
                            meta,
                            ctx,
                            on_error,
                            dlq_sink=dlq_sink,
                            stats=stats,
                            delivery=delivery,
                        )
                        if survivors:
                            if not _put_interruptible(q2, ("records", survivors, meta)):
                                break
                        elif delivery is not None:
                            delivery.record_chunk(key, len(rec_batch), 0)
                else:
                    if is_decoded_batch:
                        records = raw.records
                    else:
                        try:
                            records = serializer_in.parse(raw)
                        except Exception as exc:
                            dlq_ok = True
                            if dlq_sink is not None:
                                dlq_ok = _write_dlq_envelope(
                                    dlq_sink,
                                    ctx,
                                    stage="parse",
                                    error=str(exc),
                                    record=None,
                                    raw=raw,
                                    delivery=delivery,
                                )
                                ctx.record_dlq()
                                DLQ_RECORDS.labels(pipeline=ctx.pipeline_name).inc()
                            if delivery is not None:
                                if dlq_sink is not None:
                                    delivery.record_loss(
                                        key,
                                        dlq_succeeded=int(dlq_ok),
                                        dlq_failed=int(not dlq_ok),
                                    )
                                else:
                                    delivery.record_loss(key, records_failed=1)
                            if (
                                not dlq_ok
                                and on_error in ("dlq", "retry")
                                and delivery is not None
                            ):
                                raise _DLQDeliveryError(
                                    f"DLQ delivery failed for unparseable chunk: {exc}"
                                ) from exc
                            if stats is not None:
                                stats.increment(
                                    dlq=1 if dlq_sink is not None else 0,
                                    errors=[f"Parse error: {exc}"],
                                )
                            raise TramError(f"Parse error: {exc}") from exc

                    rec_in = len(records)
                    if rec_in > 0:
                        ctx.inc_records_in(rec_in)
                        RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(rec_in)
                        if stats is not None:
                            stats.increment(records_in=rec_in)

                    survivors = executor._apply_global_transforms(
                        records,
                        transforms,
                        meta,
                        ctx,
                        on_error,
                        dlq_sink=dlq_sink,
                        stats=stats,
                        delivery=delivery,
                    )
                    if survivors:
                        if can_preserialize:
                            out_bytes = serializer_out.serialize(survivors)
                            if not _put_interruptible(
                                q2,
                                (
                                    "serialized",
                                    out_bytes,
                                    rec_in,
                                    len(survivors),
                                    out_ser_type,
                                    meta,
                                    t_start,
                                ),
                            ):
                                break
                        else:
                            if not _put_interruptible(q2, ("records", survivors, meta)):
                                break
                    elif delivery is not None and rec_in > 0:
                        delivery.record_chunk(key, rec_in, 0)

            except TramError as exc:
                if on_error == "abort" or isinstance(exc, _DLQDeliveryError):
                    raise
                if on_error == "retry" and delivery is not None and delivery.has_loss():
                    raise
                msg = f"Processing error: {exc}"
                logger.error(
                    msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id}
                )
                ERRORS.labels(pipeline=ctx.pipeline_name).inc()
                ctx.record_error(msg)
                if stats is not None:
                    stats.increment(skipped=1, errors=[msg])

            if source_key is not None and _broker_meta_unit_key(meta) is not None:
                if not _put_interruptible(
                    q2,
                    ("finalize_unit", source_key, meta, current_unit, True),
                ):
                    break
                current_source_key = None
                current_source_meta = None
                current_unit = None

            if batch_size and ctx.records_in >= batch_size:
                stopped_early = True
                abort_event.set()
                break

        if reader_error:
            raise reader_error[0]
        if writer_error:
            raise writer_error[0]

        if current_source_meta is not None:
            final_item = (
                "finalize_unit",
                current_source_key,
                current_source_meta,
                current_unit,
                not stopped_early or drain_stopped,
            )
            _enqueue_writer_close_item(final_item)
        sentinel_sent = _enqueue_writer_close_item(sentinel)
        writer_thread.join()
        if writer_error:
            raise writer_error[0]

    except BaseException:
        abort_event.set()
        if current_source_meta is not None and not writer_error:
            try:
                executor._finalize_source_for_sinks(
                    sinks, current_source_meta, success=False, ctx=ctx
                )
                source.finalize(current_source_meta, success=False)
            except Exception:
                pass
        raise
    finally:
        abort_event.set()
        # Drain q1 so ReaderThread can never block on q1.put()
        while True:
            try:
                q1.get_nowait()
            except _queue.Empty:
                break
        if not sentinel_sent and writer_thread.is_alive():
            _put_sentinel_force(q2)
        if writer_error and reader_thread.is_alive():
            # The reader can also be in source I/O, outside either queue.
            # Do not use close() as an interrupt, or mask the writer failure.
            stop_reader = getattr(source, "stop", None)
            if callable(stop_reader):
                try:
                    stop_reader()
                except Exception:
                    logger.debug("Source stop after writer failure failed", exc_info=True)
        reader_thread.join(timeout=5.0)
        writer_thread.join(timeout=5.0)
