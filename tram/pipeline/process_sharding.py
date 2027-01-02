"""Multi-process sharded batch execution (v1.10.3 Wave 4).

Distributes CPU-bound ``serializer_in -> compiled/fused transforms ->
serializer_out`` work across ``ProcessPoolExecutor(max_workers=process_workers)``
using ``forkserver`` on Linux (when available) or ``spawn`` elsewhere.

Supports two sharding modes:
1. **Multi-chunk / multi-file sharding**: when a source yields 2+ chunks (e.g.
   multiple files from ``LocalSource``), each chunk is processed in a worker
   process and the coordinator writes serialized outputs to sinks in strict
   original chunk order.
2. **Byte-range sharding**: when a source yields a single large ``ndjson`` or
   ``csv`` payload and all configured transforms are row-independent, the raw
   bytes are sliced along newline boundaries into ``process_workers`` shards,
   processed in parallel across worker processes, and reassembled in strict
   order with exact byte/record parity.
"""

from __future__ import annotations

import io
import json
import logging
import multiprocessing
import sys
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from typing import TYPE_CHECKING, Any

from tram.connectors.file_sink_common import extract_field_paths
from tram.core.exceptions import TramError
from tram.pipeline.byte_passthrough import _write_sinks
from tram.pipeline.executor import (
    _augment_chunk_meta,
    _batch_source_unit_key,
    _open_source_iter,
    _source_unit_key,
    _stop_requested,
)

if TYPE_CHECKING:
    from tram.models.pipeline import PipelineConfig

logger = logging.getLogger(__name__)

_FILE_TEMPLATE_ATTRS = ("filename_template", "key_template", "blob_template")
_ROW_DEPENDENT_TRANSFORMS = frozenset(
    {
        "counter_delta",
        "window_aggregate",
        "deduplicate",
        "sort",
        "aggregate",
        "limit",
        "inject_meta",
    }
)
_BYTE_RANGE_IN_TYPES = frozenset({"ndjson", "csv"})
_BYTE_RANGE_OUT_TYPES = frozenset({"ndjson", "csv", "json"})
# Minimum payload size before byte-range sharding a single chunk pays off.
MIN_BYTE_RANGE_SHARD_BYTES = 4096

# Per-worker-process cache of instantiated serializers and fused transforms so
# repeated shards in the same worker avoid re-compiling AST transforms.
_WORKER_CACHE: dict[str, tuple[Any, list[Any], Any]] = {}


def _get_mp_context():
    """Return ``forkserver`` context on Linux when available, else ``spawn``."""
    methods = multiprocessing.get_all_start_methods()
    if sys.platform.startswith("linux") and "forkserver" in methods:
        ctx = multiprocessing.get_context("forkserver")
        try:
            ctx.set_forkserver_preload(
                [
                    "tram.pipeline.process_sharding",
                    "tram.serializers",
                    "tram.transforms",
                ]
            )
        except Exception:
            pass
        return ctx
    return multiprocessing.get_context("spawn")


def _worker_init() -> None:
    """Register built-in serializers and transforms once per worker process."""
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401


def _get_worker_components(
    cache_key: str,
    serializer_in_cfg: dict,
    transforms_cfg: list[dict],
    serializer_out_cfg: dict,
) -> tuple[Any, list[Any], Any]:
    cached = _WORKER_CACHE.get(cache_key)
    if cached is not None:
        return cached

    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.pipeline.transform_fusion import fuse_transforms
    from tram.registry.registry import get_serializer, get_transform

    ser_in_cls = get_serializer(serializer_in_cfg["type"])
    ser_in = ser_in_cls(serializer_in_cfg)

    ser_out_cls = get_serializer(serializer_out_cfg["type"])
    ser_out = ser_out_cls(serializer_out_cfg)

    raw_transforms = []
    for t_cfg in transforms_cfg:
        t_cls = get_transform(t_cfg["type"])
        raw_transforms.append(t_cls(t_cfg))
    fused = fuse_transforms(raw_transforms)

    entry = (ser_in, fused, ser_out)
    _WORKER_CACHE[cache_key] = entry
    return entry


