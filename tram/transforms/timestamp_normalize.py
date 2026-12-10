"""Timestamp normalize transform — converts heterogeneous timestamps to UTC ISO-8601."""

from __future__ import annotations

import logging
import math
import re
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tram.core.exceptions import TransformError
from tram.interfaces.base_transform import BaseTransform
from tram.registry.registry import register_transform

logger = logging.getLogger(__name__)

# Thresholds for unix epoch auto-detection
_SEC_MAX = 9_999_999_999        # up to year 2286 in seconds
_MS_MAX = 9_999_999_999_999     # milliseconds
_US_MAX = 9_999_999_999_999_999  # microseconds
# above _US_MAX → nanoseconds

# Valid UTC datetime.fromtimestamp range (0001-01-01 .. 9999-12-31)
_MIN_EPOCH_S = -62_135_596_800.0
_MAX_EPOCH_S = 253_402_300_799.999999

_MEMO_CAP = 4096
_MISSING = object()

_NUMERIC_RE = re.compile(r"-?\d+(?:\.\d+)?")

_STRPTIME_FALLBACKS = (
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)


def _unix_to_seconds(val: float) -> float:
    absval = abs(val)
    if absval <= _SEC_MAX:
        return float(val)
    if absval <= _MS_MAX:
        return val / 1_000
    if absval <= _US_MAX:
        return val / 1_000_000
    return val / 1_000_000_000


def _from_unix(val: float) -> datetime:
    return datetime.fromtimestamp(_unix_to_seconds(val), tz=UTC)


def _parse_timestamp_epoch(val: Any) -> float:
    """Fast-path epoch-seconds parser for UTC-default stateful transforms.

    Avoids ``datetime.fromtimestamp(...).timestamp()`` round-trips on numeric
    inputs and skips regex matching on standard ISO-8601 strings.
    """
    vt = type(val)
    if vt is int or vt is float:
        return _unix_to_seconds(val)
    if vt is str:
        s = val.strip()
        if len(s) >= 10 and s[4] == "-":
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    return dt.replace(tzinfo=UTC).timestamp()
                return dt.timestamp()
            except ValueError:
                pass
        if _NUMERIC_RE.fullmatch(s):
            return _unix_to_seconds(float(s))
        return _parse_timestamp(val, None, None).timestamp()
    if vt is datetime or isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=UTC).timestamp()
        return val.timestamp()
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return _unix_to_seconds(val)
    return _parse_timestamp(val, None, None).timestamp()


def _parse_timestamp(
    val: Any, input_format: str | None, source_tz: tzinfo | None = None
) -> datetime:
    """Parse a value into a UTC-aware datetime.

    Naive datetimes are interpreted in ``source_tz`` when provided (DST-aware via
    zoneinfo), otherwise assumed UTC. Aware datetimes always pass through unchanged.
    """
    vt = type(val)
    if vt is int or vt is float:
        return _from_unix(val)

    if vt is str:
        s = val.strip()
    elif vt is datetime or isinstance(val, datetime):
        if val.tzinfo is None:
            dt = val.replace(tzinfo=source_tz or UTC)
            return dt if dt.tzinfo is UTC else dt.astimezone(UTC)
        return val if val.tzinfo is UTC else val.astimezone(UTC)
    elif isinstance(val, (int, float)) and not isinstance(val, bool):
        return _from_unix(val)
    else:
        s = str(val).strip()

    # Fast path for ISO-like strings when no explicit input_format is set:
    # avoids compiling/running _NUMERIC_RE on every standard ISO timestamp.
    if not input_format and len(s) >= 10 and s[4] == "-":
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=source_tz or UTC)
            return dt if dt.tzinfo is UTC else dt.astimezone(UTC)
        except ValueError:
            pass

    # Numeric string
    if _NUMERIC_RE.fullmatch(s):
        return _from_unix(float(s))

    # Explicit format
    if input_format:
        try:
            dt = datetime.strptime(s, input_format)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=source_tz or UTC)
            return dt if dt.tzinfo is UTC else dt.astimezone(UTC)
        except ValueError as exc:
            raise TransformError(f"Cannot parse {s!r} with format {input_format!r}: {exc}") from exc

    # General ISO-8601 fallback (compact basic format, etc.)
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=source_tz or UTC)
        return dt if dt.tzinfo is UTC else dt.astimezone(UTC)
    except ValueError:
        pass

    # strptime fallback for inputs fromisoformat rejects, e.g. offsets with
    # seconds ("+05:00:30") and non-padded dates ("2026-1-7").
    for fmt in _STRPTIME_FALLBACKS:
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=source_tz or UTC)
            return dt if dt.tzinfo is UTC else dt.astimezone(UTC)
        except ValueError:
            continue

    raise TransformError(f"Cannot parse timestamp: {val!r}")


def _format_iso(dt: datetime) -> str:
    return (
        f"{dt.year}-{dt.month:02d}-{dt.day:02d}T"
        f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
        f".{dt.microsecond // 1000:03d}Z"
    )


def _format_epoch_s(dt: datetime) -> float:
    return dt.timestamp()


def _format_epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000)


def _format_epoch_us(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000)


