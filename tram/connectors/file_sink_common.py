"""Common helpers for append/rolling file sinks."""

from __future__ import annotations

import logging
import os
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from string import Formatter

from tram.core.exceptions import SinkError

_FORMATTER = Formatter()
_ROLLING_TOKENS = {"timestamp", "epoch", "epoch_m", "epoch_ms", "part", "index"}


@dataclass
class FilePartState:
    part_index: int
    opened_at: datetime
    records_written: int = 0
    bytes_written: int = 0


@dataclass(frozen=True)
class StagedFileTarget:
    state_key: tuple[tuple[str, str], ...]
    temp_path: str
    final_path: str


@dataclass
class PublicationManifest:
    """Per-source-unit publication manifest (V18-01 §7 file publication).

    Records the ordered list of staged targets for one source unit, each with
    a stable final identity rendered at write time. ``publish`` is idempotent
    (replace-or-verify): targets already confirmed are never re-renamed or
    truncated, so a failed rename retains both the input and the recoverable
    staged targets, and a retry resumes the partial publication exactly where
    it stopped — accounting for rolling multiple parts of one unit.
    """

    source_key: tuple[str, str, str]
    targets: list[StagedFileTarget] = field(default_factory=list)
    confirmed: set[str] = field(default_factory=set)

    def add_target(self, target: StagedFileTarget) -> None:
        """Append *target* to the ordered list (dedup: the same part may be
        registered more than once when its template renders an identical
        final identity, e.g. a template without a rolling token)."""
        for existing in self.targets:
            if existing.temp_path == target.temp_path and existing.final_path == target.final_path:
                return
        self.targets.append(target)

    @property
    def state_keys(self) -> list[tuple[tuple[str, str], ...]]:
        return [target.state_key for target in self.targets]

    @property
    def ordered_targets(self) -> list[StagedFileTarget]:
        return list(self.targets)

    @property
    def complete(self) -> bool:
        return all(target.final_path in self.confirmed for target in self.targets)

    def publish(self, *, backend: RollingFileBackend, handle) -> None:
        """Publish every not-yet-confirmed target in order.

        Stops (raising) at the first failure; targets already confirmed are
        skipped, so a retry resumes the partial publication.
        """
        for target in self.ordered_targets:
            if target.final_path in self.confirmed:
                continue
            try:
                _publish_staged_target(backend, handle, target)
            except SinkError:
                raise
            except Exception as exc:
                raise SinkError(f"Error publishing {target.final_path}: {exc}") from exc
            self.confirmed.add(target.final_path)


def _publish_staged_target(backend: RollingFileBackend, handle, target: StagedFileTarget) -> None:
    """Publish one staged target durably and idempotently.

    Replace-or-verify (fsynced_local tier): when the temp still exists, fsync
    it, atomically rename it over the final path, then fsync the parent
    directory so the rename is durable — all before the receipt is confirmed.
    When only the final exists (a prior publish already renamed this temp), it
    is verified and never truncated, preserving confirmed output.
    """
    final_exists = backend.exists(handle, target.final_path)
    if backend.exists(handle, target.temp_path):
        backend.fsync(handle, target.temp_path)
        backend.replace(handle, target.temp_path, target.final_path)
        backend.fsync_dir(handle, target.final_path)
    elif final_exists:
        backend.fsync(handle, target.final_path)
        backend.fsync_dir(handle, target.final_path)
    else:
        raise SinkError(
            f"Staged temp file {target.temp_path} is gone and final "
            f"{target.final_path} does not exist — output cannot be recovered"
        )


def format_part_index(part_index: int, max_index: int) -> str:
    width = max(1, len(str(max_index)))
    return f"{part_index:0{width}d}"


def _basename(path: str) -> str:
    normalized = str(path).replace("\\", "/").rstrip("/")
    if not normalized:
        return ""
    return normalized.rsplit("/", 1)[-1]


def _resolve_source_filename(meta: dict) -> str:
    filename = str(meta.get("source_filename", "") or "").strip()
    if filename:
        return filename
    source_path = str(meta.get("source_path", "") or "").strip()
    basename = _basename(source_path)
    return basename or "data"


def source_unit_key(meta: dict) -> tuple[str, str, str]:
    source_path = str(meta.get("source_path", "") or "").strip()
    source_filename = _resolve_source_filename(meta)
    run_id = str(meta.get("run_id", "") or "").strip()
    return source_path, source_filename, run_id


def is_record_safe_serializer(serializer_type: str) -> bool:
    return serializer_type in {"ndjson", "csv"}