def _apply_worker_transforms(
    records: list[dict],
    transforms: list[Any],
    meta: dict,
    on_error: str,
) -> tuple[list[dict], list[str]]:
    """Run compiled/fused transforms inside a worker process."""
    errors: list[str] = []
    current = records
    for t in transforms:
        if not current:
            break
        set_meta = getattr(t, "set_runtime_meta", None)
        if callable(set_meta):
            set_meta(meta)
        try:
            current = t.apply(current)
        except Exception:
            if on_error in ("abort", "retry"):
                raise
            # Per-record fallback matching PipelineExecutor._apply_global_transforms
            originals = getattr(t, "originals", None)
            stages = list(originals) if originals is not None else [t]
            survivors: list[dict] = []
            for rec in current:
                rec_list = [rec]
                failed = False
                for st in stages:
                    set_st_meta = getattr(st, "set_runtime_meta", None)
                    if callable(set_st_meta):
                        set_st_meta(meta)
                    try:
                        rec_list = st.apply(rec_list)
                        if not rec_list:
                            break
                    except Exception as rec_exc:
                        errors.append(str(rec_exc))
                        failed = True
                        break
                if not failed and rec_list:
                    survivors.extend(rec_list)
            current = survivors
    return current, errors


def _process_shard_worker(task: dict) -> dict:
    """Top-level picklable worker executing parse -> transforms -> serialize."""
    cache_key: str = task["cache_key"]
    serializer_in_cfg: dict = task["serializer_in_cfg"]
    transforms_cfg: list[dict] = task["transforms_cfg"]
    serializer_out_cfg: dict = task["serializer_out_cfg"]
    meta: dict = task["meta"]
    on_error: str = task["on_error"]
    file_path: str | None = task.get("file_path")
    if file_path is not None:
        with open(file_path, "rb") as _fh:
            raw_bytes = _fh.read()
    else:
        raw_bytes = task["raw_bytes"]
    csv_header: bytes | None = task.get("csv_header")
    try_columnar: bool = bool(task.get("try_columnar", False))
    columnar_only: bool = bool(task.get("columnar_only", False))
    if columnar_only and not _pure_columnar_csv_registry(
        serializer_in_cfg, transforms_cfg, serializer_out_cfg
    ):
        return {"used_columnar": False}

    bytes_in = len(raw_bytes)
    parse_input = (csv_header + raw_bytes) if csv_header else raw_bytes

    try:
        ser_in, transforms, ser_out = _get_worker_components(
            cache_key, serializer_in_cfg, transforms_cfg, serializer_out_cfg
        )
    except Exception as exc:
        return {
            "ok": False,
            "stage": "init",
            "error": str(exc),
            "bytes_in": bytes_in,
            "records_in": 0,
            "records_out": 0,
            "bytes_out": 0,
            "output_bytes": b"",
            "errors": [],
        }

    # Optional columnar fast lane inside worker when eligible (e.g. multi-file CSV/Parquet).
    if try_columnar:
        from tram.pipeline.columnar_lane import transform_chunk_columnar

        col_res = transform_chunk_columnar(parse_input, ser_in, transforms, ser_out)
        if col_res is not None:
            out_bytes, records_in, records_out, _out_ser_type = col_res
            return {
                "ok": True,
                "output_bytes": out_bytes,
                "records_in": records_in,
                "records_out": records_out,
                "bytes_in": bytes_in,
                "bytes_out": len(out_bytes),
                "errors": [],
                "used_columnar": True,
            }

    if columnar_only:
        # Speculation on one source unit is Arrow-only: never invoke the row
        # path in a child process that may later be discarded by the coordinator.
        return {"used_columnar": False}

    try:
        records = ser_in.parse(parse_input)
    except Exception as exc:
        return {
            "ok": False,
            "stage": "parse",
            "error": f"Parse error: {exc}",
            "bytes_in": bytes_in,
            "records_in": 0,
            "records_out": 0,
            "bytes_out": 0,
            "output_bytes": b"",
            "errors": [],
        }

    records_in = len(records)
    try:
        survivors, errors = _apply_worker_transforms(records, transforms, meta, on_error)
    except Exception as exc:
        return {
            "ok": False,
            "stage": "transform",
            "error": f"Transform error: {exc}",
            "bytes_in": bytes_in,
            "records_in": records_in,
            "records_out": 0,
            "bytes_out": 0,
            "output_bytes": b"",
            "errors": [],
        }

    records_out = len(survivors)
    if records_out == 0:
        out_bytes = b""
    else:
        try:
            out_bytes = ser_out.serialize(survivors)
        except Exception as exc:
            return {
                "ok": False,
                "stage": "serialize",
                "error": f"Serialize error: {exc}",
                "bytes_in": bytes_in,
                "records_in": records_in,
                "records_out": 0,
                "bytes_out": 0,
                "output_bytes": b"",
                "errors": errors,
            }

    return {
        "ok": True,
        "output_bytes": out_bytes,
        "records_in": records_in,
        "records_out": records_out,
        "bytes_in": bytes_in,
        "bytes_out": len(out_bytes),
        "errors": errors,
    }


