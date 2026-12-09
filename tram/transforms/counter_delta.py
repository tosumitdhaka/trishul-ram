"""counter_delta transform — per-key counter deltas with wrap/reset correction.

Computes ``v_now - v_prev`` for cumulative SNMP/gNMI counters with Counter32
wrap correction and reboot/reset detection, plus an optional rate over the
actual elapsed time. This is the defining PM-mediation primitive the SNMP poll
source was missing (telecom domain review, design F.1 §4).

Semantics (design §4):

* **Delta math** — ``raw = (v_now - v_prev) mod W``. A *decrease* is a wrap
  candidate: the wrap-corrected delta ``v_now + W - v_prev``. **Wrap vs reset
  is distinguished by gap size**: corrected delta ``> reset_threshold × W``
  (default 0.5) means the device rebooted and the counter restarted near zero —
  classify as **reset** with ``delta = v_now`` (bytes since boot) and
  ``_counter_reset: true``; otherwise it is a **wrap** and the corrected delta
  stands. Counter64 never wraps in practice, so a 64-bit decrease is always a
  reset.
* **Rate** — ``delta / (t_now - t_prev)`` per-second, from the timestamps on
  the records (``timestamp_field``, default ``["_polled_at", "timestamp"]``,
  parsed with the reused ``_parse_timestamp``). A missing/unparseable timestamp
  follows ``on_error`` (raise | null | keep).
* **on_error on a bad record** — ``raise`` raises; ``null`` nulls the failing
  field's outputs *and any not-yet-processed fields* (fields already computed
  before the failure keep their valid delta/rate); ``keep`` returns the record
  as it arrived — a true snapshot, so no outputs are written at all.
* **Keys** — counter identity = (source identity from runtime meta's
  ``source_host``, ``key_fields`` values, field path), so two hosts polled by
  the same pipeline never cross-contaminate. A record missing a key field
  follows ``on_error``.
* **First sight** — no ``v_prev``: pass through with ``delta``/``rate`` set to
  ``None`` (default), or ``first_sample: "drop"`` the whole record. The value
  is always stored so the next sample computes a real delta.
* **Width** — ``_snmp_widths`` on the record (from the SNMP source's
  ``_classify_bindings``) is authoritative, then explicit ``width: 32|64``,
  then the ``auto`` heuristic (either sample ≥ 2³² → 64, else 32). Documented
  edge: a 64-bit reset where both values sit below 2³² can be misread as a
  32-bit wrap (spike instead of reset) — escape with explicit ``width: 64``.
* **Output** — per configured field ``f`` (dotted paths): ``f_delta`` and/or
  ``f_rate`` alongside the original; ``keep_raw: false`` drops the raw
  cumulative value after the delta is computed.
"""

from __future__ import annotations

import heapq
import logging
import threading
from collections import OrderedDict
from fractions import Fraction

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform
from tram.transforms.path_utils import delete_path, get_path, set_path
from tram.transforms.stateful import StatefulTransform
from tram.transforms.timestamp_normalize import _parse_timestamp

logger = logging.getLogger(__name__)

_W32 = 1 << 32
_W64 = 1 << 64

# Default LRU cap on tracked counter series to prevent unbounded state growth.
_DEFAULT_MAX_KEYS = 50_000

