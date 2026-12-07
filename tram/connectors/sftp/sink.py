"""SFTP sink connector — writes files to a remote SFTP server."""

from __future__ import annotations

import logging
import threading

from tram.connectors.config_utils import cfg_bool, cfg_int
from tram.connectors.file_sink_common import (
    RollingWriter,
    SftpRollingBackend,
    source_unit_key,
)
from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import (
    BaseSink,
    DeliveryTier,
    SinkCapability,
    SinkCommitReceipt,
)
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


@register_sink("sftp")
class SFTPSink(BaseSink):
    """Write data to a remote SFTP server.

    Filename is generated from a template supporting tokens:
    - ``{pipeline}``        — pipeline name (from meta or config)
    - ``{timestamp}``       — UTC file-open timestamp
    - ``{epoch}``          — UTC file-open epoch seconds
    - ``{epoch_m}`` / ``{epoch_ms}`` — UTC file-open epoch milliseconds
    - ``{part}`` / ``{index}`` — rolling file part number
    - ``{source_filename}`` — original source filename (from meta)

    Also accepts the rolling-file options from the ``sftp`` config schema
    (``file_mode``, ``max_records``, ``max_time``, ``max_bytes``,
    ``max_index``). ``max_index`` (default 99,999) is the highest allowed part
    index: streams consume one part per flush (one per ~500 records), and
    writes past the cap fail loudly (run error + skipped count) instead of
    silently dropping.

    The transport is opened once per run and reused across writes; it is
    closed by :meth:`close` (called by the executor after a run finishes). A
    write failure on a stale connection triggers exactly one reconnect before
    surfacing the error (review D7). Rolling/staging/partition bookkeeping is
    shared with LocalSink via :class:`RollingWriter` (review E3).

    Delivery capability (V18-01 contracts): ``fsynced_local`` — staged output
    is published with an atomic rename (``posix_rename``) before the commit
    receipt is confirmed. The SFTP protocol has no fsync, so server-side
    durability of the rename is not asserted (see :class:`SftpRollingBackend`).
    """

    # Frozen tier assignment (V18-01 §6): SFTP file publication is an atomic
    # rename over the staged temp. Not replay-safe: re-running a source unit
    # can emit a new file identity (e.g. timestamp tokens).
    delivery_capability = SinkCapability(tier=DeliveryTier.FSYNCED_LOCAL, replay_safe=False)

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.host: str = config["host"]
        self.port: int = cfg_int(config, "port", 22)
        self.username: str = config["username"]
        self.password: str | None = config.get("password")
        self.private_key_path: str | None = config.get("private_key_path")
        self.known_hosts_path: str | None = config.get("known_hosts_path") or config.get("known_hosts")
        self.strict_host_key_checking: bool = cfg_bool(
            config, "strict_host_key_checking", bool(self.known_hosts_path)
        )
        self.timeout: int = cfg_int(config, "timeout", 30)
        self.remote_path: str = config["remote_path"].rstrip("/")
        self._writer = RollingWriter(
            filename_template=config.get("filename_template", "{pipeline}_{timestamp}.bin"),
            file_mode=str(config.get("file_mode", "append")),
            max_records=config.get("max_records"),
            max_time=config.get("max_time"),
            max_bytes=config.get("max_bytes"),
            max_index=cfg_int(config, "max_index", 99999),
            sink_name="SFTP",
            logger=logger,
        )
        self._backend = SftpRollingBackend(self.remote_path)
        # Legacy attribute the executor's partition logic reads; reflects the
        # writer's effective template (review E3).
        self.filename_template = self._writer.filename_template
        # Run-scoped pooled connection (review D7): created on first use,
        # reused across writes/finalize, closed by close().
        self._transport = None
        self._sftp = None
        self._conn_lock = threading.Lock()
        self._latched_error: Exception | None = None

    def _connect(self):
        """Return the pooled (transport, sftp) pair, creating it on first use.

        The connection is cached for the sink's lifetime so chunk-heavy runs
        stop paying a full TCP + SSH handshake per write (review D7). Tests
        that patch ``_connect`` bypass the cache and keep working unchanged.
        """
        with self._conn_lock:
            if self._transport is not None and self._sftp is not None:
                return self._transport, self._sftp
            try:
                import paramiko
                hostkey = self._resolve_host_key(paramiko)
                transport = paramiko.Transport((self.host, self.port))
                transport.banner_timeout = self.timeout
                transport.auth_timeout = self.timeout
                if getattr(transport, "sock", None) is not None:
                    transport.sock.settimeout(self.timeout)
                connect_kwargs: dict = {"username": self.username}
                if hostkey is not None:
                    connect_kwargs["hostkey"] = hostkey
                if self.private_key_path:
                    key = self._load_private_key(paramiko, self.private_key_path)
                    transport.connect(pkey=key, **connect_kwargs)
                else:
                    transport.connect(password=self.password, **connect_kwargs)
                sftp = paramiko.SFTPClient.from_transport(transport)
            except SinkError:
                raise
            except Exception as exc:
                raise SinkError(f"SFTP connect failed to {self.host}:{self.port} — {exc}") from exc
            self._transport = transport
            self._sftp = sftp
            return transport, sftp

    @staticmethod
    def _load_private_key(paramiko, key_path: str):
        if hasattr(paramiko.PKey, "from_path"):
            return paramiko.PKey.from_path(key_path)
        for cls_name in ("Ed25519Key", "ECDSAKey", "RSAKey"):
            key_cls = getattr(paramiko, cls_name, None)
            if key_cls is None:
                continue
            try:
                return key_cls.from_private_key_file(key_path)
            except Exception:
                continue
        raise SinkError(f"Unsupported or unreadable SSH private key: {key_path}")

    def _resolve_host_key(self, paramiko):
        if not self.strict_host_key_checking:
            logger.warning(
                "SFTP connecting without strict host key verification",
                extra={"host": self.host, "port": self.port},
            )
            return None
        import os

        kh_path = self.known_hosts_path or os.path.expanduser("~/.ssh/known_hosts")
        if not os.path.isfile(kh_path):
            raise SinkError(f"SFTP known_hosts file not found: {kh_path}")
        host_keys = paramiko.HostKeys(kh_path)
        lookup_host = f"[{self.host}]:{self.port}" if self.port != 22 else self.host
        entry = host_keys.lookup(lookup_host) or host_keys.lookup(self.host)
        if not entry:
            raise SinkError(
                f"SFTP host key for '{self.host}:{self.port}' not found in {kh_path}"
            )
        return next(iter(entry.values()))

    def _disconnect(self) -> None:
        """Drop the pooled connection (if any). Idempotent — safe to call
        repeatedly and from close() (which the executor may call more than once)."""
        with self._conn_lock:
            for conn in (self._sftp, self._transport):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._sftp = None
            self._transport = None

    def write(self, data: bytes, meta: dict) -> None:
        try:
            _transport, sftp = self._connect()
            dest = self._writer.write(data, meta, backend=self._backend, handle=sftp)
        except SinkError:
            raise
        except Exception as exc:
            # Stale-connection guard (review D7): a pooled transport whose
            # session the server closed while idle fails mid-write. Drop it
            # and retry the write exactly once on a fresh connection.
            logger.warning(
                "SFTP write failed; reconnecting once",
                extra={"host": self.host, "error": str(exc)},
            )
            self._disconnect()
            try:
                _transport, sftp = self._connect()
                dest = self._writer.write(data, meta, backend=self._backend, handle=sftp)
            except SinkError:
                raise
            except Exception as exc2:
                raise SinkError(f"Error writing to SFTP {self.host}: {exc2}") from exc2
        if dest is not None:
            logger.info(
                "Wrote file to SFTP",
                extra={
                    "host": self.host,
                    "file": dest,
                    "bytes": len(data),
                },
            )

    def finalize_source(self, meta: dict, success: bool) -> None:
        source_key = source_unit_key(meta)
        if not self._writer.has_staged_targets(source_key):
            return
        try:
            _transport, sftp = self._connect()
            self._writer.finalize_source(source_key, backend=self._backend, handle=sftp, success=success)
        except SinkError:
            raise
        except Exception as exc:
            # Same stale-connection guard as write(): one reconnect attempt.
            logger.warning(
                "SFTP finalize failed; reconnecting once",
                extra={"host": self.host, "error": str(exc)},
            )
            self._disconnect()
            try:
                _transport, sftp = self._connect()
                self._writer.finalize_source(source_key, backend=self._backend, handle=sftp, success=success)
            except SinkError:
                raise
            except Exception as exc2:
                raise SinkError(f"Error finalizing SFTP sink output: {exc2}") from exc2

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Publish pending staged output (fsynced_local tier).

        The commit barrier publishes every pending publication manifest with an
        atomic rename before the receipt is confirmed. A publication failure is
        latched for :meth:`latched_error` and returned as an unconfirmed
        receipt; the manifest (with its confirmed finals and recoverable staged
        temps) survives for a retry.
        """
        try:
            _transport, sftp = self._connect()
            self._writer.publish_all(backend=self._backend, handle=sftp)
        except Exception as exc:
            # Same stale-connection guard as write()/finalize_source().
            logger.warning(
                "SFTP commit failed; reconnecting once",
                extra={"host": self.host, "error": str(exc)},
            )
            self._disconnect()
            try:
                _transport, sftp = self._connect()
                self._writer.publish_all(backend=self._backend, handle=sftp)
            except Exception as exc2:
                self._latched_error = exc2
                return SinkCommitReceipt(
                    sink_key="sftp",
                    tier=DeliveryTier.FSYNCED_LOCAL,
                    confirmed=False,
                    notes=f"publication failed: {exc2}",
                )
        return SinkCommitReceipt(
            sink_key="sftp",
            tier=DeliveryTier.FSYNCED_LOCAL,
            confirmed=True,
            notes="",
        )

    def latched_error(self) -> Exception | None:
        """Return (and clear) the first publication failure since the last check."""
        exc = self._latched_error
        self._latched_error = None
        return exc

    def close(self) -> None:
        """Release the pooled SFTP connection (review D7). Idempotent.

        Also logs the run's past-cap dropped total loudly (issue #77 fail-loud):
        the executor swallows close() failures, so this is a log surface, not a
        raise — the per-record SinkError raises already put the loss on the run
        result.
        """
        dropped = self._writer.dropped_past_cap_total
        if dropped > 0:
            logger.error(
                "SFTP sink dropped %d record(s) past max_index=%d this run — "
                "increase max_index or adjust rollover thresholds",
                dropped,
                self._writer.max_index,
            )
        self._disconnect()
