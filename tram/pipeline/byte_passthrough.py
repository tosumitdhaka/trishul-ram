"""Generalized same-serializer byte passthrough (v1.10.0 Wave 1).

When a batch pipeline copies data between compatible serializers with no
transforms, no DLQ, no ``record_chunk_size``, and only local file sinks without
conditions/overrides/record-field filename templates, this module avoids
redundant record-dict serialization:

- **Zero-parse passthrough** (``csv``, ``bytes``, ``parquet``): skips both
  record decoding and re-serialization. For CSV, validates UTF-8 and absence of
  quotes/NULs/blank lines, counts rows via ``raw.count(b"\\n")``, and falls back
  to the normal dictionary path otherwise. For Parquet, reads only footer
  metadata via ``pq.read_metadata(io.BytesIO(raw)).num_rows``.
- **Validate-only passthrough** (``json`` arrays with ``indent is None``,
  ``ndjson``): calls ``serializer_in.parse(raw)`` for 100% parse-error parity
  and exact record counts, then writes ``raw`` directly without calling
  ``serializer_out.serialize(records)``.

Safety, delivery accounting, retry, circuit-breaker, and error semantics mirror
``tram.pipeline.protobuf_passthrough``.
"""

from __future__ import annotations

import io
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from tram.connectors.file_sink_common import extract_field_paths
from tram.core.exceptions import TramError
from tram.pipeline.executor import _source_unit_key
from tram.serializers.bytes_serializer import BytesSerializer
from tram.serializers.csv_serializer import CsvSerializer
from tram.serializers.json_serializer import JsonSerializer
from tram.serializers.ndjson_serializer import NdjsonSerializer
from tram.serializers.parquet_serializer import ParquetSerializer

if TYPE_CHECKING:
    from tram.models.pipeline import PipelineConfig

logger = logging.getLogger(__name__)

_ELIGIBLE_SINK_TYPES = frozenset({"local"})
_FILE_TEMPLATE_ATTRS = ("filename_template", "key_template", "blob_template")
_SUPPORTED_SERIALIZER_TYPES = frozenset({"csv", "bytes", "parquet", "json", "ndjson"})

_PASSTHROUGH_SERIALIZER_TYPES: dict[type, str] = {
    CsvSerializer: "csv",
    BytesSerializer: "bytes",
    ParquetSerializer: "parquet",
    JsonSerializer: "json",
    NdjsonSerializer: "ndjson",
}


def byte_passthrough_eligible(
    config: PipelineConfig, *, record_chunk_size: int | None = None
) -> bool:
    """Return True when *config* is eligible for generalized byte passthrough."""
    if record_chunk_size:
        return False
    if config.transforms:
        return False
    if config.dlq is not None:
        return False
    if not config.sinks:
        return False

    ser_in = config.serializer_in
    ser_out = config.serializer_out
    in_type = ser_in.type
    if in_type not in _SUPPORTED_SERIALIZER_TYPES:
        return False

    if ser_out is None:
        # Runtime default for serializer_out is JsonSerializerConfig(type="json").
        if in_type != "json":
            return False
        out_indent = None
    else:
        if ser_out.type != in_type:
            return False
        if in_type == "csv":
            if (
                ser_in.delimiter != ser_out.delimiter
                or ser_in.has_header != ser_out.has_header
                or ser_in.quotechar != ser_out.quotechar
            ):
                return False
        elif in_type == "bytes":
            if ser_in.encoding != ser_out.encoding or ser_in.encoding not in ("base64", "hex"):
                return False
        elif in_type == "parquet":
            if ser_in.compression != ser_out.compression:
                return False
        elif in_type == "json":
            out_indent = ser_out.indent
        elif in_type == "ndjson":
            if ser_in.newline != ser_out.newline:
                return False

    if in_type == "json" and out_indent is not None:
        return False

    for sink in config.sinks:
        if sink.type not in _ELIGIBLE_SINK_TYPES:
            return False
        if getattr(sink, "transforms", None):
            return False
        if getattr(sink, "condition", None):
            return False
        if getattr(sink, "serializer_out", None) is not None:
            return False
        for attr in _FILE_TEMPLATE_ATTRS:
            template = getattr(sink, attr, None)
            if isinstance(template, str) and extract_field_paths(template):
                return False

    return True


def _unpack_sink(sink_tuple: tuple):
    """Accept the executor's 3/4/5-tuple sink entry shapes."""
    if len(sink_tuple) == 5:
        sink_instance, condition, sink_transforms, sink_cfg, per_sink_ser = sink_tuple
    elif len(sink_tuple) == 4:
        sink_instance, condition, sink_transforms, sink_cfg = sink_tuple
        per_sink_ser = None
    else:
        sink_instance, condition, sink_transforms = sink_tuple
        sink_cfg = None
        per_sink_ser = None
    return sink_instance, condition, sink_transforms, sink_cfg, per_sink_ser