def should_stage_file_output(meta: dict, serializer_type: str) -> bool:
    if not meta.get("enable_safe_finalize"):
        return False
    if not is_record_safe_serializer(serializer_type):
        return False
    source_path, source_filename, run_id = source_unit_key(meta)
    return bool(run_id and (source_path or source_filename))


def build_filename_vars(
    *,
    opened_at: datetime,
    part_index: int,
    max_index: int,
    meta: dict,
) -> dict[str, str | int]:
    source_filename = _resolve_source_filename(meta)
    source_path = str(meta.get("source_path", "") or source_filename)
    source_name = Path(source_filename)
    epoch = int(opened_at.timestamp())
    epoch_m = int(opened_at.timestamp() * 1000)
    epoch_ms = epoch_m
    part = format_part_index(part_index, max_index)
    return {
        "pipeline": meta.get("pipeline_name", "tram"),
        "timestamp": opened_at.strftime("%Y%m%dT%H%M%S"),
        "epoch": epoch,
        "epoch_m": epoch_m,
        "epoch_ms": epoch_ms,
        "part": part,
        "index": part,
        "run_timestamp": meta.get("run_timestamp", ""),
        "run_id": meta.get("run_id", ""),
        "source_filename": source_filename,
        "source_stem": source_name.stem or source_filename,
        "source_suffix": source_name.suffix,
        "source_path": source_path,
    }


def _resolve_field_path(values: Mapping[str, object] | object, path: str) -> str:
    if isinstance(values, Mapping):
        direct = values.get(path)
        if direct not in (None, ""):
            return str(direct)
        current: object = values
        for segment in path.split("."):
            if not isinstance(current, Mapping) or segment not in current:
                return "unknown"
            current = current[segment]
        if current in (None, ""):
            return "unknown"
        return str(current)
    return "unknown"


def extract_field_paths(template: str) -> list[str]:
    paths: list[str] = []
    for _, field_name, _, _ in _FORMATTER.parse(template):
        if field_name and field_name.startswith("field.") and field_name[6:] not in paths:
            paths.append(field_name[6:])
    return paths


def validate_template_tokens(template: str) -> list[str]:
    allowed_tokens = set(
        build_filename_vars(
            opened_at=datetime.now(UTC),
            part_index=1,
            max_index=1,
            meta={},
        ).keys()
    )
    issues: list[str] = []
    for _, field_name, _, _ in _FORMATTER.parse(template):
        if not field_name or field_name.startswith("field."):
            continue
        if field_name in allowed_tokens:
            continue
        issues.append(f"unknown template token '{field_name}'")
    return issues


def file_state_key(
    template: str,
    *,
    meta: dict,
    parsed_template: tuple[tuple[str, str | None, str | None, str | None], ...] | None = None,
) -> tuple[tuple[str, str], ...]:
    parsed = parsed_template if parsed_template is not None else tuple(_FORMATTER.parse(template))
    non_rolling = [
        field_name
        for _, field_name, _, _ in parsed
        if field_name and field_name not in _ROLLING_TOKENS
    ]
    if not non_rolling:
        return ()
    need_base_vars = any(not field_name.startswith("field.") for field_name in non_rolling)
    base_vars = (
        build_filename_vars(
            opened_at=utc_now(),
            part_index=1,
            max_index=1,
            meta=meta,
        )
        if need_base_vars
        else {}
    )
    field_values = meta.get("field_values", {})
    parts: list[tuple[str, str]] = []
    for field_name in non_rolling:
        if field_name.startswith("field."):
            parts.append((field_name, _resolve_field_path(field_values, field_name[6:])))
            continue
        if field_name in base_vars:
            parts.append((field_name, str(base_vars[field_name])))
    return tuple(parts)


def _resolve_template_value(
    field_name: str,
    *,
    base_vars: dict[str, str | int],
    field_values: Mapping[str, object] | object,
) -> str | int:
    if field_name.startswith("field."):
        return _resolve_field_path(field_values, field_name[6:])
    if field_name in base_vars:
        return base_vars[field_name]
    raise KeyError(field_name)


def render_filename(
    template: str,
    *,
    opened_at: datetime,
    part_index: int,
    max_index: int,
    meta: dict,
    parsed_template: tuple[tuple[str, str | None, str | None, str | None], ...] | None = None,
) -> str:
    base_vars = build_filename_vars(
        opened_at=opened_at,
        part_index=part_index,
        max_index=max_index,
        meta=meta,
    )
    field_values = meta.get("field_values", {})
    parts: list[str] = []
    parsed = parsed_template if parsed_template is not None else _FORMATTER.parse(template)
    for literal_text, field_name, format_spec, conversion in parsed:
        parts.append(literal_text)
        if field_name is None:
            continue
        value = _resolve_template_value(
            field_name,
            base_vars=base_vars,
            field_values=field_values,
        )
        if conversion == "r":
            value = repr(value)
        elif conversion == "a":
            value = ascii(value)
        elif conversion == "s":
            value = str(value)
        rendered_val = format(value, format_spec) if format_spec else str(value)
        cleaned_val = rendered_val.replace("\\", "_").replace("/", "_")
        while ".." in cleaned_val:
            cleaned_val = cleaned_val.replace("..", "_")
        parts.append(cleaned_val)
    return "".join(parts)


