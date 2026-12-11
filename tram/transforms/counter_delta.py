"""counter_delta transform — per-key counter deltas with wrap/reset correction.

Computes ``v_now - v_prev`` for cumulative SNMP/gNMI counters with Counter32
wrap correction and reboot/reset detection, plus an optional rate over the
actual elapsed time. This is the defining PM-mediation primitive the SNMP poll
source was missing (telecom domain review, design F.1 §4).
"""

from __future__ import annotations

import heapq
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from fractions import Fraction

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import _MISSING, delete_path, get_path_tokens, set_path
from tram.transforms.stateful import StatefulTransform
from tram.transforms.timestamp_normalize import _parse_timestamp_epoch

logger = logging.getLogger(__name__)

_W32 = 1 << 32
_W64 = 1 << 64

# Default LRU cap on tracked counter series to prevent unbounded state growth.
_DEFAULT_MAX_KEYS = 50_000

# Separator for the string counter identity (JSON-safe dict key). The unit
# separator cannot appear in hostnames/field values and keeps the identity
# readable in the persisted state blob.
_ID_SEP = "\x1f"
_TS_CACHE_MAX = 4096


def _cow_clone_record(record: dict, dotted_prefixes: tuple[tuple[str, ...], ...]) -> dict:
    """Shallow-copy *record* and copy-on-write clone only ancestor dicts along *dotted_prefixes*."""
    new_record = dict(record)
    if not dotted_prefixes:
        return new_record
    cloned_paths: set[tuple[str, ...]] = set()
    for prefix in dotted_prefixes:
        cur = new_record
        for depth in range(1, len(prefix) + 1):
            sub = prefix[:depth]
            key = prefix[depth - 1]
            nxt = cur.get(key)
            if not isinstance(nxt, dict):
                break
            if sub not in cloned_paths:
                nxt = dict(nxt)
                cur[key] = nxt
                cloned_paths.add(sub)
            cur = nxt
    return new_record