def _write_sinks(
    executor,
    payload: bytes,
    record_count: int,
    serializer_type: str,
    meta: dict,
    serializer_out,
    sinks: list[tuple],
    ctx,
    on_error: str,
    *,
    rate_limit_rps: float | None,
    parallel_sinks: bool,
    sink_cb_keys: list[str] | None,
    stats,
    delivery=None,
) -> list[int]:
    """Write *payload* directly through every sink with full executor accounting."""
    key = _source_unit_key(meta)

    def _write_one_sink(sink_tuple, sink_index) -> int:
        sink_instance, _condition, _sink_transforms, sink_cfg, _per_sink_ser = _unpack_sink(
            sink_tuple
        )
        disposition_key = (
            sink_cfg.type if sink_cfg is not None else type(sink_instance).__name__
        )

        if rate_limit_rps is not None:
            executor._rate_limit(rate_limit_rps)

        cb_threshold = (
            getattr(sink_cfg, "circuit_breaker_threshold", 0)
            if sink_cfg is not None
            else 0
        )
        sink_key = (
            sink_cb_keys[sink_index]
            if sink_cb_keys and sink_index < len(sink_cb_keys)
            else f"__dynamic:{sink_index}"
        )
        if cb_threshold > 0:
            with executor._cb_lock:
                failures, open_until = executor._cb_state.get(sink_key, (0, 0.0))
            if open_until > time.monotonic():
                logger.warning(
                    "Circuit breaker open — skipping sink",
                    extra={"pipeline": ctx.pipeline_name},
                )
                ctx.note_skip("Circuit breaker open")
                if delivery is not None:
                    delivery.record_loss(key, records_failed=record_count)
                if stats is not None:
                    stats.increment(errors=["Circuit breaker open"])
                return 0

        retry_count = (
            getattr(sink_cfg, "retry_count", 0) if sink_cfg is not None else 0
        )
        retry_delay = (
            getattr(sink_cfg, "retry_delay_seconds", 1.0)
            if sink_cfg is not None
            else 1.0
        )

        sink_meta = dict(meta)
        sink_meta["serializer_type"] = serializer_type
        sink_meta["serializer_config"] = dict(getattr(serializer_out, "config", {}) or {})
        sink_meta["output_record_count"] = record_count

        last_exc = None
        for attempt in range(retry_count + 1):
            try:
                sink_instance.write(payload, sink_meta)
                serialized_size = len(payload)
                ctx.inc_bytes_out(serialized_size)
                if stats is not None:
                    stats.increment(bytes_out=serialized_size)
                if cb_threshold > 0:
                    with executor._cb_lock:
                        executor._cb_state[sink_key] = (0, 0.0)
                if delivery is not None:
                    delivery.record_sink(disposition_key, delivered=record_count)
                return record_count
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

        if cb_threshold > 0:
            with executor._cb_lock:
                failures, _ = executor._cb_state.get(sink_key, (0, 0.0))
                failures += 1
                if failures >= cb_threshold:
                    cb_window = float(
                        getattr(sink_cfg, "circuit_breaker_window_seconds", 60.0)
                        or 60.0
                    )
                    open_until = time.monotonic() + cb_window
                    logger.warning(
                        "Circuit breaker tripped — disabling sink for %gs",
                        cb_window,
                        extra={
                            "pipeline": ctx.pipeline_name,
                            "failures": failures,
                            "window_seconds": cb_window,
                        },
                    )
                else:
                    open_until = 0.0
                executor._cb_state[sink_key] = (failures, open_until)

        if delivery is not None:
            delivery.record_loss(key, records_failed=record_count)
            delivery.record_sink(disposition_key, failed=record_count)
        if on_error in ("abort", "retry"):
            raise TramError(f"Sink write error: {last_exc}") from last_exc
        ctx.note_skip(str(last_exc))
        if stats is not None:
            stats.increment(errors=[str(last_exc)])
        return 0

    if parallel_sinks and len(sinks) > 1:
        with ThreadPoolExecutor(max_workers=len(sinks)) as pool:
            futures = [
                pool.submit(_write_one_sink, s, i) for i, s in enumerate(sinks)
            ]
            written_counts = []
            for future in futures:
                try:
                    written_counts.append(future.result())
                except TramError:
                    raise
                except Exception as exc:
                    raise TramError(f"Sink write error: {exc}") from exc
            return written_counts
    return [_write_one_sink(s, i) for i, s in enumerate(sinks)]