def ensure_rolling_token(template: str, *, logger: logging.Logger, sink_name: str) -> str:
    if "{part}" in template or "{index}" in template or "{epoch_m}" in template or "{epoch_ms}" in template:
        return template
    path = Path(template)
    if path.suffix:
        updated = f"{path.stem}_{{part}}{path.suffix}"
    else:
        updated = f"{template}_{{part}}"
    logger.warning(
        "%s rolling sink template lacks a strong uniqueness token; "
        "auto-appending _{part} to avoid collisions",
        sink_name,
        extra={"original_template": template, "effective_template": updated},
    )
    return updated


def should_roll(
    state: FilePartState | None,
    *,
    now: datetime,
    incoming_records: int,
    incoming_bytes: int,
    max_records: int | None,
    max_time: int | None,
    max_bytes: int | None,
) -> bool:
    if state is None:
        return False
    if max_time is not None and (now - state.opened_at).total_seconds() >= max_time:
        return True
    if max_records is not None and state.records_written > 0 and state.records_written + incoming_records > max_records:
        return True
    if max_bytes is not None and state.bytes_written > 0 and state.bytes_written + incoming_bytes > max_bytes:
        return True
    return False


def prepare_payload_for_append(
    data: bytes,
    *,
    serializer_type: str,
    serializer_config: dict,
    is_new_file: bool,
) -> bytes:
    if not data:
        return data

    if serializer_type == "csv" and not is_new_file and serializer_config.get("has_header", True):
        nl = data.find(b"\n")
        if nl == -1:
            cr = data.find(b"\r")
            if cr == -1:
                return b""
            data = data[cr + 1:]
        else:
            data = data[nl + 1:]

    if serializer_type == "ndjson":
        newline = str(serializer_config.get("newline", "\n")).encode("utf-8")
        if data and not data.endswith(newline):
            data += newline

    return data


def utc_now() -> datetime:
    return datetime.now(UTC)


# ── Shared roll/stage/partition state machine (review E3) ───────────────────
#
# LocalSink and SFTPSink previously duplicated this entire append/single-mode
# state machine verbatim. The transport-specific operations (mkdir, append,
# rename, remove) are delegated to a small backend adapter so both sinks run
# byte-identical logic with one copy of the bookkeeping (A10's thread-unsafe
# dicts included).


class RollingFileBackend(ABC):
    """Filesystem operations a file sink needs, abstracted over the transport.

    ``handle`` is the open transport object (e.g. the paramiko SFTPClient);
    local filesystems pass ``None``. All methods must be safe to call on a
    stale connection — the sink's reconnect guard wraps the whole write.
    """

    @property
    @abstractmethod
    def overwrite(self) -> bool:
        """Whether single-mode writes may replace an existing file."""

    @abstractmethod
    def join_root(self, rendered: str) -> str:
        """Join the sink root directory to a rendered filename."""

    @abstractmethod
    def ensure_dir(self, handle) -> None:
        """Create the sink root directory if absent."""

    @abstractmethod
    def temp_path(self, final: str, run_id: str) -> str:
        """Staging temp path for *final* under the current run."""

    @abstractmethod
    def cleanup_stale_temp(self, handle, final: str, *, keep: str | None = None) -> None:
        """Remove stale ``*.tram-*.tmp`` siblings of *final*, keeping *keep*."""

    @abstractmethod
    def exists(self, handle, path: str) -> bool:
        """True when *path* exists on the backend."""

    @abstractmethod
    def append(self, handle, path: str, payload: bytes) -> None:
        """Open *path* in append mode and write *payload*."""

    @abstractmethod
    def write_bytes(self, handle, path: str, data: bytes) -> None:
        """Write *data* to *path*, truncating any existing file."""

    @abstractmethod
    def replace(self, handle, temp: str, final: str) -> None:
        """Atomically move *temp* over *final* (finalize success path)."""

    @abstractmethod
    def remove(self, handle, path: str) -> None:
        """Best-effort removal of *path* (missing file is a no-op)."""

    @abstractmethod
    def fsync(self, handle, path: str) -> None:
        """Flush *path*'s data to durable storage.

        Called on the staged temp immediately before the atomic rename
        (fsynced_local tier). No-op where the transport cannot express fsync;
        the durable-rename claim is then limited accordingly.
        """

    @abstractmethod
    def fsync_dir(self, handle, path: str) -> None:
        """Flush the directory containing *path* (durable rename entry).

        Called after the atomic rename so the rename survives a crash. No-op
        where the transport cannot express it.
        """

    def close_path(self, handle, path: str) -> None:
        """Close any cached open file handle for *path*. Default no-op."""
        return None

    def close_all(self, handle=None) -> None:
        """Close all cached open file handles. Default no-op."""
        return None


