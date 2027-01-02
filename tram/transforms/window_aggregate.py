"""window_aggregate transform — tumbling epoch-aligned UTC window aggregation.

Time-windowed counterpart to the batch-local ``aggregate`` transform: it
accumulates op-relevant running values per (group, window) in the pipeline's
durable state blob (design F.1 §5), so a 15-minute telecom PM period spanning
multiple polls (multiple chunks/runs) computes correctly.
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import threading
import time
from bisect import bisect_right
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tram.core.exceptions import TransformError, WindowStateIntegrityError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.aggregate import AggregateTransform
from tram.transforms.path_utils import _MISSING, get_path
from tram.transforms.stateful import StatefulTransform
from tram.transforms.timestamp_normalize import _parse_timestamp_epoch

logger = logging.getLogger(__name__)

_GROUP_SEP = "\x1f"
_NUMERIC = (int, float)
_DEFAULT_MAX_FUTURE_SKEW_SECONDS = 300.0
_TS_CACHE_MAX = 4096


def _iso_utc(epoch_s: float) -> str:
    """UTC ISO-8601 (second precision, Z suffix) for a window boundary."""
    dt = datetime.fromtimestamp(epoch_s, tz=UTC)
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}T"
        f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}Z"
    )


def _is_numeric(value) -> bool:
    return isinstance(value, _NUMERIC) and not isinstance(value, bool)


def _encode_group_value(value) -> str:
    """Injective type-tagged encoding for a group-by value."""
    if type(value) is str:
        return f"\x1es:{value}" if value.startswith("\x1e") else value
    if value is None:
        return "\x1eN"
    if isinstance(value, bool):
        return f"\x1eb:{int(value)}"
    if isinstance(value, int):
        return f"\x1ei:{value}"
    if isinstance(value, float):
        return f"\x1ef:{value!r}"
    if isinstance(value, str):
        return f"\x1es:{value}" if value.startswith("\x1e") else value
    return f"\x1ej:{json.dumps(value, sort_keys=True, default=str)}"


@register_transform("window_aggregate")
class WindowAggregateTransform(BaseTransform, StatefulTransform):
    """Tumbling epoch-aligned windows with watermark-driven finalization."""

    state_key = "window_aggregate"

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.window_seconds = int(config.get("window_seconds", 900))
        if self.window_seconds <= 0:
            raise TransformError("window_aggregate: 'window_seconds' must be > 0")
        self.allowed_lateness_seconds = float(config.get("allowed_lateness_seconds", 60))
        if self.allowed_lateness_seconds < 0:
            raise TransformError(
                "window_aggregate: 'allowed_lateness_seconds' must be >= 0"
            )
        if "max_future_skew_seconds" in config:
            raw_skew = config["max_future_skew_seconds"]
            self.max_future_skew_seconds: float | None = (
                float(raw_skew) if raw_skew is not None else None
            )
        else:
            self.max_future_skew_seconds = _DEFAULT_MAX_FUTURE_SKEW_SECONDS
        if self.max_future_skew_seconds is not None and self.max_future_skew_seconds < 0:
            raise TransformError(
                "window_aggregate: 'max_future_skew_seconds' must be >= 0"
            )
        raw_ts = config.get("timestamp_field", ["_polled_at", "timestamp"])
        self.timestamp_fields: list[str] = (
            [raw_ts] if isinstance(raw_ts, str) else list(raw_ts or [])
        )
        if not self.timestamp_fields:
            raise TransformError("window_aggregate: 'timestamp_field' must not be empty")
        self.group_by: list[str] = list(config.get("group_by", []) or [])
        self.group_key_format = config.get("group_key_format", "legacy_v1")
        if self.group_key_format not in ("legacy_v1", "structured_v2"):
            raise TransformError("window_aggregate: invalid group_key_format")
        self._structured_keys = self.group_key_format == "structured_v2"
        raw_ops = config.get("operations", {})
        if not raw_ops:
            raise TransformError("window_aggregate: 'operations' dict is required")
        self.operations: dict[str, tuple[str, str]] = AggregateTransform(
            {"group_by": [], "operations": raw_ops}
        ).operations
        self.flush_on_close: bool = bool(config.get("flush_on_close", False))
        self.align_timezone: str = str(config.get("align_timezone") or "UTC")
        try:
            self._align_tz = ZoneInfo(self.align_timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise TransformError(
                f"window_aggregate: invalid align_timezone {self.align_timezone!r}: {exc}"
            ) from exc
        self._is_utc_align: bool = self.align_timezone.upper() in ("UTC", "ETC/UTC", "Z")
        self.max_groups: int = int(config.get("max_groups", 100_000))
        if self.max_groups < 1:
            raise TransformError("window_aggregate: 'max_groups' must be >= 1")
        self._max_groups_warned: bool = False

        # Precompile hot-path specs
        self._ts_specs: tuple[tuple[str, bool], ...] = tuple(
            (f, "." not in f) for f in self.timestamp_fields
        )
        self._group_specs: tuple[tuple[str, bool], ...] = tuple(
            (f, "." not in f) for f in self.group_by
        )
        self._op_specs: tuple[tuple[str, str, str, bool], ...] = tuple(
            (out_field, op, src_field, "." not in src_field)
            for out_field, (op, src_field) in self.operations.items()
        )
        self._has_ordered_ops = any(op in ("first", "last") for _, op, _, _ in self._op_specs)

        self._pipeline_name = (self.config.get("_pipeline") or {}).get("name", "")

        self._state_lock = threading.RLock()
        self._max_ts: float | None = None
        self._windows: dict[str, dict[int, dict]] = {}
        self._due_heap: list[tuple[int, str] | tuple[int, str, str]] = []

    # ── StatefulTransform protocol ─────────────────────────────────────────

    @staticmethod
    def _clone_window_entry(entry: dict) -> dict:
        cloned = {
            "start": entry["start"],
            "end": entry["end"],
            "group_values": list(entry.get("group_values") or ()),
            "sample_count": entry["sample_count"],
            "acc": {k: dict(v) for k, v in entry["acc"].items()},
        }
        op_ts = entry.get("op_ts")
        if op_ts:
            cloned["op_ts"] = dict(op_ts)
        return cloned

    def get_state(self) -> dict:
        with self._state_lock:
            clone = self._clone_window_entry
            state = {
                "max_ts": self._max_ts,
                "windows": {
                    group_key: {
                        window_end: clone(entry)
                        for window_end, entry in group_windows.items()
                    }
                    for group_key, group_windows in self._windows.items()
                },
            }

            if self._structured_keys:
                state["group_key_version"] = 2
            return state

    @staticmethod
    def _json_value(value) -> bool:
        # Structured v2 is scoped to JSON input. Reject non-roundtrippable
        # payloads instead of persisting JSON null in place of a number.
        if value is None or type(value) in (str, bool, int):
            return True
        if type(value) is float:
            return math.isfinite(value)
        if type(value) is list:
            return all(WindowAggregateTransform._json_value(v) for v in value)
        if type(value) is dict:
            return all(type(k) is str and WindowAggregateTransform._json_value(v)
                       for k, v in value.items())
        return False

    def _validate_structured_state(self, blob: dict) -> tuple:
        """Decode only v2 state for this exact config; no legacy conversion."""
        def require(ok):
            if not ok:
                raise WindowStateIntegrityError(
                    "window_aggregate: incompatible or corrupt structured_v2 state; "
                    "original state retained; use a fresh isolated pipeline or recovery"
                )

        def number(v):
            return type(v) is int or (type(v) is float and math.isfinite(v))

        require(type(blob) is dict and set(blob) == {"group_key_version", "max_ts", "windows"})
        require(type(blob["group_key_version"]) is int and blob["group_key_version"] == 2)
        max_ts = blob["max_ts"]
        require(max_ts is None or number(max_ts))
        windows = blob["windows"]
        require(type(windows) is dict and len(windows) <= self.max_groups)
        result = {}
        for key, groups in windows.items():
            require(type(key) is str and type(groups) is dict and bool(groups))
            parsed = {}
            for raw_end, entry in groups.items():
                require(type(raw_end) in (int, str))
                try:
                    end = int(raw_end)
                except (ValueError, TypeError, OverflowError) as exc:
                    raise WindowStateIntegrityError("window_aggregate: invalid window end") from exc
                require(str(end) == str(raw_end) and end not in parsed)
                require(type(entry) is dict and (
                    {"start", "end", "group_values", "sample_count", "acc"} <= set(entry)
                    <= {"start", "end", "group_values", "sample_count", "acc", "op_ts"}
                ))
                start = entry["start"]
                require(type(start) is int and type(entry["end"]) is int and entry["end"] == end
                        and start < end and max_ts is not None and start <= max_ts
                        and end > max_ts - self.allowed_lateness_seconds)
                require(self._window_bounds(start) == (start, end))
                values = entry["group_values"]
                require(type(values) is list and len(values) == len(self.group_by)
                        and self._json_value(values) and self._encode_components(values) == key)
                samples = entry["sample_count"]
                require(type(samples) is int and samples > 0)
                acc = entry["acc"]
                timestamps = entry.get("op_ts", {})
                require(type(acc) is dict and set(acc) == set(self.operations)
                        and type(timestamps) is dict and set(timestamps) <= {
                            name for name, (op, _) in self.operations.items() if op in ("first", "last")
                        })
                for name, (op, _) in self.operations.items():
                    a = acc[name]
                    require(type(a) is dict)
                    if op == "avg":
                        require(set(a) == {"sum", "count"} and number(a["sum"])
                                and type(a["count"]) is int and 0 <= a["count"] <= samples
                                and (a["count"] or a["sum"] == 0))
                    elif op == "count":
                        require(set(a) == {"value"} and type(a["value"]) is int
                                and 0 <= a["value"] <= samples)
                    elif op in ("sum", "min", "max", "first"):
                        require(set(a) == {"value", "seen"} and type(a["seen"]) is bool
                                and (a["seen"] == (a["value"] is not None))
                                and (not a["seen"] or (
                                    self._json_value(a["value"]) if op == "first" else number(a["value"])
                                )))
                    else:  # last
                        require(set(a) == {"value"} and self._json_value(a["value"]))
                    if op in ("first", "last"):
                        require((a["value"] is not None) == (name in timestamps))
                        if name in timestamps:
                            ts = timestamps[name]
                            require(number(ts) and start <= ts < end and ts <= max_ts)
                parsed[end] = self._clone_window_entry(entry)
            result[key] = parsed
        return max_ts, result

    def set_state(self, blob: dict) -> None:
        with self._state_lock:
            if self._structured_keys:
                # Validate into a temporary structure before replacing any live state.
                max_ts, windows = self._validate_structured_state(blob)
                self._max_ts, self._windows = max_ts, windows
                self._rebuild_due_heap()
                return
            blob = blob or {}
            self._max_ts = blob.get("max_ts")
            windows = blob.get("windows") or {}
            clone = self._clone_window_entry
            self._windows = {
                group_key: {
                    int(window_end): clone(entry)
                    for window_end, entry in group_windows.items()
                }
                for group_key, group_windows in windows.items()
            }
            self._rebuild_due_heap()

    def _rebuild_due_heap(self) -> None:
        self._due_heap = [
            self._heap_item(window_end, group_key)
            for group_key, group_windows in self._windows.items()
            for window_end in group_windows
        ]
        heapq.heapify(self._due_heap)

    def close(self, flush: bool) -> list[dict]:
        """Emit open windows as partials when *flush*; clear them from state."""
        with self._state_lock:
            if not flush or not self._windows:
                return []
            from tram.metrics.registry import TRANSFORM_WINDOWS_EMITTED_TOTAL

            pipeline = (self.config.get("_pipeline") or {}).get("name", "")
            partial_counter = TRANSFORM_WINDOWS_EMITTED_TOTAL.labels(
                pipeline=pipeline, complete="partial"
            )
            emitted: list[dict] = []
            for _group_key, windows in self._windows.items():
                for window_end in sorted(windows):
                    entry = windows[window_end]
                    emitted.append(
                        self._emit_window(entry["group_values"], entry, complete=False)
                    )
                    partial_counter.inc()
            self._windows = {}
            self._due_heap = []
            self._max_groups_warned = False
            return emitted

    # ── Internal helpers ───────────────────────────────────────────────────

    def _resolve_timestamp(self, record: dict) -> float:
        """Return epoch seconds for a record, or raise ``TransformError``."""
        for field, is_flat in self._ts_specs:
            if is_flat:
                val = record.get(field, _MISSING)
                if val is not _MISSING and val is not None and val != "":
                    return _parse_timestamp_epoch(val)
            else:
                found, val = get_path(record, field)
                if found and val is not None and val != "":
                    return _parse_timestamp_epoch(val)
        raise TransformError(
            f"window_aggregate: no parseable timestamp in {self.timestamp_fields!r}"
        )

    def _encode_components(self, values) -> str:
        encoded = [_encode_group_value(v) for v in values]
        return self._join_components(encoded)

    def _join_components(self, encoded: list[str]) -> str:
        if self._structured_keys and len(encoded) > 1:
            return json.dumps(encoded, ensure_ascii=True, separators=(",", ":"))
        return _GROUP_SEP.join(encoded)

    def _heap_item(self, end: int, key: str) -> tuple[int, str] | tuple[int, str, str]:
        if not self._structured_keys or len(self.group_by) <= 1:
            return end, key
        # Preserve the legacy ordering for formerly distinguishable keys. For
        # two formerly colliding keys, the new canonical ID provides a stable tie.
        return end, _GROUP_SEP.join(json.loads(key)), key

    def _group_key(self, record: dict) -> tuple[str, list]:
        """Return ``(json_safe_key, group_values)`` for a record's group."""
        group_specs = self._group_specs
        n = len(group_specs)
        if n == 0:
            return "", []
        if n == 1:
            field, is_flat = group_specs[0]
            if is_flat:
                val = record.get(field)
            else:
                found, val = get_path(record, field)
                if not found:
                    val = None
            return _encode_group_value(val), [val]

        values = []
        encoded = []
        for field, is_flat in group_specs:
            if is_flat:
                val = record.get(field)
            else:
                found, val = get_path(record, field)
                if not found:
                    val = None
            values.append(val)
            encoded.append(_encode_group_value(val))
        return self._join_components(encoded), values

    def _group_key_only(self, record: dict) -> str:
        """Return only the json-safe group key without allocating a values list."""
        group_specs = self._group_specs
        n = len(group_specs)
        if n == 0:
            return ""
        if n == 1:
            field, is_flat = group_specs[0]
            if is_flat:
                val = record.get(field)
            else:
                found, val = get_path(record, field)
                if not found:
                    val = None
            return _encode_group_value(val)

        encoded = []
        for field, is_flat in group_specs:
            if is_flat:
                val = record.get(field)
            else:
                found, val = get_path(record, field)
                if not found:
                    val = None
            encoded.append(_encode_group_value(val))
        return self._join_components(encoded)

    def _group_values(self, record: dict) -> list:
        """Materialize group field values only when creating a new window bucket."""
        group_specs = self._group_specs
        if not group_specs:
            return []
        values = []
        for field, is_flat in group_specs:
            if is_flat:
                val = record.get(field)
            else:
                found, val = get_path(record, field)
                if not found:
                    val = None
            values.append(val)
        return values

    def _new_accumulator(self, op: str) -> dict:
        if op == "avg":
            return {"sum": 0.0, "count": 0}
        if op == "count":
            return {"value": 0}
        if op in ("first", "sum", "min", "max"):
            return {"value": None, "seen": False}
        if op == "last":
            return {"value": None}
        raise TransformError(f"window_aggregate: unsupported operation '{op}'")

    def _update_accumulator(
        self,
        acc: dict,
        op: str,
        value,
        *,
        ts: float | None = None,
        op_ts: dict[str, float] | None = None,
        out_field: str = "",
    ) -> None:
        if op == "sum":
            if isinstance(value, _NUMERIC) and not isinstance(value, bool):
                acc["value"] = (acc["value"] or 0.0) + value
                acc["seen"] = True
        elif op == "avg":
            if isinstance(value, _NUMERIC) and not isinstance(value, bool):
                acc["sum"] += value
                acc["count"] += 1
        elif op == "min":
            if isinstance(value, _NUMERIC) and not isinstance(value, bool):
                if not acc["seen"] or value < acc["value"]:
                    acc["value"] = value
                    acc["seen"] = True
        elif op == "max":
            if isinstance(value, _NUMERIC) and not isinstance(value, bool):
                if not acc["seen"] or value > acc["value"]:
                    acc["value"] = value
                    acc["seen"] = True
        elif op == "count":
            if value is not None:
                acc["value"] += 1
        elif op == "first":
            if value is not None:
                prev_ts = op_ts.get(out_field) if op_ts is not None else None
                if not acc["seen"] or (
                    ts is not None and prev_ts is not None and ts < prev_ts
                ):
                    acc["value"] = value
                    acc["seen"] = True
                    if op_ts is not None and ts is not None:
                        op_ts[out_field] = ts
        elif op == "last":
            if value is not None:
                prev_ts = op_ts.get(out_field) if op_ts is not None else None
                if prev_ts is None or ts is None or ts >= prev_ts:
                    acc["value"] = value
                    if op_ts is not None and ts is not None:
                        op_ts[out_field] = ts

    def _emit_value(self, acc: dict, op: str):
        if op == "sum":
            return acc["value"] if acc["seen"] else None
        if op == "avg":
            return (acc["sum"] / acc["count"]) if acc["count"] else None
        if op in ("min", "max", "first", "last", "count"):
            return acc["value"]
        return None


    def _day_boundaries(self, local_date: date) -> list[int]:
        """Return sorted unique UTC epoch boundaries partitioning *local_date*."""
        cache = getattr(self, "_dst_boundary_cache", None)
        if cache is None:
            cache = {}
            self._dst_boundary_cache = cache
        cached = cache.get(local_date)
        if cached is not None:
            return cached

        day_start_naive = datetime.combine(local_date, dt_time(0, 0))
        day_end_naive = datetime.combine(local_date + timedelta(days=1), dt_time(0, 0))
        day_start_ts = int(day_start_naive.replace(tzinfo=self._align_tz, fold=0).timestamp())
        day_end_ts = int(day_end_naive.replace(tzinfo=self._align_tz, fold=0).timestamp())

        bounds: set[int] = {day_start_ts, day_end_ts}
        for sec in range(0, 86400, self.window_seconds):
            naive = day_start_naive + timedelta(seconds=sec)
            for fold in (0, 1):
                b = int(naive.replace(tzinfo=self._align_tz, fold=fold).timestamp())
                if day_start_ts <= b <= day_end_ts:
                    bounds.add(b)
        ordered = sorted(bounds)
        if len(cache) > 16:
            cache.clear()
        cache[local_date] = ordered
        return ordered

    def _window_bounds(self, ts: float) -> tuple[int, int]:
        """Compute (window_start, window_end) epoch seconds for *ts*."""
        window_seconds = self.window_seconds
        if self._is_utc_align:
            start = int(math.floor(ts / window_seconds) * window_seconds)
            return start, start + window_seconds

        local_dt = datetime.fromtimestamp(ts, tz=self._align_tz)
        if window_seconds % 86400 == 0:
            days = window_seconds // 86400
            epoch_day = (local_dt.date() - date(1970, 1, 1)).days
            aligned_day = (epoch_day // days) * days
            start_date = date(1970, 1, 1) + timedelta(days=aligned_day)
            end_date = start_date + timedelta(days=days)
            start_local = datetime.combine(start_date, dt_time(0, 0), tzinfo=self._align_tz)
            end_local = datetime.combine(end_date, dt_time(0, 0), tzinfo=self._align_tz)
            return int(start_local.timestamp()), int(end_local.timestamp())

        local_date = local_dt.date()
        day_start_ts = int(
            datetime.combine(local_date, dt_time(0, 0))
            .replace(tzinfo=self._align_tz, fold=0)
            .timestamp()
        )
        day_end_ts = int(
            datetime.combine(local_date + timedelta(days=1), dt_time(0, 0))
            .replace(tzinfo=self._align_tz, fold=0)
            .timestamp()
        )
        # Fast O(1) path on non-DST days (exact 86400s day length).
        if day_end_ts - day_start_ts == 86400 and day_start_ts <= ts < day_end_ts:
            idx = int(math.floor((ts - day_start_ts) / window_seconds))
            start = day_start_ts + idx * window_seconds
            end = min(start + window_seconds, day_end_ts)
            return start, end

        # DST transition day: bisect sorted unique wall-clock boundaries so
        # consecutive windows partition [day_start_ts, day_end_ts) without overlap.
        boundaries = self._day_boundaries(local_date)
        i = bisect_right(boundaries, int(math.floor(ts))) - 1
        i = max(0, min(i, len(boundaries) - 2))
        return boundaries[i], boundaries[i + 1]

    def _format_boundary(self, epoch_s: float) -> str:
        if self._is_utc_align:
            return _iso_utc(epoch_s)
        return datetime.fromtimestamp(int(epoch_s), tz=self._align_tz).isoformat()

    def _emit_window(self, group_values: list, entry: dict, *, complete: bool) -> dict:
        out: dict = {}
        for field, value in zip(self.group_by, group_values):
            out[field] = value
        out["window_start"] = self._format_boundary(entry["start"])
        out["window_end"] = self._format_boundary(entry["end"])
        entry_acc = entry["acc"]
        for out_field, op, _src, _flat in self._op_specs:
            out[out_field] = self._emit_value(entry_acc[out_field], op)
        out["sample_count"] = entry["sample_count"]
        out["window_complete"] = complete
        if self._structured_keys and not self._json_value(out):
            # orjson deliberately serializes NaN/Infinity as JSON null. A
            # computed non-finite aggregate must instead abort this file.
            raise WindowStateIntegrityError(
                "window_aggregate: structured_v2 result is not finite JSON"
            )
        return out

    def _finalize_due_windows(self, pipeline: str) -> list[dict]:
        """Emit + remove every open window whose end the watermark has passed."""
        if self._max_ts is None:
            return []
        watermark = self._max_ts - self.allowed_lateness_seconds
        due_heap = self._due_heap
        if not due_heap or due_heap[0][0] > watermark:
            return []
        from tram.metrics.registry import TRANSFORM_WINDOWS_EMITTED_TOTAL

        complete_counter = TRANSFORM_WINDOWS_EMITTED_TOTAL.labels(
            pipeline=pipeline, complete="complete"
        )
        windows_map = self._windows
        emitted: list[dict] = []
        while due_heap and due_heap[0][0] <= watermark:
            due = heapq.heappop(due_heap)
            window_end, group_key = due[0], due[-1]
            windows = windows_map.get(group_key)
            if windows is None:
                continue
            entry = windows.pop(window_end, None)
            if entry is None:
                continue
            emitted.append(
                self._emit_window(entry["group_values"], entry, complete=True)
            )
            complete_counter.inc()
            if not windows:
                windows_map.pop(group_key, None)
        if len(windows_map) < self.max_groups:
            self._max_groups_warned = False
        return emitted

    # ── Apply ──────────────────────────────────────────────────────────────

    def apply(self, records: list[dict]) -> list[dict]:
        return self.apply_batch(records, on_record_error=None)

    def apply_batch(
        self,
        records: list[dict],
        *,
        on_record_error: Callable[[dict, Exception], None] | None = None,
    ) -> list[dict]:
        if not records:
            return []

        result: list[dict] = []
        with self._state_lock:
            pipeline = (self.config.get("_pipeline") or {}).get("name", "")
            late_counter = None
            window_seconds = self.window_seconds
            allowed_lateness = self.allowed_lateness_seconds
            max_future_ts = (
                time.time() + self.max_future_skew_seconds
                if self.max_future_skew_seconds is not None
                else None
            )
            op_specs = self._op_specs
            has_ordered_ops = self._has_ordered_ops
            has_group_by = bool(self._group_specs)
            due_heap = self._due_heap
            windows_map = self._windows
            max_ts = self._max_ts
            ts_specs = self._ts_specs
            single_flat_ts = ts_specs[0][0] if (len(ts_specs) == 1 and ts_specs[0][1]) else None
            ts_cache: dict = {}

            for record in records:
                try:
                    if single_flat_ts is not None:
                        ts_val = record.get(single_flat_ts, _MISSING)
                        if ts_val is _MISSING or ts_val is None or ts_val == "":
                            raise TransformError(
                                f"window_aggregate: no parseable timestamp in {self.timestamp_fields!r}"
                            )
                        ts_type = type(ts_val)
                        if ts_type is str or ts_type is int or ts_type is float:
                            cached_ts = ts_cache.get(ts_val)
                            if cached_ts is not None:
                                ts = cached_ts
                            else:
                                ts = _parse_timestamp_epoch(ts_val)
                                if len(ts_cache) < _TS_CACHE_MAX:
                                    ts_cache[ts_val] = ts
                        else:
                            ts = _parse_timestamp_epoch(ts_val)
                    else:
                        ts = None
                        for ts_field, ts_is_flat in ts_specs:
                            if ts_is_flat:
                                ts_val = record.get(ts_field, _MISSING)
                                if ts_val is not _MISSING and ts_val is not None and ts_val != "":
                                    ts_type = type(ts_val)
                                    if ts_type is str or ts_type is int or ts_type is float:
                                        cached_ts = ts_cache.get(ts_val)
                                        if cached_ts is not None:
                                            ts = cached_ts
                                        else:
                                            ts = _parse_timestamp_epoch(ts_val)
                                            if len(ts_cache) < _TS_CACHE_MAX:
                                                ts_cache[ts_val] = ts
                                    else:
                                        ts = _parse_timestamp_epoch(ts_val)
                                    break
                            else:
                                ts_found, ts_val = get_path(record, ts_field)
                                if ts_found and ts_val is not None and ts_val != "":
                                    ts_type = type(ts_val)
                                    if ts_type is str or ts_type is int or ts_type is float:
                                        cached_ts = ts_cache.get(ts_val)
                                        if cached_ts is not None:
                                            ts = cached_ts
                                        else:
                                            ts = _parse_timestamp_epoch(ts_val)
                                            if len(ts_cache) < _TS_CACHE_MAX:
                                                ts_cache[ts_val] = ts
                                    else:
                                        ts = _parse_timestamp_epoch(ts_val)
                                    break
                        if ts is None:
                            raise TransformError(
                                f"window_aggregate: no parseable timestamp in {self.timestamp_fields!r}"
                            )

                    if self._structured_keys and not math.isfinite(ts):
                        raise WindowStateIntegrityError(
                            "window_aggregate: structured_v2 timestamp is not finite"
                        )
                    if max_future_ts is not None and ts > max_future_ts:
                        # Re-check wall clock on skew hit in case batch spanned long time
                        max_future_ts = time.time() + self.max_future_skew_seconds
                        if ts > max_future_ts:
                            logger.warning(
                                "window_aggregate: dropping record with future-skewed timestamp",
                                extra={"pipeline": pipeline, "ts": ts},
                            )
                            if late_counter is None:
                                from tram.metrics.registry import (
                                    TRANSFORM_WINDOW_LATE_DROPPED_TOTAL,
                                )
                                late_counter = TRANSFORM_WINDOW_LATE_DROPPED_TOTAL.labels(pipeline=pipeline)
                            late_counter.inc()
                            continue

                    if self._is_utc_align:
                        window_start = math.floor(ts / window_seconds) * window_seconds
                        window_end = int(window_start + window_seconds)
                    else:
                        window_start, window_end = self._window_bounds(ts)

                    if max_ts is not None and window_end <= (max_ts - allowed_lateness):
                        if late_counter is None:
                            from tram.metrics.registry import TRANSFORM_WINDOW_LATE_DROPPED_TOTAL
                            late_counter = TRANSFORM_WINDOW_LATE_DROPPED_TOTAL.labels(pipeline=pipeline)
                        late_counter.inc()
                        continue

                    group_key = None
                    if self._structured_keys:
                        # Resolve and validate key before watermark/output mutation.
                        values = self._group_values(record)
                        if not self._json_value(values):
                            raise WindowStateIntegrityError("window_aggregate: invalid structured_v2 JSON group")
                        group_key = self._encode_components(values)
                    if max_ts is None or ts > max_ts:
                        max_ts = ts
                        self._max_ts = max_ts
                        if due_heap and due_heap[0][0] <= (max_ts - allowed_lateness):
                            result.extend(self._finalize_due_windows(pipeline))

                    if group_key is None:
                        group_key = self._group_key_only(record) if has_group_by else ""
                    windows = windows_map.get(group_key)
                    if windows is None:
                        if len(windows_map) >= self.max_groups:
                            if not self._max_groups_warned:
                                logger.warning(
                                    "window_aggregate: max_groups cap (%d) reached; dropping new group",
                                    self.max_groups,
                                    extra={"pipeline": pipeline, "max_groups": self.max_groups},
                                )
                                self._max_groups_warned = True
                            if late_counter is None:
                                from tram.metrics.registry import (
                                    TRANSFORM_WINDOW_LATE_DROPPED_TOTAL,
                                )
                                late_counter = TRANSFORM_WINDOW_LATE_DROPPED_TOTAL.labels(pipeline=pipeline)
                            late_counter.inc()
                            continue
                        windows = {}
                        windows_map[group_key] = windows
                    entry = windows.get(window_end)
                    if entry is None:
                        entry = {
                            "start": window_start,
                            "end": window_end,
                            "group_values": self._group_values(record) if has_group_by else [],
                            "sample_count": 0,
                            "acc": {
                                out_field: self._new_accumulator(op)
                                for out_field, op, _src, _flat in op_specs
                            },
                        }
                        if has_ordered_ops:
                            entry["op_ts"] = {}
                        windows[window_end] = entry
                        heapq.heappush(due_heap, self._heap_item(window_end, group_key))

                    op_ts = entry.setdefault("op_ts", {}) if has_ordered_ops else None
                    entry["sample_count"] += 1
                    entry_acc = entry["acc"]
                    for out_field, op, src_field, is_flat in op_specs:
                        if is_flat:
                            value = record.get(src_field)
                        else:
                            found, value = get_path(record, src_field)
                            if not found:
                                value = None
                        acc = entry_acc[out_field]
                        if self._structured_keys and not self._json_value(value):
                            raise WindowStateIntegrityError(
                                "window_aggregate: structured_v2 operand is not finite JSON"
                            )
                        if op == "sum":
                            if type(value) is int or type(value) is float or (isinstance(value, _NUMERIC) and not isinstance(value, bool)):
                                total = (acc["value"] or 0.0) + value
                                if self._structured_keys and not self._json_value(total):
                                    raise WindowStateIntegrityError(
                                        "window_aggregate: structured_v2 sum overflowed"
                                    )
                                acc["value"] = total
                                acc["seen"] = True
                        elif op == "avg":
                            if type(value) is int or type(value) is float or (isinstance(value, _NUMERIC) and not isinstance(value, bool)):
                                total = acc["sum"] + value
                                if self._structured_keys and not self._json_value(total):
                                    raise WindowStateIntegrityError(
                                        "window_aggregate: structured_v2 average sum overflowed"
                                    )
                                acc["sum"] = total
                                acc["count"] += 1
                        elif op == "min":
                            if type(value) is int or type(value) is float or (isinstance(value, _NUMERIC) and not isinstance(value, bool)):
                                if not acc["seen"] or value < acc["value"]:
                                    acc["value"] = value
                                    acc["seen"] = True
                        elif op == "max":
                            if type(value) is int or type(value) is float or (isinstance(value, _NUMERIC) and not isinstance(value, bool)):
                                if not acc["seen"] or value > acc["value"]:
                                    acc["value"] = value
                                    acc["seen"] = True
                        elif op == "count":
                            if value is not None:
                                acc["value"] += 1
                        else:
                            self._update_accumulator(
                                acc, op, value, ts=ts, op_ts=op_ts, out_field=out_field
                            )
                except WindowStateIntegrityError:
                    raise
                except Exception as exc:
                    if self._structured_keys and isinstance(exc, OverflowError):
                        raise WindowStateIntegrityError(
                            "window_aggregate: structured_v2 numeric overflow"
                        ) from exc
                    if on_record_error is None:
                        raise
                    on_record_error(record, exc)
                    continue
        return result