def try_process_chunk(
    executor,
    raw: bytes,
    meta: dict,
    serializer_in,
    serializer_out,
    sinks: list[tuple],
    ctx,
    on_error: str,
    *,
    rate_limit_rps: float | None = None,
    parallel_sinks: bool = False,
    sink_cb_keys: list[str] | None = None,
    stats=None,
    delivery=None,
) -> bool | None:
    """Attempt to process one ``(raw, meta)`` chunk via byte passthrough.

    Returns ``None`` (without mutating *ctx*, *stats*, or *delivery*) when the
    chunk is not eligible for byte passthrough and should fall back to the
    normal dictionary path. Otherwise returns ``True`` on success or ``False``
    on handled error (mirroring ``PipelineExecutor._process_chunk``).
    """
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if type(serializer_in) is not type(serializer_out):
        return None
    serializer_type = _PASSTHROUGH_SERIALIZER_TYPES.get(type(serializer_in))
    if serializer_type is None:
        return None

    # Pre-flight eligibility checks that must happen BEFORE mutating ctx/stats
    # so any fallback to the normal dictionary path is completely clean.
    if serializer_type == "csv":
        quote_bytes = serializer_in.quotechar.encode("utf-8")
        if b'"' in raw or quote_bytes in raw or b"\x00" in raw:
            return None
        if raw.startswith((b"\n", b"\r\n")) or b"\n\n" in raw or b"\n\r\n" in raw:
            return None
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif serializer_type == "bytes":
        if serializer_in.encoding != serializer_out.encoding or serializer_in.encoding not in (
            "base64",
            "hex",
        ):
            return None
    elif serializer_type == "json":
        if getattr(serializer_out, "indent", None) is not None:
            return None
        if not raw.lstrip().startswith(b"["):
            return None
        if getattr(serializer_out, "ensure_ascii", True) and not raw.isascii():
            return None
    elif serializer_type == "ndjson":
        if serializer_in.newline != serializer_out.newline:
            return None
        if getattr(serializer_out, "ensure_ascii", True) and not raw.isascii():
            return None

    from tram.metrics.registry import DURATION, ERRORS, RECORDS_IN, RECORDS_OUT, RECORDS_SKIP

    t_start = time.monotonic()
    raw_bytes = bytes(raw) if isinstance(raw, bytearray) else raw
    raw_size = len(raw_bytes)
    ctx.inc_bytes_in(raw_size)
    if stats is not None:
        stats.increment(bytes_in=raw_size)

    try:
        if serializer_type == "csv":
            if not raw_bytes:
                record_count = 0
            else:
                n_lines = raw_bytes.count(b"\n") + (0 if raw_bytes.endswith(b"\n") else 1)
                record_count = max(0, n_lines - 1) if serializer_in.has_header else n_lines
        elif serializer_type == "bytes":
            record_count = 1
        elif serializer_type == "parquet":
            try:
                from pyarrow import parquet as pq

                record_count = pq.read_metadata(io.BytesIO(raw_bytes)).num_rows
            except Exception as exc:
                if delivery is not None:
                    delivery.record_loss(_source_unit_key(meta), records_failed=1)
                if stats is not None:
                    stats.increment(errors=[f"Parse error: Parquet parse error: {exc}"])
                raise TramError(f"Parse error: Parquet parse error: {exc}") from exc
        else:
            # Validate-only passthrough for json arrays and ndjson.
            try:
                records = serializer_in.parse(raw_bytes)
            except Exception as exc:
                if delivery is not None:
                    delivery.record_loss(_source_unit_key(meta), records_failed=1)
                if stats is not None:
                    stats.increment(errors=[f"Parse error: {exc}"])
                raise TramError(f"Parse error: {exc}") from exc
            record_count = len(records)

        if record_count == 0:
            DURATION.labels(pipeline=ctx.pipeline_name).observe(
                time.monotonic() - t_start
            )
            return True

        ctx.inc_records_in(record_count)
        RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(record_count)
        if stats is not None:
            stats.increment(records_in=record_count)

        written_counts = _write_sinks(
            executor,
            raw_bytes,
            record_count,
            serializer_type,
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
            delivery.record_chunk(_source_unit_key(meta), record_count, records_written)
        if records_written > 0:
            ctx.inc_records_out(records_written)
            RECORDS_OUT.labels(pipeline=ctx.pipeline_name).inc(records_written)
            if stats is not None:
                stats.increment(records_out=records_written)
        else:
            ctx.inc_records_skipped(record_count)
            RECORDS_SKIP.labels(pipeline=ctx.pipeline_name).inc(record_count)
            if stats is not None:
                stats.increment(skipped=record_count)
            msg = (
                "Records skipped — no sink wrote successfully "
                "(every sink failed/circuit-open)"
            )
            ctx.note_skip(msg)
            logger.warning(
                msg,
                extra={
                    "pipeline": ctx.pipeline_name,
                    "run_id": ctx.run_id,
                    "skipped": record_count,
                },
            )

        DURATION.labels(pipeline=ctx.pipeline_name).observe(
            time.monotonic() - t_start
        )
        return True

    except TramError as exc:
        msg = f"Processing error: {exc}"
        logger.error(msg, extra={"pipeline": ctx.pipeline_name, "run_id": ctx.run_id})
        ERRORS.labels(pipeline=ctx.pipeline_name).inc()
        if on_error == "abort":
            raise
        if on_error == "retry" and delivery is not None and delivery.has_loss():
            raise
        ctx.record_error(msg)
        if stats is not None:
            stats.increment(skipped=1, errors=[msg])
        return False