class LocalRollingBackend(RollingFileBackend):
    """Local-filesystem adapter for :class:`RollingWriter`."""

    def __init__(self, root: Path | str, *, overwrite: bool) -> None:
        self._root = Path(root)
        self._root_resolved = self._root.resolve()
        self._overwrite = overwrite
        self._ensured_dirs: set[str] = set()
        self._open_handles: dict[str, object] = {}
        self._lock = threading.RLock()

    @property
    def overwrite(self) -> bool:
        return self._overwrite

    def join_root(self, rendered: str) -> str:
        if not rendered or Path(rendered).is_absolute():
            raise SinkError(f"Path traversal rejected: '{rendered}' is not a relative path")
        root_resolved = self._root_resolved
        candidate = (root_resolved / rendered).resolve()
        if not candidate.is_relative_to(root_resolved):
            raise SinkError(f"Path traversal rejected: '{rendered}' escapes '{self._root}'")
        return str(self._root / rendered)

    def ensure_dir(self, handle) -> None:
        root_key = str(self._root)
        if root_key in self._ensured_dirs:
            return
        with self._lock:
            if root_key in self._ensured_dirs:
                return
            self._root.mkdir(parents=True, exist_ok=True)
            self._ensured_dirs.add(root_key)

    def temp_path(self, final: str, run_id: str) -> str:
        final_path = Path(final)
        return str(final_path.with_name(f".{final_path.name}.tram-{run_id}.tmp"))

    def cleanup_stale_temp(self, handle, final: str, *, keep: str | None = None) -> None:
        final_path = Path(final)
        pattern = f".{final_path.name}.tram-*.tmp"
        for candidate in final_path.parent.glob(pattern):
            if keep is not None and str(candidate) == keep:
                continue
            try:
                candidate.unlink()
            except FileNotFoundError:
                continue

    def exists(self, handle, path: str) -> bool:
        return Path(path).exists()

    def append(self, handle, path: str, payload: bytes) -> None:
        with self._lock:
            fh = self._open_handles.get(path)
            if fh is None or getattr(fh, "closed", False):
                try:
                    fh = Path(path).open("ab")
                except FileNotFoundError:
                    root_key = str(self._root)
                    self._ensured_dirs.discard(root_key)
                    self._root.mkdir(parents=True, exist_ok=True)
                    self._ensured_dirs.add(root_key)
                    fh = Path(path).open("ab")
                self._open_handles[path] = fh
            fh.write(payload)
            fh.flush()

    def close_path(self, handle, path: str) -> None:
        with self._lock:
            fh = self._open_handles.pop(path, None)
        if fh is not None:
            try:
                fh.flush()
            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass

    def close_all(self, handle=None) -> None:
        with self._lock:
            handles = list(self._open_handles.values())
            self._open_handles.clear()
        for fh in handles:
            try:
                fh.flush()
            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass

    def __del__(self) -> None:
        try:
            self.close_all()
        except Exception:
            pass

    def write_bytes(self, handle, path: str, data: bytes) -> None:
        import tempfile

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def replace(self, handle, temp: str, final: str) -> None:
        self.close_path(handle, temp)
        self.close_path(handle, final)
        temp_path = Path(temp)
        final_path = Path(final)
        if not temp_path.exists():
            return
        if final_path.exists() and not self._overwrite:
            raise SinkError(f"File already exists and overwrite=false: {final_path}")
        # Atomic POSIX rename(2) — never unlink final_path ahead of replace().
        temp_path.replace(final_path)

    def remove(self, handle, path: str) -> None:
        self.close_path(handle, path)
        try:
            Path(path).unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    def fsync(self, handle, path: str) -> None:
        self.close_path(handle, path)
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def fsync_dir(self, handle, path: str) -> None:
        directory = os.path.dirname(path) or "."
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class SftpRollingBackend(RollingFileBackend):
    """SFTP adapter for :class:`RollingWriter` (``handle`` = SFTPClient)."""

    # Single-mode uses open(..., "wb") — SFTP always overwrites, so the
    # overwrite-guard never fires for this backend.
    overwrite = True

    def __init__(self, remote_path: str) -> None:
        self._remote_path = remote_path
        self._active_handle: object | None = None
        self._ensured_dirs: set[tuple[int, str]] = set()
        self._open_handles: dict[tuple[int, str], object] = {}
        self._lock = threading.RLock()

    def _reset_if_handle_changed(self, handle) -> None:
        if handle is not self._active_handle:
            old_handles = list(self._open_handles.values())
            self._open_handles.clear()
            self._ensured_dirs.clear()
            self._active_handle = handle
            for old_fh in old_handles:
                try:
                    old_fh.close()
                except Exception:
                    pass

    def join_root(self, rendered: str) -> str:
        import posixpath

        if not rendered or rendered.startswith("/") or "\\" in rendered:
            raise SinkError(f"Path traversal rejected: invalid SFTP filename '{rendered}'")
        root_norm = posixpath.normpath(self._remote_path or "/")
        joined = posixpath.normpath(posixpath.join(root_norm, rendered))
        if root_norm == ".":
            if joined == ".." or joined.startswith("../"):
                raise SinkError(f"Path traversal rejected: '{rendered}' escapes '{self._remote_path}'")
        elif root_norm == "/":
            if not joined.startswith("/"):
                raise SinkError(f"Path traversal rejected: '{rendered}' escapes '{self._remote_path}'")
        elif joined != root_norm and not joined.startswith(root_norm + "/"):
            raise SinkError(f"Path traversal rejected: '{rendered}' escapes '{self._remote_path}'")
        return joined

    def ensure_dir(self, handle) -> None:
        dir_key = (id(handle), self._remote_path)
        with self._lock:
            self._reset_if_handle_changed(handle)
            if dir_key in self._ensured_dirs:
                return
            try:
                handle.stat(self._remote_path)
            except FileNotFoundError:
                handle.mkdir(self._remote_path)
            self._ensured_dirs.add(dir_key)

    def temp_path(self, final: str, run_id: str) -> str:
        if "/" in final:
            directory, filename = final.rsplit("/", 1)
            return f"{directory}/.{filename}.tram-{run_id}.tmp"
        return f".{final}.tram-{run_id}.tmp"

    def cleanup_stale_temp(self, handle, final: str, *, keep: str | None = None) -> None:
        if "/" in final:
            directory, filename = final.rsplit("/", 1)
        else:
            directory, filename = "", final
        prefix = f".{filename}.tram-"
        suffix = ".tmp"
        listing_path = directory or "."
        try:
            names = handle.listdir(listing_path)
        except Exception:
            return
        for name in names:
            if not name.startswith(prefix) or not name.endswith(suffix):
                continue
            candidate = f"{directory}/{name}" if directory else name
            if keep is not None and candidate == keep:
                continue
            try:
                handle.remove(candidate)
            except Exception:
                continue

    def exists(self, handle, path: str) -> bool:
        try:
            handle.stat(path)
            return True
        except Exception:
            return False

    def append(self, handle, path: str, payload: bytes) -> None:
        key = (id(handle), path)
        with self._lock:
            self._reset_if_handle_changed(handle)
            fh = self._open_handles.get(key)
            if fh is None or getattr(fh, "closed", False):
                raw_fh = handle.open(path, "ab")
                enter_fn = getattr(raw_fh, "__enter__", None)
                fh = enter_fn() if callable(enter_fn) else raw_fh
                self._open_handles[key] = fh
            try:
                fh.write(payload)
                flush_fn = getattr(fh, "flush", None)
                if callable(flush_fn):
                    flush_fn()
            except Exception:
                self._open_handles.pop(key, None)
                try:
                    fh.close()
                except Exception:
                    pass
                raise

    def close_path(self, handle, path: str) -> None:
        key = (id(handle), path)
        with self._lock:
            fh = self._open_handles.pop(key, None)
        if fh is not None:
            try:
                flush_fn = getattr(fh, "flush", None)
                if callable(flush_fn):
                    flush_fn()
            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass

    def close_all(self, handle=None) -> None:
        with self._lock:
            if handle is None:
                handles = list(self._open_handles.values())
                self._open_handles.clear()
                self._ensured_dirs.clear()
                self._active_handle = None
            else:
                hid = id(handle)
                keys = [k for k in self._open_handles if k[0] == hid]
                handles = [self._open_handles.pop(k) for k in keys]
                self._ensured_dirs = {
                    k for k in self._ensured_dirs if k[0] != hid
                }
                if handle is self._active_handle:
                    self._active_handle = None
        for fh in handles:
            try:
                fh.close()
            except Exception:
                pass

    def write_bytes(self, handle, path: str, data: bytes) -> None:
        with handle.open(path, "wb") as fh:
            fh.write(data)

    def replace(self, handle, temp: str, final: str) -> None:
        self.close_path(handle, temp)
        self.close_path(handle, final)
        if hasattr(handle, "posix_rename"):
            handle.posix_rename(temp, final)
        else:
            try:
                handle.remove(final)
            except Exception:
                pass
            handle.rename(temp, final)

    def remove(self, handle, path: str) -> None:
        self.close_path(handle, path)
        try:
            handle.remove(path)
        except Exception:
            pass

    def fsync(self, handle, path: str) -> None:
        # The SFTP protocol has no fsync; paramiko cannot flush server-side
        # caches. Publication stays atomic (posix_rename), but server-side
        # durability is not asserted — the fsynced_local claim is limited.
        return None

    def fsync_dir(self, handle, path: str) -> None:
        return None