def _format_epoch_ns(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000_000)


def _format_identity(dt: datetime) -> datetime:
    return dt


_FORMATTERS = {
    "iso": _format_iso,
    "datetime": _format_identity,
    "epoch_s": _format_epoch_s,
    "epoch_ms": _format_epoch_ms,
    "epoch_us": _format_epoch_us,
    "epoch_ns": _format_epoch_ns,
}

_EPOCH_SCALES = {
    "epoch_s": 0,
    "epoch_ms": 1_000,
    "epoch_us": 1_000_000,
    "epoch_ns": 1_000_000_000,
}


@register_transform("timestamp_normalize")
class TimestampNormalizeTransform(BaseTransform):
    """Normalize timestamps in specified fields to UTC ISO-8601 strings (or datetime objects).

    Handles: unix epoch (sec/ms/us/ns auto-detect), ISO-8601 variants, custom strptime formats.

    Config keys:
        fields        (list[str], required)   Fields to normalize.
        input_format  (str, optional)         strptime format string. Auto-detected if omitted.
        output_format (str, default "iso")    "iso" | "datetime" | "epoch_s" | "epoch_ms" |
                                              "epoch_us" | "epoch_ns" | strftime format string.
        on_error      (str, default "raise")  "raise" | "null" | "keep"
        source_timezone (str, optional)       IANA timezone name (e.g. "Asia/Tokyo").
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.fields: list[str] = config.get("fields", [])
        if not self.fields:
            raise TransformError("timestamp_normalize: 'fields' list is required")
        self.input_format: str | None = config.get("input_format")
        self.output_format: str = config.get("output_format", "iso")
        self.on_error: str = config.get("on_error", "raise")
        self.source_timezone: str | None = config.get("source_timezone")
        self._source_tz: tzinfo | None = None
        if self.source_timezone is not None:
            try:
                self._source_tz = ZoneInfo(self.source_timezone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise TransformError(
                    f"timestamp_normalize: invalid source_timezone {self.source_timezone!r}: {exc}"
                ) from exc
        self._formatter = _FORMATTERS.get(self.output_format)
        self._epoch_scale: int | None = _EPOCH_SCALES.get(self.output_format)

    def _format(self, dt: datetime) -> Any:
        if self._formatter is not None:
            return self._formatter(dt)
        return dt.strftime(self.output_format)

    def apply(self, records: list[dict]) -> list[dict]:
        fields = tuple(self.fields)
        input_format = self.input_format
        source_tz = self._source_tz
        on_error = self.on_error
        fmt_fn = self._formatter
        out_fmt = self.output_format
        epoch_scale = self._epoch_scale

        str_cache: dict[str, Any] = {}
        num_cache: dict[int | float, Any] = {}
        missing = _MISSING
        isfinite = math.isfinite
        parse_ts = _parse_timestamp
        unix_to_s = _unix_to_seconds

        result: list[dict] = []
        append = result.append
        for record in records:
            new_record = dict(record)
            for field in fields:
                if field not in new_record:
                    continue
                val = new_record[field]
                vt = type(val)
                if vt is str:
                    cached = str_cache.get(val, missing)
                    if cached is not missing:
                        new_record[field] = cached
                        continue
                    try:
                        dt = parse_ts(val, input_format, source_tz)
                        formatted = fmt_fn(dt) if fmt_fn is not None else dt.strftime(out_fmt)
                    except TransformError as exc:
                        if on_error == "raise":
                            raise
                        if on_error == "null":
                            new_record[field] = None
                        else:
                            logger.debug("timestamp_normalize: keeping original value — %s", exc)
                        continue
                    if len(str_cache) < _MEMO_CAP:
                        str_cache[val] = formatted
                    new_record[field] = formatted
                elif vt is int or vt is float:
                    if epoch_scale is not None:
                        secs = unix_to_s(val)
                        if isfinite(secs) and _MIN_EPOCH_S <= secs <= _MAX_EPOCH_S:
                            new_record[field] = secs if epoch_scale == 0 else int(secs * epoch_scale)
                            continue
                    else:
                        cached = num_cache.get(val, missing)
                        if cached is not missing:
                            new_record[field] = cached
                            continue
                    try:
                        dt = parse_ts(val, input_format, source_tz)
                        formatted = fmt_fn(dt) if fmt_fn is not None else dt.strftime(out_fmt)
                    except TransformError as exc:
                        if on_error == "raise":
                            raise
                        if on_error == "null":
                            new_record[field] = None
                        else:
                            logger.debug("timestamp_normalize: keeping original value — %s", exc)
                        continue
                    if epoch_scale is None and len(num_cache) < _MEMO_CAP:
                        num_cache[val] = formatted
                    new_record[field] = formatted
                else:
                    try:
                        dt = parse_ts(val, input_format, source_tz)
                        new_record[field] = fmt_fn(dt) if fmt_fn is not None else dt.strftime(out_fmt)
                    except TransformError as exc:
                        if on_error == "raise":
                            raise
                        if on_error == "null":
                            new_record[field] = None
                        else:
                            logger.debug("timestamp_normalize: keeping original value — %s", exc)
            append(new_record)
        return result