def split_newline_shards(
    raw: bytes, n_shards: int, *, has_header: bool = False
) -> tuple[bytes | None, list[bytes]]:
    """Split *raw* into up to *n_shards* newline-aligned non-empty slices.

    When *has_header* is True (CSV with header), extracts the header line
    (including trailing ``\\n``) and returns ``(header_bytes, data_slices)`` so
    shard 0 can receive ``header_bytes + data_slices[0]`` and shards ``1..k-1``
    each receive ``header_bytes + data_slices[i]``.
    """
    if n_shards <= 1 or not raw:
        return None, [raw] if raw else []

    header: bytes | None = None
    body_start = 0
    if has_header:
        nl = raw.find(b"\n")
        if nl == -1:
            return raw, []
        header = raw[: nl + 1]
        body_start = nl + 1
        if body_start >= len(raw):
            return header, []

    total = len(raw)
    body_len = total - body_start
    if body_len <= 0:
        return header, []

    step = max(1, body_len // n_shards)
    slices: list[bytes] = []
    pos = body_start
    for i in range(n_shards):
        if pos >= total:
            break
        if i == n_shards - 1:
            end = total
        else:
            target = min(pos + step, total)
            nl = raw.find(b"\n", target)
            end = (nl + 1) if nl != -1 else total
        if end > pos:
            slices.append(raw[pos:end])
        pos = end

    return header, slices


def merge_shard_outputs(
    shard_outputs: list[bytes],
    serializer_out_type: str,
    *,
    ndjson_newline: str = "\n",
    csv_has_header: bool = False,
) -> bytes:
    """Reassemble ordered byte-range shard outputs into one serialized payload."""
    non_empty = [b for b in shard_outputs if b]
    if not non_empty:
        return b""
    if serializer_out_type == "ndjson":
        nl = ndjson_newline.encode("utf-8")
        parts = [b if b.endswith(nl) else (b + nl) for b in non_empty]
        return b"".join(parts)
    if serializer_out_type == "csv" and csv_has_header:
        # The first *surviving* shard, not necessarily shard zero, owns the
        # header. Eligibility established a common schema and single-line
        # output header before launching workers. Views avoid per-shard copies.
        csv_parts: list[bytes | memoryview] = [non_empty[0]]
        for payload in non_empty[1:]:
            end = payload.index(b"\n") + 1
            csv_parts.append(memoryview(payload)[end:])
        return b"".join(csv_parts)
    if serializer_out_type == "json":
        # Each shard serialized a JSON array `[...]`.
        inner_parts: list[bytes] = []
        for b in non_empty:
            stripped = b.strip()
            if stripped.startswith(b"[") and stripped.endswith(b"]"):
                inner = stripped[1:-1].strip()
                if inner:
                    inner_parts.append(inner)
        if not inner_parts:
            return b"[]"
        return b"[" + b",".join(inner_parts) + b"]"
    return b"".join(non_empty)


def process_sharding_eligible(
    config: PipelineConfig,
    *,
    passthrough: bool = False,
    byte_passthrough: bool = False,
) -> bool:
    """Return True when *config* can use multi-process sharded execution."""
    if getattr(config, "process_workers", 1) <= 1:
        return False
    if passthrough or byte_passthrough:
        return False
    if config.dlq is not None:
        return False
    if getattr(config, "record_chunk_size", None):
        return False
    if getattr(config, "batch_size", None) is not None:
        return False
    if not config.sinks:
        return False

    # Reject if any sink requires per-sink conditions, transforms, serializer
    # overrides, or record-field filename templates (those need record dicts).
    for sink in config.sinks:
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


def _can_byte_range_shard(
    config: PipelineConfig, raw: bytes, *, columnar_lane: bool = False
) -> bool:
    """Return True when a single chunk can be byte-range sharded safely."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < MIN_BYTE_RANGE_SHARD_BYTES:
        return False
    in_type = config.serializer_in.type
    out_type = config.serializer_out.type if config.serializer_out is not None else "json"
    if in_type not in _BYTE_RANGE_IN_TYPES or out_type not in _BYTE_RANGE_OUT_TYPES:
        return False
    if in_type == "csv":
        # The splitter operates on physical LFs, not logical CSV records. A
        # quote anywhere can introduce an embedded LF, including in the header.
        # CsvSerializer has no escapechar option. Use its real dialect intact
        # on the unsplit path instead of guessing quote/escape state here.
        quote = config.serializer_in.quotechar
        delim = config.serializer_in.delimiter
        if len(quote) != 1 or len(delim) != 1 or quote in "\r\n" or delim in "\r\n":
            return False
        try:
            quote_bytes = quote.encode("utf-8")
            delim.encode("utf-8")
        except UnicodeEncodeError:
            return False  # Let the intact serializer handle invalid dialects.
        if quote_bytes in raw:
            return False
        # Each headerless slice is independently decoded with utf-8-sig.
        if not config.serializer_in.has_header and b"\xef\xbb\xbf" in raw:
            return False
        if columnar_lane and not _rectangular_nonblank_csv(raw, delim):
            return False
    if out_type == "csv" and not _common_csv_schema(config, raw):
        return False
    if out_type == "json" and config.serializer_out is not None:
        if getattr(config.serializer_out, "indent", None) is not None:
            return False
    for t in config.transforms:
        if t.type in _ROW_DEPENDENT_TRANSFORMS:
            return False
    return True


def _columnar_csv_builtin_classes():
    from tram.serializers.csv_serializer import CsvSerializer
    from tram.transforms.cast import CastTransform
    from tram.transforms.drop import DropTransform
    from tram.transforms.filter_rows import FilterRowsTransform
    from tram.transforms.project import ProjectTransform
    from tram.transforms.rename import RenameTransform

    return CsvSerializer, {
        "cast": CastTransform,
        "drop": DropTransform,
        "filter": FilterRowsTransform,
        "project": ProjectTransform,
        "rename": RenameTransform,
    }


def _pure_columnar_csv_components(serializer_in, serializer_out, transforms: list) -> bool:
    """Speculation/replay is safe only for the actual stateless built-ins."""
    from tram.pipeline.transform_fusion import FusedTransformStage

    csv_type, pure_types = _columnar_csv_builtin_classes()
    if type(serializer_in) is not csv_type or type(serializer_out) is not csv_type:
        return False
    return all(
        type(original) in pure_types.values()
        for transform in transforms
        for original in (
            transform.originals if type(transform) is FusedTransformStage else (transform,)
        )
    )


def _pure_columnar_csv_registry(ser_in_cfg: dict, transforms_cfg: list[dict], ser_out_cfg: dict) -> bool:
    """Verify actual worker registry classes before instantiating any plugin."""
    from tram.registry.registry import get_serializer, get_transform

    csv_type, pure_types = _columnar_csv_builtin_classes()
    try:
        return (
            get_serializer(ser_in_cfg["type"]) is csv_type
            and get_serializer(ser_out_cfg["type"]) is csv_type
            and all(
                get_transform(t["type"]) is pure_types.get(t["type"])
                for t in transforms_cfg
            )
        )
    except TramError:
        return False


def _rectangular_nonblank_csv(raw: bytes, delimiter: str) -> bool:
    """Only split columnar CSV whose independent parses have a fixed shape.

    The intact Arrow reader can fall back to Python on a single ragged row.
    Its header-only shortcut can also drop an all-whitespace data slice, even
    though those records were retained when reading the original payload.
    Quotes were already excluded; require rectangular, nonblank physical
    records and ordinary LF/CRLF endings. No data decode or split-list copy.
    """
    delim = delimiter.encode("utf-8")
    lines = io.BytesIO(raw)
    header = lines.readline()
    if not header.strip() or b"\r" in header.rstrip(b"\r\n"):
        return False
    width = header.count(delim)
    return all(
        bool(line.strip()) and line.count(delim) == width
        and b"\r" not in line.rstrip(b"\r\n")
        for line in lines
    )


def _common_csv_schema(config: PipelineConfig, raw: bytes) -> bool:
    """Prove every surviving shard uses the same ordered CSV columns.

    CsvSerializer chooses keys from its first record (even without a header).
    A project declares an ordered output schema; filters preserve it. Plain
    headered, unquoted CSV is also fixed-schema unless a long row adds the
    special overflow key. All other inputs take the intact sequential path.
    """
    out = config.serializer_out
    if (
        len(out.delimiter) != 1 or len(out.quotechar) != 1
        or out.delimiter in "\r\n" or out.quotechar in "\r\n"
    ):
        return False
    for transform in reversed(config.transforms):
        if transform.type == "filter":
            continue
        return transform.type == "project" and all(
            "\n" not in name and "\r" not in name for name in transform.fields
        )
    if config.serializer_in.type != "csv" or not config.serializer_in.has_header:
        return False
    # Quotes were excluded in _can_byte_range_shard. Iterate physical lines
    # without a whole-payload split; short rows are padded by CsvSerializer.
    delimiter = config.serializer_in.delimiter.encode("utf-8")
    stream = io.BytesIO(raw)
    header = stream.readline()
    if not header.rstrip(b"\r\n") or b"\r" in header.rstrip(b"\r\n"):
        return False
    width = header.count(delimiter)
    return all(row.count(delimiter) <= width for row in stream)


def _picklable_meta(meta: dict) -> dict:
    """Keep only JSON/pickle-safe scalar metadata for worker IPC."""
    out: dict = {}
    for k, v in meta.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
    return out


def run_batch_chunks_multiprocess(
    executor,
    config: PipelineConfig,
    source,
    sinks: list[tuple],
    serializer_in,
    serializer_out,
    transforms: list,
    dlq_sink,
    ctx,
    *,
    sink_cb_keys: list[str] | None = None,
    stats=None,
    delivery=None,
    checkpointer=None,
    stop_event=None,
    deadline: float | None = None,
    sink_pool=None,
    columnar_lane: bool = False,
) -> bool:
    """Execute batch chunks across a ``ProcessPoolExecutor``.

    Returns ``True`` when handled by multi-process execution, or ``False`` when
    the batch is ineligible (e.g. a single small non-shardable chunk) and the
    caller should fall back to the standard sequential path.
    """
    from tram.metrics.registry import DURATION, ERRORS, RECORDS_IN, RECORDS_OUT, RECORDS_SKIP

    source_iter = iter(_open_source_iter(source))
    chunks: list[tuple[bytes, dict]] = []
    scan_complete = False
    try:
        for raw, meta in source_iter:
            if _stop_requested(stop_event, deadline):
                break
            if not isinstance(raw, (bytes, bytearray)):
                # Pre-decoded batches aren't raw bytes; fall back cleanly.
                return False
            chunks.append((bytes(raw) if isinstance(raw, bytearray) else raw, dict(meta)))
        else:
            scan_complete = True
    finally:
        close = getattr(source_iter, "close", None)
        if callable(close):
            close()

    if not chunks:
        return True

    process_workers = config.process_workers
    single_chunk_sharding = False
    csv_header: bytes | None = None
    byte_slices: list[bytes] = []

    if len(chunks) == 1:
        raw0 = chunks[0][0]
        if not _can_byte_range_shard(config, raw0, columnar_lane=columnar_lane) or (
            columnar_lane
            and not _pure_columnar_csv_components(serializer_in, serializer_out, transforms)
        ):
            # Replay the single buffered chunk through the normal sequential path.
            _replay_buffered_chunks(
                executor,
                chunks,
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
                delivery=delivery,
                checkpointer=checkpointer,
                sink_pool=sink_pool,
                columnar_lane=columnar_lane,
                scan_complete=scan_complete,
            )
            return True
        has_header = config.serializer_in.type == "csv" and getattr(
            config.serializer_in, "has_header", True
        )
        csv_header, byte_slices = split_newline_shards(
            raw0, process_workers, has_header=has_header
        )
        if len(byte_slices) < 2:
            _replay_buffered_chunks(
                executor,
                chunks,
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
                delivery=delivery,
                checkpointer=checkpointer,
                sink_pool=sink_pool,
                columnar_lane=columnar_lane,
                scan_complete=scan_complete,
            )
            return True
        single_chunk_sharding = True

    ser_in_cfg = config.serializer_in.model_dump()
    transforms_cfg = [t.model_dump() for t in config.transforms]
    ser_out_cfg = (
        config.serializer_out.model_dump()
        if config.serializer_out is not None
        else {"type": "json"}
    )
    out_ser_type = str(ser_out_cfg.get("type", "json"))
    cache_key = json.dumps(
        [ser_in_cfg, transforms_cfg, ser_out_cfg], sort_keys=True, default=str
    )

    on_error = config.on_error
    parallel_sinks = getattr(config, "parallel_sinks", False)
    rate_limit_rps = config.rate_limit_rps
    mp_ctx = _get_mp_context()

    if single_chunk_sharding:
        raw0, meta0 = chunks[0]
        aug_meta = _augment_chunk_meta(meta0, ctx)
        source_key = _batch_source_unit_key(aug_meta)
        unit = None
        if source_key is not None:
            if aug_meta.get("source_path") or aug_meta.get("source_filename"):
                aug_meta["enable_safe_finalize"] = True
            if delivery is not None:
                unit = delivery.register_unit(source_key, dict(aug_meta))

        t_start = time.monotonic()
        tasks = []
        for idx, sl in enumerate(byte_slices):
            shard_meta = _picklable_meta(aug_meta)
            shard_meta["shard_index"] = idx
            tasks.append(
                {
                    "cache_key": cache_key,
                    "serializer_in_cfg": ser_in_cfg,
                    "transforms_cfg": transforms_cfg,
                    "serializer_out_cfg": ser_out_cfg,
                    "meta": shard_meta,
                    "on_error": on_error,
                    "raw_bytes": sl,
                    "csv_header": csv_header,
                    "try_columnar": columnar_lane,
                    "columnar_only": columnar_lane,
                }
            )

        n_workers = min(process_workers, len(tasks))
        with ProcessPoolExecutor(
            max_workers=n_workers, mp_context=mp_ctx, initializer=_worker_init
        ) as pool:
            futures = [pool.submit(_process_shard_worker, task) for task in tasks]
            results = [f.result() for f in futures]

        # A shard may independently reject Arrow (for example an int cast
        # of "+1" that the row serializer accepts). Mixing its CSV encoding
        # with Arrow siblings silently changes row bytes and can disagree
        # with the intact parser's error policy. No sink writes or counters
        # have happened: replay the original source unit once, letting the
        # ordinary executor make the whole-payload columnar/row decision.
        if columnar_lane and not all(res.get("used_columnar") for res in results):
            _replay_buffered_chunks(
                executor, chunks, config, source, sinks, serializer_in,
                serializer_out, transforms, dlq_sink, ctx,
                sink_cb_keys=sink_cb_keys, stats=stats, delivery=delivery,
                checkpointer=checkpointer, sink_pool=sink_pool,
                columnar_lane=columnar_lane,
                scan_complete=scan_complete,
            )
            return True

        # Account bytes_in for the full original payload (including header).
        ctx.inc_bytes_in(len(raw0))
        if stats is not None:
            stats.increment(bytes_in=len(raw0))

        total_records_in = 0
        total_records_out = 0
        shard_outputs: list[bytes] = []
        for res in results:
            if not res["ok"]:
                err_msg = res["error"]
                if delivery is not None:
                    delivery.record_loss(_source_unit_key(aug_meta), records_failed=1)
                if on_error in ("abort", "retry"):
                    if source_key is not None:
                        executor._finalize_source_for_sinks(sinks, aug_meta, success=False, ctx=ctx)
                        source.finalize(aug_meta, success=False)
                    raise TramError(err_msg)
                ERRORS.labels(pipeline=ctx.pipeline_name).inc()
                ctx.record_error(err_msg)
                if stats is not None:
                    stats.increment(skipped=1, errors=[err_msg])
                continue
            total_records_in += res["records_in"]
            total_records_out += res["records_out"]
            for err_msg in res["errors"]:
                ctx.record_error(err_msg)
                if stats is not None:
                    stats.increment(skipped=1, errors=[err_msg])
            if res["records_out"]:
                shard_outputs.append(res["output_bytes"])

        if total_records_in > 0:
            ctx.inc_records_in(total_records_in)
            RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(total_records_in)
            if stats is not None:
                stats.increment(records_in=total_records_in)

        ndjson_nl = str(ser_out_cfg.get("newline", "\n"))
        merged_bytes = merge_shard_outputs(
            shard_outputs, out_ser_type, ndjson_newline=ndjson_nl,
            csv_has_header=out_ser_type == "csv" and bool(ser_out_cfg.get("has_header", True)),
        )

        if total_records_out > 0 and merged_bytes:
            written_counts = _write_sinks(
                executor,
                merged_bytes,
                total_records_out,
                out_ser_type,
                aug_meta,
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
                delivery.record_chunk(_source_unit_key(aug_meta), total_records_in, records_written)
            if records_written > 0:
                ctx.inc_records_out(records_written)
                RECORDS_OUT.labels(pipeline=ctx.pipeline_name).inc(records_written)
                if stats is not None:
                    stats.increment(records_out=records_written)
            else:
                ctx.inc_records_skipped(total_records_out)
                RECORDS_SKIP.labels(pipeline=ctx.pipeline_name).inc(total_records_out)
                if stats is not None:
                    stats.increment(skipped=total_records_out)
        elif delivery is not None and total_records_in > 0:
            delivery.record_chunk(_source_unit_key(aug_meta), total_records_in, 0)

        DURATION.labels(pipeline=ctx.pipeline_name).observe(time.monotonic() - t_start)
        if source_key is not None:
            executor._finalize_batch_source_unit(
                sinks,
                source,
                delivery,
                source_key,
                aug_meta,
                unit,
                ctx,
                on_error,
                finalize_source=True,
                checkpointer=checkpointer,
            )
        return True

    # ── Multi-chunk / multi-file sharding ────────────────────────────────────
    prepared_chunks: list[tuple[bytes, dict, tuple[str, str] | None]] = []
    for raw, meta in chunks:
        aug_meta = _augment_chunk_meta(meta, ctx)
        source_key = _batch_source_unit_key(aug_meta)
        if source_key is not None and (
            aug_meta.get("source_path") or aug_meta.get("source_filename")
        ):
            aug_meta["enable_safe_finalize"] = True
        prepared_chunks.append((raw, aug_meta, source_key))

    import os as _os

    tasks = []
    for raw, aug_meta, _sk in prepared_chunks:
        src_path = aug_meta.get("source_path")
        use_file_path = (
            isinstance(src_path, str)
            and "chunk_index" not in aug_meta
            and _os.path.isfile(src_path)
            and _os.path.getsize(src_path) == len(raw)
        )
        tasks.append(
            {
                "cache_key": cache_key,
                "serializer_in_cfg": ser_in_cfg,
                "transforms_cfg": transforms_cfg,
                "serializer_out_cfg": ser_out_cfg,
                "meta": _picklable_meta(aug_meta),
                "on_error": on_error,
                "raw_bytes": b"" if use_file_path else raw,
                "file_path": src_path if use_file_path else None,
                "csv_header": None,
                "try_columnar": columnar_lane,
            }
        )

    n_workers = min(process_workers, len(tasks))
    with ProcessPoolExecutor(
        max_workers=n_workers, mp_context=mp_ctx, initializer=_worker_init
    ) as pool:
        futures = deque(pool.submit(_process_shard_worker, task) for task in tasks)
        # Every task has been submitted, in the same order as before. The
        # pool owns its pending arguments now, and multi-chunk execution
        # never replays the original raw inputs on a worker failure. Do not
        # retain redundant snapshots and task dictionaries during delivery.
        # This does not bound the source scan or the pool's own pending work.
        ordered_chunks = [(aug_meta, source_key) for _, aug_meta, source_key in prepared_chunks]
        chunks.clear()
        prepared_chunks.clear()
        tasks.clear()
        del raw

        current_source_key: tuple[str, str] | None = None
        current_source_meta: dict | None = None
        current_unit = None

        try:
            for aug_meta, source_key in ordered_chunks:
                # Detach each result at its original ordered delivery turn.
                # A slow sink must not keep already delivered futures alive.
                fut = futures.popleft()
                t_start = time.monotonic()
                if source_key is not None:
                    if current_source_key is not None and source_key != current_source_key:
                        executor._finalize_batch_source_unit(
                            sinks,
                            source,
                            delivery,
                            current_source_key,
                            current_source_meta,
                            current_unit,
                            ctx,
                            on_error,
                            finalize_source=True,
                            checkpointer=checkpointer,
                        )
                        current_source_key = None
                        current_source_meta = None
                        current_unit = None
                    if current_source_key is None:
                        current_source_key = source_key
                        if delivery is not None:
                            current_unit = delivery.register_unit(source_key, dict(aug_meta))
                    current_source_meta = dict(aug_meta)

                res = fut.result()
                del fut
                ctx.inc_bytes_in(res["bytes_in"])
                if stats is not None:
                    stats.increment(bytes_in=res["bytes_in"])

                if not res["ok"]:
                    err_msg = res["error"]
                    if delivery is not None:
                        delivery.record_loss(_source_unit_key(aug_meta), records_failed=1)
                    if on_error in ("abort", "retry"):
                        raise TramError(err_msg)
                    ERRORS.labels(pipeline=ctx.pipeline_name).inc()
                    ctx.record_error(err_msg)
                    if stats is not None:
                        stats.increment(skipped=1, errors=[err_msg])
                    continue

                rec_in = res["records_in"]
                rec_out = res["records_out"]
                out_bytes = res["output_bytes"]

                if rec_in > 0:
                    ctx.inc_records_in(rec_in)
                    RECORDS_IN.labels(pipeline=ctx.pipeline_name).inc(rec_in)
                    if stats is not None:
                        stats.increment(records_in=rec_in)

                for err_msg in res["errors"]:
                    ctx.record_error(err_msg)
                    if stats is not None:
                        stats.increment(skipped=1, errors=[err_msg])

                if rec_out > 0 and out_bytes:
                    written_counts = _write_sinks(
                        executor,
                        out_bytes,
                        rec_out,
                        out_ser_type,
                        aug_meta,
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
                        delivery.record_chunk(_source_unit_key(aug_meta), rec_in, records_written)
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
                elif delivery is not None and rec_in > 0:
                    delivery.record_chunk(_source_unit_key(aug_meta), rec_in, 0)

                DURATION.labels(pipeline=ctx.pipeline_name).observe(time.monotonic() - t_start)

        except Exception:
            if current_source_meta is not None:
                executor._finalize_source_for_sinks(
                    sinks, current_source_meta, success=False, ctx=ctx
                )
                source.finalize(current_source_meta, success=False)
            raise
        else:
            if current_source_meta is not None:
                executor._finalize_batch_source_unit(
                    sinks,
                    source,
                    delivery,
                    current_source_key,
                    current_source_meta,
                    current_unit,
                    ctx,
                    on_error,
                    finalize_source=True,
                    checkpointer=checkpointer,
                )

    return True


def _replay_buffered_chunks(
    executor,
    chunks: list[tuple[bytes, dict]],
    config: PipelineConfig,
    source,
    sinks: list[tuple],
    serializer_in,
    serializer_out,
    transforms: list,
    dlq_sink,
    ctx,
    *,
    sink_cb_keys: list[str] | None = None,
    stats=None,
    delivery=None,
    checkpointer=None,
    sink_pool=None,
    columnar_lane: bool = False,
    scan_complete: bool = False,
) -> None:
    """Process already-read chunks on the standard sequential path."""
    on_error = config.on_error
    rate_limit_rps = config.rate_limit_rps
    parallel_sinks = getattr(config, "parallel_sinks", False)
    can_prove_local_filter = (
        delivery is not None and scan_complete and len(chunks) == 1 and not columnar_lane
        and executor._can_prove_local_filter(config, source, serializer_in, transforms)
    )

    for raw, meta in chunks:
        aug_meta = _augment_chunk_meta(meta, ctx)
        source_key = _batch_source_unit_key(aug_meta)
        unit = None
        if source_key is not None:
            if aug_meta.get("source_path") or aug_meta.get("source_filename"):
                aug_meta["enable_safe_finalize"] = True
            if delivery is not None:
                unit = delivery.register_unit(source_key, dict(aug_meta))
                executor._arm_local_filter_proof(unit, raw, aug_meta, can_prove_local_filter)
        try:
            executor._process_chunk(
                raw,
                aug_meta,
                serializer_in,
                transforms,
                serializer_out,
                sinks,
                ctx,
                on_error,
                rate_limit_rps,
                dlq_sink,
                parallel_sinks,
                sink_cb_keys,
                stats,
                passthrough=False,
                byte_passthrough=False,
                columnar_lane=columnar_lane,
                delivery=delivery,
                sink_pool=sink_pool,
            )
        except Exception:
            if source_key is not None:
                executor._finalize_source_for_sinks(sinks, aug_meta, success=False, ctx=ctx)
                source.finalize(aug_meta, success=False)
            raise
        if source_key is not None:
            executor._finalize_batch_source_unit(
                sinks,
                source,
                delivery,
                source_key,
                aug_meta,
                unit,
                ctx,
                on_error,
                finalize_source=True,
                checkpointer=checkpointer,
                allow_explicit_filter=scan_complete,
            )