@register_transform("counter_delta")
class CounterDeltaTransform(BaseTransform, StatefulTransform):
    """Compute wrap-corrected counter deltas and rates, keyed per counter series."""

    state_key = "counter_delta"
    _thread_safe_meta = True

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: list[str] = list(config.get("fields", []))
        if not self.fields:
            raise TransformError("counter_delta: 'fields' list is required")
        self.key_fields: list[str] = list(config.get("key_fields", ["_index"]))
        raw_ts = config.get("timestamp_field", ["_polled_at", "timestamp"])
        self.timestamp_fields: list[str] = (
            [raw_ts] if isinstance(raw_ts, str) else list(raw_ts or [])
        )
        if not self.timestamp_fields:
            raise TransformError("counter_delta: 'timestamp_field' must not be empty")
        self.width = config.get("width", "auto")
        if self.width not in ("auto", 32, 64):
            raise TransformError("counter_delta: 'width' must be 'auto', 32, or 64")
        self.output = config.get("output", "both")
        if self.output not in ("delta", "rate", "both"):
            raise TransformError("counter_delta: 'output' must be 'delta', 'rate', or 'both'")
        self.keep_raw: bool = bool(config.get("keep_raw", True))
        self.first_sample = config.get("first_sample", "pass")
        if self.first_sample not in ("pass", "drop"):
            raise TransformError("counter_delta: 'first_sample' must be 'pass' or 'drop'")
        self.reset_threshold = float(config.get("reset_threshold", 0.5))
        if not (0 < self.reset_threshold < 1):
            raise TransformError("counter_delta: 'reset_threshold' must be between 0 and 1")
        self._reset_threshold_frac = Fraction(self.reset_threshold).limit_denominator(1_000_000)
        self._reset_thresh_num = self._reset_threshold_frac.numerator * _W32
        self._reset_thresh_den = self._reset_threshold_frac.denominator
        self.max_gap_seconds = config.get("max_gap_seconds")
        if self.max_gap_seconds is not None and float(self.max_gap_seconds) <= 0:
            raise TransformError("counter_delta: 'max_gap_seconds' must be > 0")
        self.on_error = config.get("on_error", "raise")
        if self.on_error not in ("raise", "null", "keep"):
            raise TransformError("counter_delta: 'on_error' must be 'raise', 'null', or 'keep'")
        raw_max_keys = config.get("max_keys", _DEFAULT_MAX_KEYS)
        self.max_keys: int = int(raw_max_keys)
        if self.max_keys < 1:
            raise TransformError("counter_delta: 'max_keys' must be >= 1")
        raw_ttl = config.get("state_ttl_seconds")
        self.state_ttl_seconds: float | None = float(raw_ttl) if raw_ttl is not None else None
        if self.state_ttl_seconds is not None and self.state_ttl_seconds <= 0:
            raise TransformError("counter_delta: 'state_ttl_seconds' must be > 0")

        # Precompute unique ancestor dict paths for copy-on-write cloning (PR 2.2)
        seen_prefixes: dict[tuple[str, ...], None] = {}
        for field in self.fields:
            if "." in field:
                seen_prefixes[tuple(field.split(".")[:-1])] = None
        self._dotted_prefixes: tuple[tuple[str, ...], ...] = tuple(seen_prefixes)
        self._needs_deepcopy = bool(self._dotted_prefixes)

        # Precompute per-field metadata & pre-split dotted tokens once at init
        self._field_specs: tuple[tuple[str, str, str, str, bool, tuple[str, ...]], ...] = tuple(
            (
                field,
                field.rsplit(".", 1)[-1],
                f"{field}_delta",
                f"{field}_rate",
                "." not in field,
                () if "." not in field else tuple(field.split(".")),
            )
            for field in self.fields
        )
        self._ts_specs: tuple[tuple[str, bool, tuple[str, ...]], ...] = tuple(
            (f, "." not in f, () if "." not in f else tuple(f.split(".")))
            for f in self.timestamp_fields
        )
        self._key_specs: tuple[tuple[str, bool, str, tuple[str, ...]], ...] = tuple(
            (kf, "." not in kf, f"{kf}=", () if "." not in kf else tuple(kf.split(".")))
            for kf in self.key_fields
        )
        self._emit_delta = self.output in ("delta", "both")
        self._emit_rate = self.output in ("rate", "both")

        # Pre-bind Prometheus metric handles once per transform instance (PR 2.2).
        import tram.metrics.registry as _metrics_reg

        self._pipeline_name = (self.config.get("_pipeline") or {}).get("name", "")
        self._bound_reset_metric = _metrics_reg.TRANSFORM_COUNTER_RESETS_TOTAL
        self._bound_wrap_metric = _metrics_reg.TRANSFORM_COUNTER_WRAPS_TOTAL
        self._reset_counters = {
            field: self._bound_reset_metric.labels(pipeline=self._pipeline_name, field=field)
            for field in self.fields
        }
        self._wrap_counters = {
            field: self._bound_wrap_metric.labels(pipeline=self._pipeline_name, field=field)
            for field in self.fields
        }

        self._state_lock = threading.RLock()
        self._meta_local = threading.local()
        # {identity: {"v": int, "t": float epoch-seconds}} in LRU order
        self._state: OrderedDict[str, dict] = OrderedDict()
        # Lazy min-heap of (timestamp, identity) for O(1) amortized TTL eviction
        self._ttl_heap: list[tuple[float, str]] = []

    # ── Runtime metadata (source identity) ─────────────────────────────────

    @property
    def _meta(self) -> dict:
        meta = getattr(self._meta_local, "meta", None)
        if meta is None:
            meta = {}
            self._meta_local.meta = meta
        return meta

    @_meta.setter
    def _meta(self, value: dict) -> None:
        self._meta_local.meta = dict(value)

    def set_runtime_meta(self, meta: dict) -> None:
        """Capture per-chunk metadata; ``source_host`` feeds counter identity."""
        self._meta_local.meta = dict(meta)

    # ── StatefulTransform protocol ─────────────────────────────────────────

    def get_state(self) -> dict:
        with self._state_lock:
            return {k: dict(v) for k, v in self._state.items()}

    def set_state(self, blob: dict) -> None:
        with self._state_lock:
            self._state = OrderedDict(
                (k, dict(v)) for k, v in (blob or {}).items()
            )
            while len(self._state) > self.max_keys:
                self._state.popitem(last=False)
            if self.state_ttl_seconds is not None:
                self._ttl_heap = [
                    (float(e.get("t", 0.0)), k) for k, e in self._state.items()
                ]
                heapq.heapify(self._ttl_heap)
            else:
                self._ttl_heap = []

    def close(self, flush: bool) -> None:
        """No-op — counter_delta keeps no open resources or partial output."""
        return

    # ── Internal helpers ───────────────────────────────────────────────────

    def _evict_state_locked(self, now_t: float) -> None:
        """Evict TTL-expired and LRU-excess entries while holding ``_state_lock``."""
        if self.state_ttl_seconds is not None:
            cutoff = now_t - self.state_ttl_seconds
            heap = self._ttl_heap
            state = self._state
            while heap and heap[0][0] < cutoff:
                exp_t, exp_k = heapq.heappop(heap)
                cur = state.get(exp_k)
                if cur is not None and float(cur.get("t", 0.0)) == exp_t:
                    state.pop(exp_k, None)
            if len(heap) > max(len(state) * 2, 1024):
                self._ttl_heap = [
                    (float(e.get("t", 0.0)), k) for k, e in state.items()
                ]
                heapq.heapify(self._ttl_heap)
        while len(self._state) > self.max_keys:
            self._state.popitem(last=False)

    def _resolve_timestamp(self, record: dict) -> float:
        """Return epoch seconds for a record, or raise ``TransformError``."""
        for field, is_flat, tokens in self._ts_specs:
            if is_flat:
                val = record.get(field, _MISSING)
                if val is not _MISSING and val is not None and val != "":
                    return _parse_timestamp_epoch(val)
            else:
                found, val = get_path_tokens(record, tokens)
                if found and val is not None and val != "":
                    return _parse_timestamp_epoch(val)
        raise TransformError(
            f"counter_delta: no parseable timestamp in {self.timestamp_fields!r}"
        )

    def _identity_prefix(self, record: dict, source_host: str) -> str | None:
        """Build the per-record key prefix shared across all counter fields."""
        key_specs = self._key_specs
        if len(key_specs) == 1:
            kf, is_flat, label, tokens = key_specs[0]
            if is_flat:
                val = record.get(kf, _MISSING)
                if val is _MISSING or val is None:
                    return None
            else:
                found, val = get_path_tokens(record, tokens)
                if not found or val is None:
                    return None
            return f"{source_host}{_ID_SEP}{label}{val}{_ID_SEP}"

        parts = [source_host]
        for kf, is_flat, label, tokens in key_specs:
            if is_flat:
                val = record.get(kf, _MISSING)
                if val is _MISSING or val is None:
                    return None
            else:
                found, val = get_path_tokens(record, tokens)
                if not found or val is None:
                    return None
            parts.append(f"{label}{val}")
        parts.append("")
        return _ID_SEP.join(parts)

    def _identity(self, record: dict, field: str, meta: dict | None = None) -> str | None:
        """Build the counter-series identity string, or None on a missing key."""
        active_meta = self._meta if meta is None else meta
        prefix = self._identity_prefix(record, str(active_meta.get("source_host", "")))
        if prefix is None:
            return None
        return f"{prefix}{field}"

    def _resolve_width(self, record: dict, field: str, prev_v: int, now_v: int) -> int:
        """Width resolution: ``_snmp_widths`` → explicit → auto heuristic."""
        snmp_widths = record.get("_snmp_widths")
        if snmp_widths:
            base = field.rsplit(".", 1)[-1]
            snmp_width = snmp_widths.get(base)
            if snmp_width in (32, 64):
                return int(snmp_width)
        if self.width in (32, 64):
            return int(self.width)
        return 64 if (prev_v >= _W32 or now_v >= _W32) else 32

    def _delta_for(self, prev_v: int, now_v: int, width: int) -> tuple[int, bool]:
        """Return ``(delta, is_reset)`` for one counter pair (design §4.1)."""
        if now_v >= prev_v:
            return now_v - prev_v, False
        if width == 64:
            return now_v, True
        corrected = now_v + _W32 - prev_v
        if corrected * self._reset_thresh_den > self._reset_thresh_num:
            return now_v, True
        return corrected, False

    def _set_outputs(self, record: dict, field: str, delta, rate) -> None:
        if self._emit_delta:
            set_path(record, f"{field}_delta", delta)
        if self._emit_rate:
            set_path(record, f"{field}_rate", rate)

    def _handle_bad_record(
        self,
        record: dict,
        message: str,
        *,
        from_field_index: int = 0,
        snapshot: dict | None = None,
    ) -> dict:
        """Apply ``on_error`` for a record with no usable counter input."""
        if self.on_error == "raise":
            raise TransformError(message)
        if self.on_error == "null":
            for field in self.fields[from_field_index:]:
                self._set_outputs(record, field, None, None)
            return record
        return snapshot if snapshot is not None else record

    # ── Apply ──────────────────────────────────────────────────────────────

    def apply(self, records: list[dict], *, meta: dict | None = None) -> list[dict]:
        return self.apply_batch(records, meta=meta, on_record_error=None)

    def apply_batch(
        self,
        records: list[dict],
        *,
        meta: dict | None = None,
        on_record_error: Callable[[dict, Exception], None] | None = None,
    ) -> list[dict]:
        if not records:
            return []

        import tram.metrics.registry as _metrics_reg

        active_meta = self._meta if meta is None else meta
        source_host = str(active_meta.get("source_host", ""))

        with self._state_lock:
            if _metrics_reg.TRANSFORM_COUNTER_RESETS_TOTAL is not self._bound_reset_metric:
                self._bound_reset_metric = _metrics_reg.TRANSFORM_COUNTER_RESETS_TOTAL
                self._reset_counters = {
                    field: self._bound_reset_metric.labels(
                        pipeline=self._pipeline_name, field=field
                    )
                    for field in self.fields
                }
            if _metrics_reg.TRANSFORM_COUNTER_WRAPS_TOTAL is not self._bound_wrap_metric:
                self._bound_wrap_metric = _metrics_reg.TRANSFORM_COUNTER_WRAPS_TOTAL
                self._wrap_counters = {
                    field: self._bound_wrap_metric.labels(
                        pipeline=self._pipeline_name, field=field
                    )
                    for field in self.fields
                }

            prefixes = self._dotted_prefixes
            reset_counters = self._reset_counters
            wrap_counters = self._wrap_counters
            field_specs = self._field_specs
            emit_delta = self._emit_delta
            emit_rate = self._emit_rate
            keep_raw = self.keep_raw
            max_gap = self.max_gap_seconds
            explicit_width = self.width if self.width in (32, 64) else None
            thresh_den = self._reset_thresh_den
            thresh_num = self._reset_thresh_num
            state_ttl_seconds = self.state_ttl_seconds
            ttl_enabled = state_ttl_seconds is not None
            max_keys = self.max_keys
            state = self._state
            ttl_heap = self._ttl_heap
            first_drop = self.first_sample == "drop"
            on_error_null = self.on_error == "null"
            ts_specs = self._ts_specs
            single_flat_ts = ts_specs[0][0] if (len(ts_specs) == 1 and ts_specs[0][1]) else None
            ts_cache: dict = {}

            result: list[dict] = []
            append = result.append
            for record in records:
                try:
                    new_record = _cow_clone_record(record, prefixes) if prefixes else dict(record)

                    try:
                        if single_flat_ts is not None:
                            ts_val = new_record.get(single_flat_ts, _MISSING)
                            if ts_val is _MISSING or ts_val is None or ts_val == "":
                                raise TransformError(
                                    f"counter_delta: no parseable timestamp in {self.timestamp_fields!r}"
                                )
                            ts_type = type(ts_val)
                            if ts_type is str or ts_type is int or ts_type is float:
                                cached_t = ts_cache.get(ts_val)
                                if cached_t is not None:
                                    t_now = cached_t
                                else:
                                    t_now = _parse_timestamp_epoch(ts_val)
                                    if len(ts_cache) < _TS_CACHE_MAX:
                                        ts_cache[ts_val] = t_now
                            else:
                                t_now = _parse_timestamp_epoch(ts_val)
                        else:
                            t_now = None
                            for ts_field, ts_is_flat, ts_tokens in ts_specs:
                                if ts_is_flat:
                                    ts_val = new_record.get(ts_field, _MISSING)
                                    if ts_val is not _MISSING and ts_val is not None and ts_val != "":
                                        ts_type = type(ts_val)
                                        if ts_type is str or ts_type is int or ts_type is float:
                                            cached_t = ts_cache.get(ts_val)
                                            if cached_t is not None:
                                                t_now = cached_t
                                            else:
                                                t_now = _parse_timestamp_epoch(ts_val)
                                                if len(ts_cache) < _TS_CACHE_MAX:
                                                    ts_cache[ts_val] = t_now
                                        else:
                                            t_now = _parse_timestamp_epoch(ts_val)
                                        break
                                else:
                                    ts_found, ts_val = get_path_tokens(new_record, ts_tokens)
                                    if ts_found and ts_val is not None and ts_val != "":
                                        ts_type = type(ts_val)
                                        if ts_type is str or ts_type is int or ts_type is float:
                                            cached_t = ts_cache.get(ts_val)
                                            if cached_t is not None:
                                                t_now = cached_t
                                            else:
                                                t_now = _parse_timestamp_epoch(ts_val)
                                                if len(ts_cache) < _TS_CACHE_MAX:
                                                    ts_cache[ts_val] = t_now
                                        else:
                                            t_now = _parse_timestamp_epoch(ts_val)
                                        break
                            if t_now is None:
                                raise TransformError(
                                    f"counter_delta: no parseable timestamp in {self.timestamp_fields!r}"
                                )
                    except Exception as exc:
                        if isinstance(exc, TransformError):
                            append(
                                self._handle_bad_record(
                                    new_record, str(exc), snapshot=record
                                )
                            )
                        else:
                            raise
                        continue

                    first_sight = False
                    bad_record = False
                    pending_state: dict[str, tuple[int, float]] = {}
                    pending_resets: list[str] | None = None
                    pending_wraps: list[str] | None = None
                    id_prefix: str | None = None
                    id_prefix_computed = False
                    snmp_widths = new_record.get("_snmp_widths")

                    for field_index, (field, base_field, delta_key, rate_key, is_flat, field_tokens) in enumerate(field_specs):
                        if is_flat:
                            raw_v = new_record.get(field, _MISSING)
                            found = raw_v is not _MISSING
                        else:
                            found, raw_v = get_path_tokens(new_record, field_tokens)

                        if not found or raw_v is None or isinstance(raw_v, bool):
                            new_record = self._handle_bad_record(
                                new_record,
                                f"counter_delta: field {field!r} not found or null",
                                from_field_index=field_index,
                                snapshot=record,
                            )
                            bad_record = True
                            break
                        if type(raw_v) is int:
                            v_now = raw_v
                        else:
                            try:
                                v_now = int(raw_v)
                            except (TypeError, ValueError):
                                new_record = self._handle_bad_record(
                                    new_record,
                                    f"counter_delta: field {field!r} is not a number: {raw_v!r}",
                                    from_field_index=field_index,
                                    snapshot=record,
                                )
                                bad_record = True
                                break

                        if not id_prefix_computed:
                            id_prefix = self._identity_prefix(new_record, source_host)
                            id_prefix_computed = True
                        if id_prefix is None:
                            new_record = self._handle_bad_record(
                                new_record,
                                f"counter_delta: key field missing for {field!r} "
                                f"(key_fields={self.key_fields})",
                                from_field_index=field_index,
                                snapshot=record,
                            )
                            bad_record = True
                            break

                        identity = f"{id_prefix}{field}"
                        pending_entry = pending_state.get(identity)
                        if pending_entry is not None:
                            prev_v, prev_t = pending_entry
                        else:
                            prev = state.get(identity)
                            if prev is None:
                                first_sight = True
                                pending_state[identity] = (v_now, t_now)
                                if is_flat:
                                    if emit_delta:
                                        new_record[delta_key] = None
                                    if emit_rate:
                                        new_record[rate_key] = None
                                else:
                                    self._set_outputs(new_record, field, None, None)
                                continue
                            prev_v = prev["v"]
                            if type(prev_v) is not int:
                                prev_v = int(prev_v)
                            prev_t = prev["t"]
                            if type(prev_t) is not float:
                                prev_t = float(prev_t)
                        elapsed = t_now - prev_t

                        if elapsed < 0:
                            if v_now < prev_v:
                                d_out = None
                            else:
                                d_out = v_now - prev_v
                                pending_state[identity] = (v_now, prev_t)
                            if is_flat:
                                if emit_delta:
                                    new_record[delta_key] = d_out
                                if emit_rate:
                                    new_record[rate_key] = None
                                if not keep_raw:
                                    new_record.pop(field, None)
                            else:
                                self._set_outputs(new_record, field, d_out, None)
                                if not keep_raw:
                                    delete_path(new_record, field)
                            continue

                        if max_gap is not None and elapsed > max_gap:
                            delta = v_now
                            is_reset = True
                        elif v_now >= prev_v:
                            delta = v_now - prev_v
                            is_reset = False
                        else:
                            width = None
                            if snmp_widths:
                                sw = snmp_widths.get(base_field)
                                if sw in (32, 64):
                                    width = int(sw)
                            if width is None:
                                if explicit_width is not None:
                                    width = explicit_width
                                else:
                                    width = 64 if (prev_v >= _W32 or v_now >= _W32) else 32
                            if width == 64:
                                delta = v_now
                                is_reset = True
                            else:
                                corrected = v_now + _W32 - prev_v
                                if corrected * thresh_den > thresh_num:
                                    delta = v_now
                                    is_reset = True
                                else:
                                    delta = corrected
                                    is_reset = False

                        if is_reset:
                            new_record["_counter_reset"] = True
                            if pending_resets is None:
                                pending_resets = [field]
                            else:
                                pending_resets.append(field)
                        elif v_now < prev_v:
                            if pending_wraps is None:
                                pending_wraps = [field]
                            else:
                                pending_wraps.append(field)

                        rate = (delta / elapsed) if elapsed > 0 else None
                        if is_flat:
                            if emit_delta:
                                new_record[delta_key] = delta
                            if emit_rate:
                                new_record[rate_key] = rate
                            if not keep_raw:
                                new_record.pop(field, None)
                        else:
                            self._set_outputs(new_record, field, delta, rate)
                            if not keep_raw:
                                delete_path(new_record, field)
                        pending_state[identity] = (v_now, t_now)

                    if not bad_record or on_error_null:
                        if pending_state:
                            for identity, (new_v, new_t) in pending_state.items():
                                existing = state.get(identity)
                                if existing is not None:
                                    existing["v"] = new_v
                                    existing["t"] = new_t
                                else:
                                    state[identity] = {"v": new_v, "t": new_t}
                                state.move_to_end(identity)
                                if ttl_enabled:
                                    heapq.heappush(ttl_heap, (new_t, identity))
                            if len(state) > max_keys or (
                                ttl_enabled
                                and (
                                    (ttl_heap and ttl_heap[0][0] < t_now - state_ttl_seconds)
                                    or len(ttl_heap) > max(len(state) * 2, 1024)
                                )
                            ):
                                self._evict_state_locked(t_now)
                                ttl_heap = self._ttl_heap
                        if pending_resets is not None:
                            for field in pending_resets:
                                reset_counters[field].inc()
                        if pending_wraps is not None:
                            for field in pending_wraps:
                                wrap_counters[field].inc()

                    if bad_record:
                        append(new_record)
                        continue
                    if first_drop and first_sight:
                        continue
                    append(new_record)
                except Exception as exc:
                    if on_record_error is None:
                        raise
                    on_record_error(record, exc)
                    continue
            return result