class RollingWriter:
    """Owns the roll/stage/partition state machine shared by LocalSink and
    SFTPSink (review E3): file-part bookkeeping, max_records/max_time/max_bytes
    rollover, staging temp files for record-safe serializers, and partition
    state per field-value key. Transport I/O goes through the *backend*."""

    def __init__(
        self,
        *,
        filename_template: str,
        file_mode: str,
        max_records: int | None,
        max_time: int | None,
        max_bytes: int | None,
        max_index: int,
        sink_name: str,
        logger: logging.Logger,
    ) -> None:
        self._filename_template = filename_template
        self._file_mode = file_mode
        self._max_records = max_records
        self._max_time = max_time
        self._max_bytes = max_bytes
        self._max_index = max_index
        self._sink_name = sink_name
        self._logger = logger
        self._states: dict[tuple[tuple[str, str], ...], FilePartState] = {}
        self._current_paths: dict[tuple[tuple[str, str], ...], str] = {}
        self._part_counters: dict[tuple[tuple[str, str], ...], int] = {}
        # Build in insertion order by (temp, final). Once publication starts we
        # keep the ordinary mutable manifest, including partial confirmations.
        self._manifests: dict[
            tuple[str, str, str], dict[tuple[str, str], StagedFileTarget] | PublicationManifest
        ] = {}
        self._lock = threading.RLock()
        # Fail-loud cap accounting (issue #77): per state key, how many past-cap
        # WRITE ATTEMPTS were counted (one 500-record flush past the cap counts
        # 1, not 500). Every past-cap write still raises so the executor never
        # counts a dropped record as written (records_out stays honest); this
        # counter exposes the total. Each per-key counter is reset when its
        # source unit finalizes, so close()'s total covers only units that have
        # not finalized yet.
        self._dropped_after_cap: dict[tuple[tuple[str, str], ...], int] = {}
        if self._file_mode == "append" and any(
            value is not None for value in (self._max_records, self._max_time, self._max_bytes)
        ):
            self._filename_template = ensure_rolling_token(
                self._filename_template,
                logger=self._logger,
                sink_name=self._sink_name,
            )
        # Pre-parse the effective template once so per-batch writes avoid
        # repeating string.Formatter.parse() and build_filename_vars().
        self._parsed_template: tuple[tuple[str, str | None, str | None, str | None], ...] = tuple(
            _FORMATTER.parse(self._filename_template)
        )
        self._state_key_fields: tuple[str, ...] = tuple(
            field_name
            for _, field_name, _, _ in self._parsed_template
            if field_name and field_name not in _ROLLING_TOKENS
        )
        self._static_state_key: tuple[tuple[str, str], ...] | None = (
            () if not self._state_key_fields else None
        )

    @property
    def filename_template(self) -> str:
        """Effective template (after ensure_rolling_token may have appended a
        ``{part}`` token). Exposed so sinks can mirror the legacy
        ``self.filename_template`` attribute the executor's partition logic
        reads (review E3)."""
        return self._filename_template

    @property
    def max_index(self) -> int:
        """Highest allowed file part index (issue #77 fail-loud accounting)."""
        return self._max_index

    @property
    def dropped_past_cap_total(self) -> int:
        """Total past-cap write attempts across the not-yet-finalized state keys.

        Each past-cap WRITE ATTEMPT (a 500-record flush past the cap counts 1,
        not 500) also raises, so the run records errors and never counts the
        record as written; this counter exposes the total for the run's final
        loud surface (issue #77). Counters are reset when their source unit
        finalizes, so the total under-reports across finalized units.
        """
        return sum(self._dropped_after_cap.values())

    def _next_path(
        self,
        backend: RollingFileBackend,
        meta: dict,
        *,
        now,
        state_key: tuple[tuple[str, str], ...],
    ) -> tuple[str, FilePartState]:
        part_index = self._part_counters.get(state_key, 0) + 1
        if part_index > self._max_index:
            # Fail-loud (issue #77): records past the cap are dropped — never
            # silently written — and every past-cap write raises so the run
            # carries an error and records_out never counts a dropped record.
            # Log the condition once per state key (no per-record log spam);
            # the raise message carries the running dropped count.
            self._dropped_after_cap[state_key] = self._dropped_after_cap.get(state_key, 0) + 1
            dropped = self._dropped_after_cap[state_key]
            if dropped == 1:
                self._logger.error(
                    "%s sink exceeded max_index=%d; records past the cap are "
                    "being skipped — increase max_index or adjust rollover "
                    "thresholds",
                    self._sink_name,
                    self._max_index,
                    extra={
                        "sink": self._sink_name,
                        "max_index": self._max_index,
                    },
                )
            raise SinkError(
                f"{self._sink_name} sink exceeded max_index={self._max_index}; "
                f"{dropped} record(s) past the cap skipped — increase max_index "
                "or adjust rollover thresholds"
            )
        self._part_counters[state_key] = part_index
        state = FilePartState(part_index=part_index, opened_at=now)
        filename = render_filename(
            self._filename_template,
            opened_at=state.opened_at,
            part_index=state.part_index,
            max_index=self._max_index,
            meta=meta,
            parsed_template=self._parsed_template,
        )
        return backend.join_root(filename), state

    def write(
        self,
        data: bytes,
        meta: dict,
        *,
        backend: RollingFileBackend,
        handle,
    ) -> str | None:
        """Write one chunk. Returns the destination path, or None when the
        payload was empty (nothing written, nothing to log)."""
        backend.ensure_dir(handle)
        serializer_type = str(meta.get("serializer_type", "json"))
        serializer_config = dict(meta.get("serializer_config", {}))
        record_count = int(meta.get("output_record_count", 0))
        now = utc_now()
        state_key = (
            self._static_state_key
            if self._static_state_key is not None
            else file_state_key(
                self._filename_template,
                meta=meta,
                parsed_template=self._parsed_template,
            )
        )
        stage_output = should_stage_file_output(meta, serializer_type)
        staged_source_key = source_unit_key(meta) if stage_output else None

        if self._file_mode == "append":
            state = self._states.get(state_key)
            current_path = self._current_paths.get(state_key)
            if should_roll(
                state,
                now=now,
                incoming_records=record_count,
                incoming_bytes=len(data),
                max_records=self._max_records,
                max_time=self._max_time,
                max_bytes=self._max_bytes,
            ):
                if current_path is not None:
                    backend.close_path(handle, current_path)
                self._states.pop(state_key, None)
                self._current_paths.pop(state_key, None)
                state = None
                current_path = None
            is_new_file = state is None or current_path is None
            if is_new_file:
                current_path, state = self._next_path(backend, meta, now=now, state_key=state_key)
                if stage_output:
                    final_path = current_path
                    current_path = backend.temp_path(
                        final_path,
                        str(meta.get("run_id", "") or "run"),
                    )
                    backend.cleanup_stale_temp(handle, final_path, keep=current_path)
                    self._add_staged_target(
                        staged_source_key,
                        StagedFileTarget(
                            state_key=state_key,
                            temp_path=current_path,
                            final_path=final_path,
                        ),
                    )
                self._current_paths[state_key] = current_path
                self._states[state_key] = state
            dest = current_path
            payload = prepare_payload_for_append(
                data,
                serializer_type=serializer_type,
                serializer_config=serializer_config,
                is_new_file=is_new_file,
            )
            if not payload:
                return None
            backend.append(handle, dest, payload)
            assert state is not None
            state.records_written += record_count
            state.bytes_written += len(payload)
            return dest

        dest, state = self._next_path(backend, meta, now=now, state_key=state_key)
        if stage_output:
            final_path = dest
            dest = backend.temp_path(final_path, str(meta.get("run_id", "") or "run"))
            backend.cleanup_stale_temp(handle, final_path, keep=dest)
            self._add_staged_target(
                staged_source_key,
                StagedFileTarget(
                    state_key=state_key,
                    temp_path=dest,
                    final_path=final_path,
                ),
            )
            existing = backend.exists(handle, dest)
            payload = prepare_payload_for_append(
                data,
                serializer_type=serializer_type,
                serializer_config=serializer_config,
                is_new_file=not existing,
            )
            if payload:
                backend.append(handle, dest, payload)
                state.records_written += record_count
                state.bytes_written += len(payload)
        else:
            if backend.exists(handle, dest) and not backend.overwrite:
                raise SinkError(f"File already exists and overwrite=false: {dest}")
            backend.write_bytes(handle, dest, data)
        self._states[state_key] = state
        self._current_paths[state_key] = dest
        return dest

    def _add_staged_target(
        self,
        source_key: tuple[str, str, str],
        target: StagedFileTarget,
    ) -> None:
        """Register *target* on the source unit's publication manifest."""
        state = self._manifests.get(source_key)
        if state is None:
            self._manifests[source_key] = {(target.temp_path, target.final_path): target}
        elif isinstance(state, PublicationManifest):
            # A failed publication can receive another registration before retry.
            state.add_target(target)
        else:
            state.setdefault((target.temp_path, target.final_path), target)

    def _publication_manifest(
        self, source_key: tuple[str, str, str]
    ) -> PublicationManifest | None:
        state = self._manifests.get(source_key)
        if state is None or isinstance(state, PublicationManifest):
            return state
        manifest = PublicationManifest(source_key=source_key, targets=list(state.values()))
        self._manifests[source_key] = manifest
        return manifest

    def has_staged_targets(self, source_key: tuple[str, str, str]) -> bool:
        """True when *source_key* has pending staged temp files. Lets sinks
        with connection costs skip finalize entirely (review E3)."""
        return bool(self._manifests.get(source_key))

    def finalize_source(
        self,
        source_key: tuple[str, str, str],
        *,
        backend: RollingFileBackend,
        handle,
        success: bool,
    ) -> None:
        """Publish (or discard) all staged temp files for one source unit.

        On ``success=True`` the unit's manifest is published idempotently
        (fsynced atomic rename, replace-or-verify). A failed rename raises and
        retains the manifest — with its already-confirmed finals and the
        recoverable staged temps — so a retry resumes the partial publication
        without truncating confirmed output. On ``success=False`` (abort) the
        unconfirmed staged temps are removed and the unit's bookkeeping is
        cleared; confirmed finals are never truncated.
        """
        if not success:
            self._discard_source(source_key, backend=backend, handle=handle)
            return
        self.publish_source(source_key, backend=backend, handle=handle)

    def publish_source(
        self,
        source_key: tuple[str, str, str],
        *,
        backend: RollingFileBackend,
        handle,
    ) -> None:
        """Publish one source unit's staged manifest (idempotent)."""
        manifest = self._publication_manifest(source_key)
        if manifest is None:
            return
        try:
            manifest.publish(backend=backend, handle=handle)
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(
                f"Error publishing {self._sink_name.lower()} sink output "
                f"for {source_key}: {exc}"
            ) from exc
        if manifest.complete:
            self._manifests.pop(source_key, None)
            self._clear_unit_bookkeeping(manifest)

    def publish_all(self, *, backend: RollingFileBackend, handle) -> None:
        """Publish every pending manifest — the sink commit barrier.

        Stops at the first failure so the caller can latch it; already-
        confirmed finals are never re-renamed or truncated, and manifests
        after the failure stay recoverable for a retry. Finally fsyncs any
        non-staged current output so the receipt is confirmed only after all
        written data is durable (fsynced_local tier).
        """
        with self._lock:
            backend.close_all(handle)
            for source_key in list(self._manifests):
                self.publish_source(source_key, backend=backend, handle=handle)
            for path in list(self._current_paths.values()):
                backend.fsync(handle, path)
                backend.fsync_dir(handle, path)

    def close(self, *, backend: RollingFileBackend, handle=None) -> None:
        """Close all cached backend file handles cleanly. Idempotent."""
        with self._lock:
            backend.close_all(handle)

    def _discard_source(
        self,
        source_key: tuple[str, str, str],
        *,
        backend: RollingFileBackend,
        handle,
    ) -> None:
        """Drop a source unit's staged temps (abort path). Confirmed finals
        are left in place — recovery must never truncate published output."""
        manifest = self._publication_manifest(source_key)
        if manifest is None:
            return
        self._manifests.pop(source_key)
        for target in manifest.ordered_targets:
            if target.final_path in manifest.confirmed:
                continue
            try:
                backend.remove(handle, target.temp_path)
            except Exception:
                pass
        self._clear_unit_bookkeeping(manifest)

    def _clear_unit_bookkeeping(self, manifest: PublicationManifest) -> None:
        """Reset per-state bookkeeping for a fully decided source unit."""
        for state_key in manifest.state_keys:
            self._states.pop(state_key, None)
            self._current_paths.pop(state_key, None)
            self._part_counters.pop(state_key, None)
            # Drop counter follows the part-counter lifecycle: a finalized
            # source unit starts a fresh cap budget (issue #77).
            self._dropped_after_cap.pop(state_key, None)