# Separator for the string counter identity (JSON-safe dict key). The unit
# separator cannot appear in hostnames/field values and keeps the identity
# readable in the persisted state blob.
_ID_SEP = "\x1f"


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

    # Base state_key; the executor overrides it with "counter_delta:<position>"
    # (design §3.2a: transform type + position in the transforms list).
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
        # instead of deep-copying entire records when dotted fields are configured.
        seen_prefixes: dict[tuple[str, ...], None] = {}
        for field in self.fields:
            if "." in field:
                seen_prefixes[tuple(field.split(".")[:-1])] = None
        self._dotted_prefixes: tuple[tuple[str, ...], ...] = tuple(seen_prefixes)
        self._needs_deepcopy = bool(self._dotted_prefixes)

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
        for field in self.timestamp_fields:
            found, val = get_path(record, field)
            if found and val is not None and val != "":
                return _parse_timestamp(val, None, None).timestamp()
        raise TransformError(
            f"counter_delta: no parseable timestamp in {self.timestamp_fields!r}"
        )

    def _identity(self, record: dict, field: str, meta: dict | None = None) -> str | None:
        """Build the counter-series identity string, or None on a missing key."""
        active_meta = self._meta if meta is None else meta
        parts = [str(active_meta.get("source_host", ""))]
        for key_field in self.key_fields:
            found, val = get_path(record, key_field)
            if not found or val is None:
                return None
            parts.append(f"{key_field}={val}")
        parts.append(field)
        return _ID_SEP.join(parts)

    def _resolve_width(self, record: dict, field: str, prev_v: int, now_v: int) -> int:
        """Width resolution: ``_snmp_widths`` → explicit → auto heuristic."""
        snmp_widths = record.get("_snmp_widths") or {}
        base = field.rsplit(".", 1)[-1]
        snmp_width = snmp_widths.get(base)
        if snmp_width in (32, 64):
            return int(snmp_width)
        if self.width in (32, 64):
            return int(self.width)
        return 64 if (prev_v >= _W32 or now_v >= _W32) else 32

    def _delta_for(self, prev_v: int, now_v: int, width: int) -> tuple[int, bool]:
        """Return ``(delta, is_reset)`` for one counter pair (design §4.1).

        Counter64 never wraps in practice, so any 64-bit decrease is classified
        as a reset without floating-point precision loss above 2^53. Counter32
        uses exact integer ratio comparison against ``reset_threshold``.
        """
        if now_v >= prev_v:
            return now_v - prev_v, False
        if width == 64:
            return now_v, True
        corrected = now_v + _W32 - prev_v
        thresh = self._reset_threshold_frac
        if corrected * thresh.denominator > thresh.numerator * _W32:
            return now_v, True
        return corrected, False

    def _set_outputs(self, record: dict, field: str, delta, rate) -> None:
        if self.output in ("delta", "both"):
            set_path(record, f"{field}_delta", delta)
        if self.output in ("rate", "both"):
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
        if not records:
            return []

        import tram.metrics.registry as _metrics_reg

        active_meta = self._meta if meta is None else meta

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

            result: list[dict] = []
            for record in records:
                new_record = _cow_clone_record(record, prefixes)

                try:
                    t_now = self._resolve_timestamp(new_record)
                except Exception as exc:
                    if isinstance(exc, TransformError):
                        result.append(
                            self._handle_bad_record(
                                new_record, str(exc), snapshot=record
                            )
                        )
                    else:
                        raise
                    continue

                first_sight = False
                bad_record = False
                pending_state: dict[str, dict] = {}
                pending_resets: list[str] = []
                pending_wraps: list[str] = []

                for field_index, field in enumerate(self.fields):
                    found, raw_v = get_path(new_record, field)
                    if not found or raw_v is None or isinstance(raw_v, bool):
                        new_record = self._handle_bad_record(
                            new_record,
                            f"counter_delta: field {field!r} not found or null",
                            from_field_index=field_index,
                            snapshot=record,
                        )
                        bad_record = True
                        break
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

                    identity = self._identity(new_record, field, active_meta)
                    if identity is None:
                        new_record = self._handle_bad_record(
                            new_record,
                            f"counter_delta: key field missing for {field!r} "
                            f"(key_fields={self.key_fields})",
                            from_field_index=field_index,
                            snapshot=record,
                        )
                        bad_record = True
                        break

                    prev = pending_state.get(identity)
                    if prev is None:
                        prev = self._state.get(identity)
                    if prev is None:
                        first_sight = True
                        pending_state[identity] = {"v": v_now, "t": t_now}
                        self._set_outputs(new_record, field, None, None)
                        continue

                    prev_v = int(prev["v"])
                    prev_t = float(prev["t"])
                    elapsed = t_now - prev_t

                    if elapsed < 0:
                        # Out-of-order / clock-skew sample: never emit a
                        # negative rate, never trigger a bogus wrap/reset on a
                        # lower value, and never regress the stored timestamp.
                        if v_now < prev_v:
                            self._set_outputs(new_record, field, None, None)
                        else:
                            self._set_outputs(new_record, field, v_now - prev_v, None)
                            pending_state[identity] = {"v": v_now, "t": prev_t}
                        if not self.keep_raw:
                            delete_path(new_record, field)
                        continue

                    width = self._resolve_width(new_record, field, prev_v, v_now)

                    if self.max_gap_seconds is not None and elapsed > self.max_gap_seconds:
                        delta = v_now
                        is_reset = True
                    else:
                        delta, is_reset = self._delta_for(prev_v, v_now, width)

                    if is_reset:
                        new_record["_counter_reset"] = True
                        pending_resets.append(field)
                    elif v_now < prev_v:
                        pending_wraps.append(field)

                    rate = (delta / elapsed) if elapsed > 0 else None
                    self._set_outputs(new_record, field, delta, rate)
                    if not self.keep_raw:
                        delete_path(new_record, field)
                    pending_state[identity] = {"v": v_now, "t": t_now}

                # Atomic commit: only persist staged field state when the record
                # succeeded (or under on_error="null", where earlier fields kept
                # their emitted deltas). Under on_error="keep"/"raise" a mid-record
                # failure never leaves partial state mutations behind.
                if not bad_record or self.on_error == "null":
                    ttl_enabled = self.state_ttl_seconds is not None
                    for identity, entry in pending_state.items():
                        self._state[identity] = entry
                        self._state.move_to_end(identity)
                        if ttl_enabled:
                            heapq.heappush(self._ttl_heap, (float(entry["t"]), identity))
                    if pending_state:
                        self._evict_state_locked(t_now)
                    for field in pending_resets:
                        reset_counters[field].inc()
                    for field in pending_wraps:
                        wrap_counters[field].inc()

                if bad_record:
                    result.append(new_record)
                    continue
                if self.first_sample == "drop" and first_sight:
                    continue
                result.append(new_record)
            return result
