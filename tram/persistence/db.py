"""Persistence layer — SQLAlchemy Core backend, database-agnostic.

Supports any SQLAlchemy-compatible database via TRAM_DB_URL.
Falls back to SQLite at ~/.tram/tram.db (or TRAM_DB_PATH) when TRAM_DB_URL is unset.

Extras:
  pip install tram[postgresql]   # psycopg2-binary
  pip install tram[mysql]        # PyMySQL
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import orjson
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import IntegrityError

from tram.core.context import RunResult, RunStatus

logger = logging.getLogger(__name__)

# Review B9: bounded retries for the save_pipeline_version (name, version)
# race — the unique constraint converts a lost race into IntegrityError, and
# the retry mints a fresh version instead of failing the caller.
_VERSION_SAVE_RETRIES = 3


class TransformStateBudgetExceeded(Exception):
    """A transform-state write exceeded the frozen V18-01 §9 budgets
    (``TRAM_TRANSFORM_MAX_STATE_BYTES`` / ``TRAM_TRANSFORM_MAX_CARDINALITY``).

    The write is REJECTED with this reason — never silently truncated and never
    evicting un-emitted state (plan F: overflow pauses intake or fails
    undecided). The message names the budget that was exceeded and the actual
    size/cardinality observed.
    """


class StaleTransformStateGenerationError(Exception):
    """Raised when a fenced transform-state write carries a stale generation (< stored)."""

# SQLite busy timeout (milliseconds) applied to every new connection via
# PRAGMA. Without it, concurrent writers across APScheduler/API/stream threads
# hit "database is locked" under load (code review D5); the driver default of
# 5s is too short for bursty run-history writes. 30s gives contention a retry
# grace window without pinning a busy database.


def _count_transform_state_cardinality(state: dict) -> int:
    """Count inner state entries across stateful transform blobs.

    - ``counter_delta`` blobs map ``{identity_key: {"v": ..., "t": ...}}`` -> ``len(blob)``.
    - ``window_aggregate`` blobs carry ``{"max_ts": ..., "windows": {group: {win_end: ...}}}``
      -> sum of open ``(group, window)`` entries.
    - Flat/legacy key-value entries count as 1 each.
    """
    if not isinstance(state, dict):
        return 0
    total = 0
    for key, blob in state.items():
        if not isinstance(blob, dict):
            total += 1
            continue
        windows = blob.get("windows")
        if (
            (isinstance(key, str) and key.startswith("window_aggregate"))
            or (isinstance(windows, dict) and set(blob.keys()) <= {"max_ts", "windows"})
        ):
            if isinstance(windows, dict):
                total += sum(
                    len(group_windows) if isinstance(group_windows, dict) else 1
                    for group_windows in windows.values()
                )
        else:
            total += len(blob)
    return total

_SQLITE_BUSY_TIMEOUT_MS = 30_000
_PROCESSED_BATCH_CHUNK_SIZE = 500
_DB_URL_TOKEN_RE = re.compile(r"""[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'"<>)\]},;]+""")
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"((?:^|[?&])(?:password|passwd|pwd|sslpassword|token|access_token|secret|apikey|api_key)=)"
    r"([^&#\s]*)",
    re.IGNORECASE,
)


def _dumps_json_bytes(obj: object) -> bytes:
    """Serialize *obj* to UTF-8 JSON bytes using orjson with stdlib fallback."""
    try:
        return orjson.dumps(obj)
    except TypeError:
        return json.dumps(obj).encode("utf-8")


def _loads_json(raw: str | bytes) -> object:
    """Deserialize JSON from str/bytes using orjson with stdlib fallback."""
    try:
        return orjson.loads(raw)
    except Exception:
        return json.loads(raw)


def _redact_query_secrets(tail: str) -> str:
    """Redact sensitive query-string parameter values in *tail* (``?k=v#frag``)."""
    if "?" not in tail:
        return tail
    q_idx = tail.find("?")
    prefix = tail[:q_idx]
    rest = tail[q_idx:]
    frag_idx = rest.find("#")
    if frag_idx != -1:
        query, frag = rest[:frag_idx], rest[frag_idx:]
    else:
        query, frag = rest, ""
    return prefix + _SENSITIVE_QUERY_PARAM_RE.sub(r"\1***", query) + frag


def _redact_authority_password(url: str) -> str:
    """Redact the password in a URL authority up to the *last* ``@``.

    Handles unescaped ``@`` or ``:`` in passwords, empty usernames
    (``scheme://:secret@host``), and passwords containing ``/``.
    """
    sep_idx = url.find("://")
    if sep_idx == -1:
        return url
    scheme_prefix = url[: sep_idx + 3]
    remainder = url[sep_idx + 3 :]

    # Separate query/fragment before inspecting authority + path
    q_pos = remainder.find("?")
    h_pos = remainder.find("#")
    cut_positions = [pos for pos in (q_pos, h_pos) if pos != -1]
    if cut_positions:
        cut = min(cut_positions)
        head, tail = remainder[:cut], remainder[cut:]
    else:
        head, tail = remainder, ""

    if "@" in head:
        slash_idx = head.find("/")
        auth = head if slash_idx == -1 else head[:slash_idx]
        if "@" in auth:
            # Standard authority (including unescaped '@' in password):
            # split on the LAST '@' within the authority component.
            at_idx = auth.rfind("@")
        elif ":" in auth:
            # Password itself may contain '/': look for the last '@' in head.
            at_idx = head.rfind("@")
        else:
            at_idx = -1

        if at_idx != -1:
            userinfo = head[:at_idx]
            host_and_path = head[at_idx + 1 :]
            if ":" in userinfo:
                user, _pw = userinfo.split(":", 1)
                head = f"{user}:***@{host_and_path}"

    return scheme_prefix + head + _redact_query_secrets(tail)


def _redact_db_url(url: str) -> str:
    """Return *url* with any embedded password or query-string secret replaced by ``***``.

    Pre-redacts the authority up to the last ``@`` (handling unescaped ``@``,
    ``:``, ``/``, and empty usernames), then runs SQLAlchemy's
    ``make_url(...).render_as_string(hide_password=True)`` when parseable, and
    redacts sensitive query-string parameters. SQLite URLs pass through unchanged.
    """
    if not url or not isinstance(url, str):
        return str(url)
    if url.lower().startswith("sqlite"):
        return _redact_query_secrets(url)
    pre_redacted = _redact_authority_password(url)
    try:
        rendered = make_url(pre_redacted).render_as_string(hide_password=True)
    except Exception:
        rendered = pre_redacted
    return _redact_query_secrets(rendered)


def redact_db_text(message: str) -> str:
    """Redact any embedded database URL credentials and query secrets in *message*."""
    if not message or not isinstance(message, str):
        return str(message)
    return _DB_URL_TOKEN_RE.sub(lambda m: _redact_db_url(m.group(0)), message)


def _set_sqlite_busy_timeout(dbapi_connection, connection_record) -> None:
    """Install per-connection SQLite PRAGMAs on a freshly-opened connection.

    Registered as a SQLAlchemy ``connect`` event so pooled/recycled
    connections get the timeout too (review D5). ``PRAGMA journal_mode = WAL``
    is a persistent database-level setting and is applied once in
    ``_create_tables`` instead of on every connection checkout (P13).
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA foreign_keys = ON")
    finally:
        cursor.close()


# ── Engine factory ────────────────────────────────────────────────────────────


def _build_engine(url: str = "") -> Engine:
    """Build SQLAlchemy engine from an explicit URL, TRAM_DB_URL, or SQLite path fallback."""
    resolved = url or os.environ.get("TRAM_DB_URL", "")

    if resolved:
        # v1.8.0 (frozen V18-01 §3): SQLite and PostgreSQL are the only
        # supported dialects. A MySQL/MariaDB URL fails closed at engine
        # construction time with an explicit message — the v1.8 ledger DDL and
        # claim semantics are not portable to MySQL (TEXT PRIMARY KEY without a
        # key length, no INSERT ... ON CONFLICT DO NOTHING), and no third
        # dialect branch is added. Operators must migrate to PostgreSQL before
        # upgrading (docs/deployment.md).
        _scheme = resolved.split("://", 1)[0].lower()
        if _scheme.startswith(("mysql", "mariadb")):
            safe_url = _redact_db_url(resolved)
            raise RuntimeError(
                "Unsupported database dialect: TRAM_DB_URL points at MySQL/MariaDB "
                f"({safe_url!r}). v1.8.0 supports SQLite and PostgreSQL only — the "
                "manager execution ledger is not portable to MySQL. Migrate to "
                "PostgreSQL before upgrading (see docs/deployment.md)."
            )
        is_sqlite = resolved.startswith("sqlite")
        kwargs: dict = {}
        if is_sqlite:
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            kwargs["pool_pre_ping"] = True
            kwargs["pool_size"] = 5
            kwargs["max_overflow"] = 10
        try:
            engine = create_engine(resolved, **kwargs)
        except Exception as exc:
            safe_url = _redact_db_url(resolved)
            safe_err = redact_db_text(str(exc))
            raise RuntimeError(
                f"Failed to create database engine for {safe_url!r}: {safe_err}"
            ) from None
        if is_sqlite:
            event.listen(engine, "connect", _set_sqlite_busy_timeout)
        return engine

    # Fallback: SQLite at TRAM_DB_PATH (or default)
    raw = os.environ.get("TRAM_DB_PATH", "~/.tram/tram.db")
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False},
    )
    event.listen(engine, "connect", _set_sqlite_busy_timeout)
    return engine


# ── Schema migration ──────────────────────────────────────────────────────────


def _is_duplicate_column_error(exc: Exception) -> bool:
    """True when the exception is the dialect's 'column already exists' error.

    Only that error is ignorable in ``_add_column_if_missing`` — a locked or
    disk-full DB must surface loudly instead of being indistinguishable from
    "column exists" (code review B8). Message matching avoids hard driver
    imports (pymysql/psycopg2 may not be installed).
    """
    msg = str(exc).lower()
    return "duplicate column name" in msg or "duplicate column" in msg


def _is_duplicate_index_error(exc: Exception) -> bool:
    """True when the exception is the dialect's 'index already exists' error.

    MySQL has no ``CREATE INDEX IF NOT EXISTS``, so the unique-index migration
    for pre-existing databases is wrapped and only the duplicate-index error is
    ignored (review B9); anything else raises loudly (B8 philosophy).
    """
    msg = str(exc).lower()
    return (
        "already exists" in msg
        or "duplicate key name" in msg
        or "1061" in msg  # MySQL ER_DUP_KEYNAME
    )


def _add_column_if_missing(conn, dialect: str, table: str, column: str, typedef: str) -> None:
    """Add a column to an existing table, ignoring only the duplicate-column error."""
    if dialect == "postgresql":
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {typedef}"))
        return
    try:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {typedef}"))
    except Exception as exc:
        if _is_duplicate_column_error(exc):
            return  # column already exists (SQLite has no IF NOT EXISTS for ADD COLUMN)
        raise  # anything else (lock, disk full, ...) is loud — review B8


# ── v1.8.0 versioned migrations (frozen V18-01 §3) ───────────────────────────
#
# M1–M5 implement the frozen manager execution ledger contract. Every migration
# is idempotent, recorded in `schema_migrations`, and executed inside the same
# transaction as the rest of schema init — a crash midway rolls the whole block
# back, and re-running from a real v1.7 database re-applies cleanly (plan
# upgrade gate 1). The ledger tables live in `_create_tables`; the migration
# helpers below are shared by the schema-init path only.


def _migration_applied(conn, migration_id: str) -> bool:
    """True when *migration_id* is already recorded in schema_migrations."""
    row = conn.execute(
        text("SELECT 1 FROM schema_migrations WHERE migration_id = :migration_id"),
        {"migration_id": migration_id},
    ).fetchone()
    return row is not None


def _record_migration(conn, migration_id: str) -> None:
    """Record a completed migration. Runs in the same transaction as its DDL/data."""
    conn.execute(
        text(
            "INSERT INTO schema_migrations (migration_id, applied_at) "
            "VALUES (:migration_id, :applied_at)"
        ),
        {"migration_id": migration_id, "applied_at": datetime.now(UTC).isoformat()},
    )


def _apply_v180_migrations(conn, dialect: str) -> None:
    """Apply the v1.8.0 ledger migrations M1–M5 (frozen V18-01 §3).

    M1   six ledger tables + indexes (created in ``_create_tables`` above, but
         recorded here so the migration ledger is complete).
    M2   additive columns on legacy tables via ``_add_column_if_missing``.
    M3   desired-state backfill from ``registered_pipelines`` + stopped-flag.
    M4   run_intents backfill for in-flight ``queued_runs`` rows (flush 0 —
         lost flags are not invented).
    M5   transform_state generation/revision NULL-marking (legacy blobs hydrate
         under weaker semantics; V18-06 decides preserve/flush/reset).

    The block is executed inside ``_create_tables``' single transaction; each
    step is additionally idempotent so a re-run (record lost to a mid-way
    crash, or an upgrade gate exercising the migration twice) is a no-op.
    """
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            migration_id TEXT PRIMARY KEY NOT NULL,
            applied_at   TEXT NOT NULL
        )
    """))

    # M1 — ledger tables. DDL is `CREATE TABLE IF NOT EXISTS` (idempotent by
    # construction); the record makes the migration ledger complete.
    if not _migration_applied(conn, "M1"):
        _create_ledger_tables(conn)
        _record_migration(conn, "M1")

    # M2 — additive columns on legacy tables (frozen V18-01 §3).
    if not _migration_applied(conn, "M2"):
        _add_column_if_missing(conn, dialect, "run_history", "attempt_id", "TEXT")
        _add_column_if_missing(conn, dialect, "run_history", "generation", "INTEGER")
        _add_column_if_missing(conn, dialect, "run_history", "outcome", "TEXT")
        _add_column_if_missing(conn, dialect, "run_history", "disposition_json", "TEXT")
        _add_column_if_missing(conn, dialect, "queued_runs", "flush", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, dialect, "queued_runs", "requested_generation", "INTEGER")
        _add_column_if_missing(conn, dialect, "queued_runs", "schedule_type", "TEXT")
        _add_column_if_missing(conn, dialect, "queued_runs", "origin", "TEXT")
        _add_column_if_missing(conn, dialect, "queued_runs", "terminal_reason", "TEXT")
        _add_column_if_missing(conn, dialect, "transform_state", "generation", "INTEGER")
        _add_column_if_missing(conn, dialect, "transform_state", "revision", "INTEGER NOT NULL DEFAULT 0")
        _record_migration(conn, "M2")

    # M3 — desired-state backfill from registered_pipelines + stopped-flag
    # (drives boot order, plan D). Every registered pipeline gets a desired
    # row; a stopped or tombstoned pipeline is never desired-running. Deleted
    # rows keep the tombstone. `generation` starts at 1.
    if not _migration_applied(conn, "M3"):
        conn.execute(text("""
            INSERT INTO pipeline_desired_state
                (pipeline_name, desired_status, generation, config_version,
                 schedule_type, misfire_policy, deleted, stopped_reason, updated_at)
            SELECT
                rp.name,
                CASE WHEN rp.deleted = 1 OR rp.stopped = 1 THEN 'stopped' ELSE 'running' END,
                1,
                NULL,
                'manual',
                'coalesced_skip',
                rp.deleted,
                NULL,
                :now
            FROM registered_pipelines rp
            WHERE NOT EXISTS (
                SELECT 1 FROM pipeline_desired_state pds
                WHERE pds.pipeline_name = rp.name
            )
        """), {"now": datetime.now(UTC).isoformat()})
        _record_migration(conn, "M3")

    # M4 — run_intents backfill for in-flight queued_runs rows (queued or
    # dispatching; dispatched/expired are audit rows). origin is reconstructed
    # as 'queued' — these were queue-held manual runs; flush defaults to 0
    # because lost flags are not invented; requested_generation starts at 1
    # (V18-06 reconciles real generations).
    if not _migration_applied(conn, "M4"):
        conn.execute(text("""
            INSERT INTO run_intents
                (run_id, pipeline_name, origin, flush, requested_at, expires_at,
                 requested_generation, requested_config_version, yaml_snapshot,
                 schedule_type)
            SELECT
                qr.run_id,
                qr.pipeline_name,
                'queued',
                0,
                qr.requested_at,
                qr.expires_at,
                1,
                NULL,
                qr.yaml_snapshot,
                NULL
            FROM queued_runs qr
            WHERE qr.status IN ('queued', 'dispatching')
              AND NOT EXISTS (
                  SELECT 1 FROM run_intents ri WHERE ri.run_id = qr.run_id
              )
        """))
        _record_migration(conn, "M4")

    # M5 — transform_state NULL-marking: rows present at migration time are
    # legacy blobs (generation NULL, revision 0) that hydrate under weaker
    # semantics; the V18-06 config-state migration decides preserve/flush/reset.
    # M2's column adds already leave these values; the UPDATE normalises any
    # partial state and is a no-op when nothing needs marking.
    if not _migration_applied(conn, "M5"):
        conn.execute(text("""
            UPDATE transform_state SET generation = NULL, revision = 0
             WHERE generation IS NOT NULL OR revision != 0
        """))
        _record_migration(conn, "M5")


def _create_ledger_tables(conn) -> None:
    """M1: the six frozen manager execution ledger tables + indexes.

    DDL is written once, portable across SQLite and PostgreSQL (frozen
    V18-01 §3). Timestamps stay TEXT ISO-8601 UTC per the existing convention.
    """
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS pipeline_desired_state (
            pipeline_name  TEXT PRIMARY KEY NOT NULL,
            desired_status  TEXT NOT NULL CHECK (desired_status IN ('running','stopped')),
            generation      INTEGER NOT NULL DEFAULT 1,
            config_version  INTEGER,
            schedule_type   TEXT NOT NULL DEFAULT 'manual',
            misfire_policy  TEXT NOT NULL DEFAULT 'coalesced_skip',
            deleted         INTEGER NOT NULL DEFAULT 0,        -- tombstone
            stopped_reason  TEXT,
            updated_at      TEXT NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS run_intents (
            run_id              TEXT PRIMARY KEY NOT NULL,
            pipeline_name       TEXT NOT NULL,
            origin              TEXT NOT NULL CHECK (origin IN ('manual','scheduled','recovery','queued')),
            flush               INTEGER NOT NULL DEFAULT 0,
            requested_at        TEXT NOT NULL,
            expires_at          TEXT,
            requested_generation INTEGER NOT NULL,
            requested_config_version INTEGER,
            yaml_snapshot       TEXT,                -- claimed dispatch snapshot
            schedule_type       TEXT,
            final_outcome       TEXT CHECK (final_outcome IN
                            ('success','partial','failed','aborted','expired','superseded')),
            final_attempt_id    TEXT,
            resolved_at         TEXT
        )
    """))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_ri_pipeline ON run_intents(pipeline_name, requested_at)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_ri_expires ON run_intents(expires_at)"
    ))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS execution_attempts (
            attempt_id      TEXT PRIMARY KEY NOT NULL,
            run_id          TEXT NOT NULL,
            pipeline_name   TEXT NOT NULL,
            ordinal         INTEGER NOT NULL,
            generation      INTEGER NOT NULL,
            slot_id         TEXT NOT NULL DEFAULT '',
            worker_id       TEXT,
            worker_session  TEXT,
            fence_token     TEXT NOT NULL,
            state           TEXT NOT NULL CHECK (state IN
                        ('claimed','dispatching','running','stopping','unknown','terminal')),
            dispatch_sent_at TEXT,
            accepted_at     TEXT,
            started_at      TEXT,
            finished_at     TEXT,
            uncertainty_reason TEXT,
            cancel_reason   TEXT,
            result_json     TEXT,
            UNIQUE (run_id, ordinal)
        )
    """))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_ea_state ON execution_attempts(state)"
    ))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_ea_run ON execution_attempts(run_id)"
    ))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS execution_guards (
            guard_key   TEXT PRIMARY KEY NOT NULL,   -- pipeline_name (batch) or slot_id (stream)
            guard_kind  TEXT NOT NULL CHECK (guard_kind IN ('batch','stream_slot')),
            run_id      TEXT,
            attempt_id  TEXT,
            generation  INTEGER,
            acquired_at TEXT
        )
    """))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS delivery_checkpoints (
            checkpoint_id  TEXT PRIMARY KEY NOT NULL,
            pipeline_name  TEXT NOT NULL,
            generation     INTEGER NOT NULL,
            attempt_id     TEXT NOT NULL,
            run_id         TEXT NOT NULL,
            source_unit    TEXT NOT NULL,            -- replay identity
            frontier_json  TEXT NOT NULL,
            frontier_seq   INTEGER NOT NULL,         -- comparable scalar: committed offset (Kafka), unit position (files)
            sink_receipts  TEXT NOT NULL,            -- per-sink {sink_key, tier, confirmed}
            state_revision INTEGER NOT NULL,
            committed_at   TEXT NOT NULL,
            UNIQUE (pipeline_name, source_unit)
        )
    """))
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS lifecycle_operations (
            operation_id  TEXT PRIMARY KEY NOT NULL,
            pipeline_name TEXT NOT NULL,
            op_kind       TEXT NOT NULL,              -- stop|restart|update|delete|drain|force_release|boot_adopt|trigger
            state         TEXT NOT NULL CHECK (state IN ('pending','complete','failed')),
            attempt_id    TEXT,
            detail        TEXT,
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL
        )
    """))


def _create_tables(engine: Engine) -> None:
    """Idempotent schema setup: create tables + apply column migrations."""
    dialect = engine.dialect.name
    if dialect == "sqlite":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as wal_conn:
            wal_conn.execute(text("PRAGMA journal_mode = WAL"))

    # pipeline_versions.id uses TEXT UUID (portable across all backends)
    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS pipeline_versions (
                id           TEXT PRIMARY KEY NOT NULL,
                name         TEXT NOT NULL,
                version      INTEGER NOT NULL,
                yaml_content TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                is_active    INTEGER NOT NULL DEFAULT 1,
                UNIQUE (name, version)
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS run_history (
                run_id          TEXT PRIMARY KEY,
                pipeline_name   TEXT NOT NULL,
                status          TEXT NOT NULL,
                started_at      TEXT NOT NULL,
                finished_at     TEXT NOT NULL,
                records_in      INTEGER NOT NULL DEFAULT 0,
                records_out     INTEGER NOT NULL DEFAULT 0,
                records_skipped INTEGER NOT NULL DEFAULT 0,
                bytes_in        INTEGER NOT NULL DEFAULT 0,
                bytes_out       INTEGER NOT NULL DEFAULT 0,
                error           TEXT,
                node_id         TEXT NOT NULL DEFAULT '',
                dlq_count       INTEGER NOT NULL DEFAULT 0
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS alert_state (
                pipeline_name   TEXT NOT NULL,
                rule_name       TEXT NOT NULL,
                last_alerted_at TEXT NOT NULL,
                PRIMARY KEY (pipeline_name, rule_name)
            )
        """))

        # Indexes
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_pv_name ON pipeline_versions(name)"
        ))
        # Review B9: unique (name, version) so two concurrent saves can never
        # mint the same version number (SELECT MAX + INSERT race). Fresh
        # databases get the UNIQUE constraint inline in CREATE TABLE; existing
        # databases get the unique index here. "Already exists" is the only
        # ignorable failure (MySQL has no CREATE INDEX IF NOT EXISTS).
        #
        # A legacy database that ALREADY holds two rows with the same
        # (name, version) — exactly the corruption the pre-B9 race could
        # produce — would make the CREATE UNIQUE INDEX fail with an
        # IntegrityError and crash TramDB init (manager cannot boot after
        # upgrade). Dedup first, idempotently: for each (name, version) group
        # keep the newest row (created_at, then id as the deterministic
        # tiebreak) and delete the losers — the table is insert-only version
        # history, so stale duplicates are safe to drop. If any row of a
        # group was active, the survivor stays active so the "one active
        # version" invariant holds. Clean databases have no groups with more
        # than one row, so this is a no-op (a cheap COUNT probe gates it).
        _dup_groups = conn.execute(text("""
            SELECT COUNT(*) FROM (
                SELECT name, version FROM pipeline_versions
                GROUP BY name, version HAVING COUNT(*) > 1
            ) AS dup_groups
        """)).scalar()
        if _dup_groups:
            conn.execute(text("""
                UPDATE pipeline_versions
                SET is_active = 1
                WHERE id IN (
                    SELECT ranked.id
                    FROM (
                        SELECT
                            id,
                            name,
                            version,
                            ROW_NUMBER() OVER (
                                PARTITION BY name, version
                                ORDER BY created_at DESC, id DESC
                            ) AS rn
                        FROM pipeline_versions
                    ) AS ranked
                    WHERE ranked.rn = 1
                      AND EXISTS (
                          SELECT 1
                          FROM pipeline_versions AS p_act
                          WHERE p_act.name = ranked.name
                            AND p_act.version = ranked.version
                            AND p_act.is_active = 1
                      )
                )
            """))
            conn.execute(text("""
                DELETE FROM pipeline_versions
                WHERE id IN (
                    SELECT id FROM (
                        SELECT id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY name, version
                                   ORDER BY created_at DESC, id DESC
                               ) AS rn
                        FROM pipeline_versions
                    ) AS ranked
                    WHERE rn > 1
                )
            """))
        try:
            if dialect in ("sqlite", "postgresql"):
                conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_pv_name_version "
                    "ON pipeline_versions(name, version)"
                ))
            else:
                conn.execute(text(
                    "CREATE UNIQUE INDEX uq_pv_name_version "
                    "ON pipeline_versions(name, version)"
                ))
        except Exception as exc:
            if not _is_duplicate_index_error(exc):
                raise
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_rh_pipeline ON run_history(pipeline_name)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_rh_status ON run_history(status)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_rh_started ON run_history(started_at)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_rh_pipeline_finished "
            "ON run_history(pipeline_name, finished_at DESC)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_rh_finished "
            "ON run_history(finished_at DESC)"
        ))

        # v0.9.0: processed-file tracking for batch file sources
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS processed_files (
                pipeline_name  TEXT NOT NULL,
                source_key     TEXT NOT NULL,
                filepath       TEXT NOT NULL,
                processed_at   TEXT NOT NULL,
                PRIMARY KEY (pipeline_name, source_key, filepath)
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_pf_lookup "
            "ON processed_files(pipeline_name, source_key)"
        ))

        # v1.1.0: user password overrides (DB takes precedence over TRAM_AUTH_USERS env var)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS user_passwords (
                username    TEXT PRIMARY KEY NOT NULL,
                password_hash TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """))

        # v1.1.2: API-registered pipeline persistence (shared across cluster nodes)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS registered_pipelines (
                name        TEXT PRIMARY KEY NOT NULL,
                yaml_text   TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                deleted     INTEGER NOT NULL DEFAULT 0
            )
        """))

        # v1.1.4: generic key-value settings store (AI config, etc.)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS settings (
                key        TEXT PRIMARY KEY NOT NULL,
                value      TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS broadcast_placements (
                placement_group_id TEXT PRIMARY KEY NOT NULL,
                pipeline_name      TEXT NOT NULL,
                slots_json         TEXT NOT NULL,
                target_count       TEXT NOT NULL,
                started_at         TEXT NOT NULL,
                status             TEXT NOT NULL,
                stopped_at         TEXT
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_bp_pipeline ON broadcast_placements(pipeline_name)"
        ))

        # v1.4.0 (E.2 / GH #21): queued manual runs — DB-backed queue for
        # no-capacity manual triggers. Broadcast-placement conventions: TEXT
        # columns, ISO-8601 UTC timestamps, idempotent DDL. Terminal rows
        # (dispatched/expired) are kept for audit; read paths filter on status.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS queued_runs (
                run_id        TEXT PRIMARY KEY NOT NULL,
                pipeline_name TEXT NOT NULL,
                yaml_snapshot TEXT NOT NULL,
                status        TEXT NOT NULL,
                requested_at  TEXT NOT NULL,
                expires_at    TEXT NOT NULL,
                dispatched_at TEXT
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_qr_pipeline ON queued_runs(pipeline_name)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_qr_status ON queued_runs(status)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_qr_status_req "
            "ON queued_runs(status, requested_at)"
        ))

        # F.1 (GH #W-5.1): durable transform-state blobs — one row per pipeline
        # holding a JSON blob of every stateful transform's state, keyed by a
        # stable state_key (transform type + position in the transforms list).
        # Write rate is one row per pipeline per tick (see design §3.2a).
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS transform_state (
                pipeline_name TEXT PRIMARY KEY NOT NULL,
                state_json    TEXT NOT NULL,           -- {state_key: transform-specific blob}
                config_sha256 TEXT NOT NULL,           -- D.2 §6.1 convention
                updated_at    TEXT NOT NULL,
                updated_by    TEXT NOT NULL            -- run_id (audit)
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_ts_updated ON transform_state(updated_at)"
        ))

        # v1.4.1 (A10): AI-audit append-only log — one row per AI call when
        # TRAM_AI_AUDIT is on. Not upserted: every call inserts a fresh UUID,
        # rows are never updated or deleted (append-only audit trail).
        # schema_version (v1.4.3, Issue #24): the content hash of SCHEMA_FIELDS
        # the prompt was built against — makes each row attributable to the
        # exact schema knowledge that produced the call.
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS ai_usage (
                id              TEXT PRIMARY KEY NOT NULL,
                ts              TEXT NOT NULL,
                mode            TEXT NOT NULL,
                client          TEXT NOT NULL,
                provider        TEXT NOT NULL,
                model           TEXT NOT NULL,
                tokens_in       INTEGER,
                tokens_out      INTEGER,
                ok              INTEGER NOT NULL DEFAULT 1,
                schema_version  TEXT
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_au_ts ON ai_usage(ts)"
        ))

        # v1.11.1 (GH #68): DB-backed manager HA leader election leases
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS manager_leases (
                cluster_key    TEXT PRIMARY KEY NOT NULL,
                holder_id      TEXT NOT NULL,
                fencing_epoch  INTEGER NOT NULL DEFAULT 1,
                acquired_at    TEXT NOT NULL,
                expires_at     TEXT NOT NULL
            )
        """))

        # v1.11.1 (GH #62): Cron & run alert evaluation history
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS alert_evaluations (
                id             TEXT PRIMARY KEY NOT NULL,
                pipeline_name  TEXT NOT NULL,
                rule_name      TEXT NOT NULL,
                trigger_type   TEXT NOT NULL DEFAULT 'run',
                matched        INTEGER NOT NULL DEFAULT 0,
                fired          INTEGER NOT NULL DEFAULT 0,
                details_json   TEXT,
                evaluated_at   TEXT NOT NULL
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_ae_pipeline_ts "
            "ON alert_evaluations(pipeline_name, evaluated_at)"
        ))

        # v1.11.2 (GH #63): Scoped RBAC API keys
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS api_keys (
                name               TEXT PRIMARY KEY NOT NULL,
                key_prefix         TEXT NOT NULL,
                key_hash           TEXT NOT NULL UNIQUE,
                role               TEXT NOT NULL DEFAULT 'viewer',
                allowed_pipelines  TEXT,
                created_by         TEXT,
                created_at         TEXT NOT NULL,
                expires_at         TEXT,
                last_used_at       TEXT,
                revoked            INTEGER NOT NULL DEFAULT 0,
                revoked_at         TEXT
            )
        """))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_api_keys_hash "
            "ON api_keys(key_hash)"
        ))

        # v1.11.2 (GH #63): Immutable mutating-endpoint audit log
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id             TEXT PRIMARY KEY NOT NULL,
                timestamp      TEXT NOT NULL,
                actor          TEXT NOT NULL,
                role           TEXT NOT NULL,
                method         TEXT NOT NULL,
                path           TEXT NOT NULL,
                resource_type  TEXT NOT NULL,
                resource_id    TEXT,
                status_code    INTEGER NOT NULL,
                request_id     TEXT,
                summary_json   TEXT
            )
        """))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_ts "
            "ON audit_log(timestamp)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_actor "
            "ON audit_log(actor, timestamp)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_audit_log_resource "
            "ON audit_log(resource_type, resource_id, timestamp)"
        ))

        # v0.7.0 column migrations: add new columns to existing databases
        _add_column_if_missing(conn, dialect, "run_history", "node_id", "TEXT NOT NULL DEFAULT ''")
        _add_column_if_missing(conn, dialect, "run_history", "dlq_count", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, dialect, "run_history", "bytes_in", "INTEGER NOT NULL DEFAULT 0")
        _add_column_if_missing(conn, dialect, "run_history", "bytes_out", "INTEGER NOT NULL DEFAULT 0")
        # v1.1.1: per-record error strings
        _add_column_if_missing(conn, dialect, "run_history", "errors_json", "TEXT")
        # v1.1.4: pause/resume support (kept for migration; superseded by 'stopped' in v1.2.0)
        _add_column_if_missing(conn, dialect, "registered_pipelines", "paused", "INTEGER NOT NULL DEFAULT 0")
        # v1.1.5: track whether pipeline was last saved by disk seed or API/UI
        _add_column_if_missing(conn, dialect, "registered_pipelines", "source", "TEXT NOT NULL DEFAULT 'api'")
        # v1.2.0: PipelineController — unified state machine
        # 'stopped': user explicitly stopped this pipeline; sync must NOT restart it
        #            replaces 'paused' (same semantics, clearer name)
        _add_column_if_missing(conn, dialect, "registered_pipelines", "stopped", "INTEGER NOT NULL DEFAULT 0")
        # v1.4.3 (Issue #24): schema identity on AI-audit rows — pre-existing
        # databases (v1.4.1/v1.4.2) get the column added; old rows stay NULL
        # (they predate the schema hash). The deployed /data/tram.db must not
        # break on upgrade.
        _add_column_if_missing(conn, dialect, "ai_usage", "schema_version", "TEXT")

        # v1.2.0 data migration: copy paused=1 → stopped=1 for existing rows
        try:
            conn.execute(text(
                "UPDATE registered_pipelines SET stopped = 1 WHERE paused = 1 AND stopped = 0"
            ))
        except Exception:
            pass  # paused column may not exist on fresh DBs

        # v1.8.0 (frozen V18-01 §3): manager execution ledger — M1..M5.
        # Same transaction as the legacy migrations above; every step is
        # idempotent and recorded in schema_migrations.
        _apply_v180_migrations(conn, dialect)


def _slot_matches_clause(dialect: str, check_run_id: bool) -> str:
    """SQL fragment verifying a placement slot's identity inside slots_json.

    Used as the WHERE guard of ``update_slot_run_id``'s conditional UPDATE so
    the write is keyed on the full slot identity (placement_group_id +
    worker_index, plus the expected current_run_id when provided) and fails
    (0 rows) when a concurrent writer already replaced the slot's run id
    (review A13 / plan D.1). slots_json is a JSON array of slot objects on all
    backends (column declared as TEXT), so each dialect needs its own
    extraction path.

    Note: only the SQLite branch is exercised by the test suite; the
    PostgreSQL and MySQL fragments follow each dialect's JSON semantics but
    are unverified against live servers (MySQL's number-vs-string binding
    in JSON_CONTAINS is the fragile spot).
    """
    if dialect == "postgresql":
        run_id_clause = "AND COALESCE(slot->>'current_run_id', '') = :expected_run_id" if check_run_id else ""
        return (
            "EXISTS ("
            "  SELECT 1 FROM jsonb_array_elements(broadcast_placements.slots_json::jsonb) AS slot"
            "  WHERE slot->>'worker_index' = CAST(:worker_index AS text)"
            f" {run_id_clause}"
            ")"
        )
    if dialect == "mysql":
        run_id_clause = ", 'current_run_id', :expected_run_id" if check_run_id else ""
        return (
            "JSON_CONTAINS("
            "  CAST(broadcast_placements.slots_json AS JSON),"
            f"  JSON_OBJECT('worker_index', :worker_index{run_id_clause})"
            ")"
        )
    # sqlite (the json1 extension ships with CPython's bundled sqlite3)
    run_id_clause = "AND COALESCE(json_extract(value, '$.current_run_id'), '') = :expected_run_id" if check_run_id else ""
    return (
        "EXISTS ("
        "  SELECT 1 FROM json_each(broadcast_placements.slots_json)"
        "  WHERE json_extract(value, '$.worker_index') = :worker_index"
        f" {run_id_clause}"
        ")"
    )


# ── TramDB ────────────────────────────────────────────────────────────────────


class TramDB:
    """Database persistence for TRAM — pipeline versions, run history, alert state."""

    def __init__(self, url: str = "", node_id: str = "") -> None:
        """
        Args:
            url: SQLAlchemy database URL. Falls back to TRAM_DB_URL env var,
                 then to SQLite at TRAM_DB_PATH (default ~/.tram/tram.db).
            node_id: Identifier for this daemon instance, stored in run_history.
        """
        self._engine = _build_engine(url)
        self._node_id = node_id
        _create_tables(self._engine)
        logger.debug(
            "TramDB initialised",
            extra={"dialect": self._engine.dialect.name, "node_id": node_id},
        )

    # ── Reusable upsert ────────────────────────────────────────────────────

    def _upsert(
        self,
        table: str,
        values: dict[str, object],
        key_columns: tuple[str, ...],
        update_columns: tuple[str, ...] | None = None,
    ) -> None:
        """Insert-or-update a single row, keyed on *key_columns*, across dialects.

        sqlite / postgresql : INSERT ... ON CONFLICT (keys) DO UPDATE SET col = excluded.col
        mysql               : INSERT ... ON DUPLICATE KEY UPDATE col = VALUES(col)
        other               : DELETE by key + INSERT, in one transaction (generic fallback)

        ``values`` maps column -> value for ALL columns (keys included).
        *update_columns* selects which non-key columns are written on conflict:
        ``None`` (default) updates all non-key columns; ``()`` degrades to
        insert-if-absent (DO NOTHING / INSERT IGNORE / plain insert that raises
        on duplicate for exotic dialects). Raises on failure (does not swallow —
        contrast parked B8).
        """
        dialect = self._engine.dialect.name
        columns = list(values)
        if update_columns is None:
            update_columns = tuple(c for c in columns if c not in key_columns)

        col_list = ", ".join(columns)
        placeholders = ", ".join(f":{c}" for c in columns)
        insert_sql = f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})"
        key_where = " AND ".join(f"{c} = :{c}" for c in key_columns)

        with self._engine.begin() as conn:
            if dialect == "mysql":
                if update_columns:
                    updates = ", ".join(f"{c} = VALUES({c})" for c in update_columns)
                    sql = f"{insert_sql} ON DUPLICATE KEY UPDATE {updates}"
                else:
                    sql = f"INSERT IGNORE INTO {table} ({col_list}) VALUES ({placeholders})"
                conn.execute(text(sql), values)
            elif dialect in ("sqlite", "postgresql"):
                conflict = ", ".join(key_columns)
                if update_columns:
                    updates = ", ".join(f"{c} = excluded.{c}" for c in update_columns)
                    sql = f"{insert_sql} ON CONFLICT ({conflict}) DO UPDATE SET {updates}"
                else:
                    sql = f"{insert_sql} ON CONFLICT ({conflict}) DO NOTHING"
                conn.execute(text(sql), values)
            elif update_columns:
                # Generic fallback: delete by key + insert, in one transaction.
                conn.execute(text(f"DELETE FROM {table} WHERE {key_where}"), values)
                conn.execute(text(insert_sql), values)
            else:
                # Generic fallback, insert-if-absent mode: no portable DO NOTHING;
                # a duplicate key surfaces as IntegrityError for the caller's
                # existing handling (mark_processed's try/except).
                conn.execute(text(insert_sql), values)

    # ── Health ─────────────────────────────────────────────────────────────

    def health_check(self) -> bool:
        """Execute SELECT 1 to verify DB connectivity. Returns True on success."""
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception as exc:
            logger.error("DB health check failed", extra={"error": str(exc)})
            return False

    # ── Run history ────────────────────────────────────────────────────────

    def save_run(self, result: RunResult) -> None:
        """Persist a RunResult. Silently ignores duplicate run_ids."""
        import json as _json
        try:
            with self._engine.begin() as conn:
                conn.execute(
                    text("""
                        INSERT INTO run_history
                          (run_id, pipeline_name, status, started_at, finished_at,
                           records_in, records_out, records_skipped, bytes_in, bytes_out,
                           error, node_id, dlq_count, errors_json, disposition_json)
                        VALUES
                          (:run_id, :pipeline_name, :status, :started_at, :finished_at,
                           :records_in, :records_out, :records_skipped, :bytes_in, :bytes_out,
                           :error, :node_id, :dlq_count, :errors_json, :disposition_json)
                    """),
                    {
                        "run_id": result.run_id,
                        "pipeline_name": result.pipeline_name,
                        "status": result.status.value,
                        "started_at": result.started_at.isoformat(),
                        "finished_at": result.finished_at.isoformat(),
                        "records_in": result.records_in,
                        "records_out": result.records_out,
                        "records_skipped": result.records_skipped,
                        "bytes_in": result.bytes_in,
                        "bytes_out": result.bytes_out,
                        "error": result.error,
                        "node_id": result.node_id or self._node_id,
                        "dlq_count": result.dlq_count,
                        "errors_json": _json.dumps(result.errors) if result.errors else None,
                        "disposition_json": _json.dumps({
                            "dlq_count": result.dlq_count,
                            "records_failed": result.records_failed,
                            "dlq_succeeded": result.dlq_succeeded,
                            "dlq_failed": result.dlq_failed,
                            "per_sink": result.disposition,
                            "spool": result.spool,
                        }),
                    },
                )
        except IntegrityError:
            logger.debug("Run %s already persisted — skipping duplicate", result.run_id)

    def get_runs(
        self,
        pipeline_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
        from_dt: datetime | None = None,
    ) -> list[RunResult]:
        """Return run history with optional filtering and pagination."""
        sql = "SELECT * FROM run_history WHERE 1=1"
        params: dict = {}

        if pipeline_name:
            sql += " AND pipeline_name = :pipeline_name"
            params["pipeline_name"] = pipeline_name
        if status:
            sql += " AND status = :status"
            params["status"] = status
        if from_dt:
            sql += " AND started_at >= :from_dt"
            params["from_dt"] = from_dt.isoformat()

        sql += " ORDER BY finished_at DESC LIMIT :limit OFFSET :offset"
        params["limit"] = limit
        params["offset"] = offset

        with self._engine.connect() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        return [self._row_to_run_result(r) for r in rows]

    def get_run(self, run_id: str) -> RunResult | None:
        """Fetch a single run by run_id."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM run_history WHERE run_id = :run_id"),
                {"run_id": run_id},
            ).mappings().fetchone()
        if row is None:
            return None
        return self._row_to_run_result(row)

    def _row_to_run_result(self, row) -> RunResult:
        import json as _json
        raw_errors = row.get("errors_json")
        try:
            errors = _json.loads(raw_errors) if raw_errors else []
        except Exception:
            errors = []
        try:
            accounting = _json.loads(row.get("disposition_json") or "{}")
        except (ValueError, TypeError):
            accounting = {}
        if not isinstance(accounting, dict):
            accounting = {}
        return RunResult(
            run_id=row["run_id"],
            pipeline_name=row["pipeline_name"],
            status=RunStatus(row["status"]),
            started_at=datetime.fromisoformat(row["started_at"]),
            finished_at=datetime.fromisoformat(row["finished_at"]),
            records_in=row["records_in"],
            records_out=row["records_out"],
            records_skipped=row["records_skipped"],
            bytes_in=row.get("bytes_in", 0) or 0,
            bytes_out=row.get("bytes_out", 0) or 0,
            error=row["error"],
            dlq_count=row.get("dlq_count", 0) or 0,
            node_id=row.get("node_id", "") or "",
            errors=errors,
            records_failed=int(accounting.get("records_failed") or 0),
            dlq_succeeded=int(accounting.get("dlq_succeeded") or 0),
            dlq_failed=int(accounting.get("dlq_failed") or 0),
            disposition=accounting.get("per_sink") or {},
            spool=accounting.get("spool") or {},
        )

    # ── Pipeline versions ──────────────────────────────────────────────────

    def save_pipeline_version(self, name: str, yaml_content: str) -> int:
        """Save a new pipeline version unless it matches the active version.

        Returns the active/new version number.

        Two processes sharing a database can race the ``MAX(version)+1``
        computation; the unique ``(name, version)`` constraint (review B9)
        turns that race into an ``IntegrityError``, which is retried with a
        fresh computation instead of surfacing as a 500.
        """
        for attempt in range(_VERSION_SAVE_RETRIES):
            try:
                return self._save_pipeline_version_once(name, yaml_content)
            except IntegrityError:
                if attempt >= _VERSION_SAVE_RETRIES - 1:
                    raise
                logger.warning(
                    "Pipeline version save raced another writer — retrying",
                    extra={"pipeline": name, "attempt": attempt + 1},
                )

    def _save_pipeline_version_once(self, name: str, yaml_content: str) -> int:
        with self._engine.begin() as conn:
            active = conn.execute(
                text(
                    "SELECT version, yaml_content FROM pipeline_versions "
                    "WHERE name = :name AND is_active = 1 ORDER BY version DESC LIMIT 1"
                ),
                {"name": name},
            ).mappings().fetchone()
            if active is not None and active["yaml_content"] == yaml_content:
                return int(active["version"])

            row = conn.execute(
                text("SELECT COALESCE(MAX(version), 0) FROM pipeline_versions WHERE name = :name"),
                {"name": name},
            ).scalar()
            next_version = (row or 0) + 1

            conn.execute(
                text("UPDATE pipeline_versions SET is_active = 0 WHERE name = :name"),
                {"name": name},
            )
            conn.execute(
                text("""
                    INSERT INTO pipeline_versions
                      (id, name, version, yaml_content, created_at, is_active)
                    VALUES (:id, :name, :version, :yaml_content, :created_at, 1)
                """),
                {
                    "id": str(uuid.uuid4()),
                    "name": name,
                    "version": next_version,
                    "yaml_content": yaml_content,
                    "created_at": datetime.now(UTC).isoformat(),
                },
            )
        return next_version

    def activate_pipeline_version(self, name: str, version: int) -> str:
        """Mark an existing version active and return its YAML content."""
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    "SELECT yaml_content FROM pipeline_versions "
                    "WHERE name = :name AND version = :version"
                ),
                {"name": name, "version": version},
            ).mappings().fetchone()
            if row is None:
                raise KeyError(f"Pipeline '{name}' version {version} not found")

            conn.execute(
                text("UPDATE pipeline_versions SET is_active = 0 WHERE name = :name"),
                {"name": name},
            )
            conn.execute(
                text(
                    "UPDATE pipeline_versions SET is_active = 1 "
                    "WHERE name = :name AND version = :version"
                ),
                {"name": name, "version": version},
            )
        return row["yaml_content"]

    def get_pipeline_versions(self, name: str) -> list[dict]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT id, name, version, created_at, is_active "
                    "FROM pipeline_versions WHERE name = :name ORDER BY version DESC"
                ),
                {"name": name},
            ).mappings().fetchall()
        return [dict(r) for r in rows]

    def get_pipeline_version(self, name: str, version: int) -> str:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT yaml_content FROM pipeline_versions "
                    "WHERE name = :name AND version = :version"
                ),
                {"name": name, "version": version},
            ).mappings().fetchone()
        if row is None:
            raise KeyError(f"Pipeline '{name}' version {version} not found")
        return row["yaml_content"]

    def get_latest_version(self, name: str) -> str:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT yaml_content FROM pipeline_versions "
                    "WHERE name = :name AND is_active = 1"
                ),
                {"name": name},
            ).mappings().fetchone()
        if row is None:
            raise KeyError(f"No active version found for pipeline '{name}'")
        return row["yaml_content"]

    # ── Alert cooldown state ───────────────────────────────────────────────

    def get_alert_cooldown(self, pipeline_name: str, rule_name: str) -> datetime | None:
        """Return the last-alerted datetime for a rule, or None if never alerted."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT last_alerted_at FROM alert_state "
                    "WHERE pipeline_name = :pn AND rule_name = :rn"
                ),
                {"pn": pipeline_name, "rn": rule_name},
            ).mappings().fetchone()
        if row is None:
            return None
        return datetime.fromisoformat(row["last_alerted_at"])

    def set_alert_cooldown(self, pipeline_name: str, rule_name: str, dt: datetime) -> None:
        """Upsert the last-alerted timestamp for a rule."""
        self._upsert(
            "alert_state",
            {
                "pipeline_name": pipeline_name,
                "rule_name": rule_name,
                "last_alerted_at": dt.isoformat(),
            },
            key_columns=("pipeline_name", "rule_name"),
        )

    def record_alert_evaluation(
        self,
        pipeline_name: str,
        rule_name: str,
        *,
        trigger_type: str = "run",
        matched: bool = False,
        fired: bool = False,
        details: dict | None = None,
        evaluated_at: datetime | None = None,
    ) -> str:
        """Persist an alert rule evaluation event and return its ID."""
        eval_id = str(uuid.uuid4())
        ts = (evaluated_at or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")
        with self._engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO alert_evaluations
                        (id, pipeline_name, rule_name, trigger_type, matched, fired, details_json, evaluated_at)
                    VALUES
                        (:id, :pn, :rn, :tt, :matched, :fired, :details_json, :evaluated_at)
                """),
                {
                    "id": eval_id,
                    "pn": pipeline_name,
                    "rn": rule_name,
                    "tt": trigger_type,
                    "matched": 1 if matched else 0,
                    "fired": 1 if fired else 0,
                    "details_json": json.dumps(details) if details is not None else None,
                    "evaluated_at": ts,
                },
            )
        return eval_id

    def get_alert_evaluations(
        self,
        pipeline_name: str | None = None,
        rule_name: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """Return recent alert evaluation records ordered newest first."""
        sql = (
            "SELECT id, pipeline_name, rule_name, trigger_type, matched, fired, "
            "details_json, evaluated_at FROM alert_evaluations WHERE 1=1"
        )
        params: dict = {"limit": limit}
        if pipeline_name is not None:
            sql += " AND pipeline_name = :pn"
            params["pn"] = pipeline_name
        if rule_name is not None:
            sql += " AND rule_name = :rn"
            params["rn"] = rule_name
        sql += " ORDER BY evaluated_at DESC LIMIT :limit"
        with self._engine.connect() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        result = []
        for row in rows:
            details = None
            if row["details_json"]:
                try:
                    details = json.loads(row["details_json"])
                except Exception:
                    details = None
            result.append({
                "id": row["id"],
                "pipeline_name": row["pipeline_name"],
                "rule_name": row["rule_name"],
                "trigger_type": row["trigger_type"],
                "matched": bool(row["matched"]),
                "fired": bool(row["fired"]),
                "details": details,
                "evaluated_at": row["evaluated_at"],
            })
        return result

    # ── Manager HA leader election leases (GH #68) ─────────────────────────

    @staticmethod
    def _lease_ts(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat(timespec="microseconds")

    def try_acquire_or_renew_lease(
        self,
        cluster_key: str,
        holder_id: str,
        ttl_seconds: int = 15,
        now: datetime | None = None,
    ) -> dict:
        """Atomically acquire or renew the manager HA lease for *cluster_key*.

        Compatible with both SQLite and PostgreSQL. When *now* is ``None``, uses
        dialect-specific DB-server-clock SQL expressions so clock skew between
        manager pods cannot steal an active lease (M2). Passing an explicit
        ``now: datetime`` preserves deterministic unit testing.

        Returns a dict with ``acquired`` (bool), ``cluster_key``, ``holder_id``,
        ``fencing_epoch``, ``acquired_at``, and ``expires_at``.
        """
        ttl = max(1, int(ttl_seconds))
        dialect = self._engine.dialect.name
        select_row_sql = text("""
            SELECT cluster_key, holder_id, fencing_epoch, acquired_at, expires_at
            FROM manager_leases WHERE cluster_key = :ck
        """)

        if now is not None:
            now_iso = self._lease_ts(now)
            exp_iso = self._lease_ts(now + timedelta(seconds=ttl))
            acq_expr = ":acq"
            exp_expr = ":exp"
            not_expired_cond = "expires_at >= :now_iso"
            expired_cond = "expires_at < :now_iso"
            base_params: dict[str, object] = {
                "ck": cluster_key,
                "hid": holder_id,
                "acq": now_iso,
                "exp": exp_iso,
                "now_iso": now_iso,
            }
        elif dialect == "postgresql":
            acq_expr = "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00')"
            exp_expr = (
                "to_char((NOW() + make_interval(secs => :ttl)) AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00')"
            )
            not_expired_cond = "CAST(expires_at AS timestamptz) >= NOW()"
            expired_cond = "CAST(expires_at AS timestamptz) < NOW()"
            base_params = {"ck": cluster_key, "hid": holder_id, "ttl": ttl}
        else:
            # SQLite (uses DB server clock via julianday('now') & strftime UTC)
            acq_expr = "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"
            exp_expr = "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '+' || :ttl || ' seconds')"
            not_expired_cond = "julianday(expires_at) >= julianday('now')"
            expired_cond = "julianday(expires_at) < julianday('now')"
            base_params = {"ck": cluster_key, "hid": holder_id, "ttl": ttl}

        with self._engine.begin() as conn:
            # 1. Hot path: renew in place if we are the current non-expired holder
            ren = conn.execute(
                text(f"""
                    UPDATE manager_leases
                    SET expires_at = {exp_expr}
                    WHERE cluster_key = :ck
                      AND holder_id = :hid
                      AND {not_expired_cond}
                """),
                base_params,
            )
            if ren.rowcount == 1:
                row = conn.execute(select_row_sql, {"ck": cluster_key}).mappings().one()
                return {"acquired": True, **dict(row)}

            # 2. Cold path: initial insert if no lease row exists yet
            ins = conn.execute(
                text(f"""
                    INSERT INTO manager_leases
                        (cluster_key, holder_id, fencing_epoch, acquired_at, expires_at)
                    VALUES (:ck, :hid, 1, {acq_expr}, {exp_expr})
                    ON CONFLICT (cluster_key) DO NOTHING
                """),
                base_params,
            )
            if ins.rowcount == 1:
                row = conn.execute(select_row_sql, {"ck": cluster_key}).mappings().one()
                return {"acquired": True, **dict(row)}

            # 3. Try taking over an expired lease (increments fencing_epoch)
            take = conn.execute(
                text(f"""
                    UPDATE manager_leases
                    SET holder_id = :hid,
                        fencing_epoch = fencing_epoch + 1,
                        acquired_at = {acq_expr},
                        expires_at = {exp_expr}
                    WHERE cluster_key = :ck
                      AND {expired_cond}
                """),
                base_params,
            )
            if take.rowcount == 1:
                row = conn.execute(select_row_sql, {"ck": cluster_key}).mappings().one()
                return {"acquired": True, **dict(row)}

            # 4. Another manager currently holds a valid lease
            row = conn.execute(select_row_sql, {"ck": cluster_key}).mappings().one()
            return {"acquired": False, **dict(row)}

    def release_lease(
        self,
        cluster_key: str,
        holder_id: str,
        now: datetime | None = None,
    ) -> bool:
        """Expire the lease held by *holder_id* on graceful shutdown without resetting fencing_epoch.

        When *now* is ``None``, uses dialect-specific DB-server-clock SQL expressions
        matching ``try_acquire_or_renew_lease`` so forward pod clock skew cannot delay
        immediate failover on graceful release (M2).
        """
        dialect = self._engine.dialect.name
        if now is not None:
            past_expr = ":past_iso"
            params: dict[str, object] = {
                "ck": cluster_key,
                "hid": holder_id,
                "past_iso": self._lease_ts(now - timedelta(seconds=1)),
            }
        elif dialect == "postgresql":
            past_expr = (
                "to_char((NOW() - INTERVAL '1 second') AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00')"
            )
            params = {"ck": cluster_key, "hid": holder_id}
        else:
            past_expr = "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '-1 second')"
            params = {"ck": cluster_key, "hid": holder_id}

        with self._engine.begin() as conn:
            res = conn.execute(
                text(f"""
                    UPDATE manager_leases
                    SET expires_at = {past_expr}
                    WHERE cluster_key = :ck
                      AND holder_id = :hid
                """),
                params,
            )
        return res.rowcount == 1

    def get_lease(self, cluster_key: str) -> dict | None:
        """Return the current lease row for *cluster_key*, or None."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT cluster_key, holder_id, fencing_epoch, acquired_at, expires_at
                    FROM manager_leases WHERE cluster_key = :ck
                """),
                {"ck": cluster_key},
            ).mappings().fetchone()
        return dict(row) if row is not None else None

    def validate_fencing_epoch(
        self,
        cluster_key: str,
        holder_id: str,
        fencing_epoch: int,
        now: datetime | None = None,
    ) -> bool:
        """Return True iff *holder_id* holds an unexpired lease at *fencing_epoch*."""
        now_iso = self._lease_ts(now or datetime.now(UTC))
        with self._engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT 1 FROM manager_leases
                    WHERE cluster_key = :ck
                      AND holder_id = :hid
                      AND fencing_epoch = :epoch
                      AND expires_at >= :now_iso
                """),
                {
                    "ck": cluster_key,
                    "hid": holder_id,
                    "epoch": fencing_epoch,
                    "now_iso": now_iso,
                },
            ).fetchone()
        return row is not None

    # ── Processed-file tracking (v0.9.0) ──────────────────────────────────

    def is_processed(self, pipeline_name: str, source_key: str, filepath: str) -> bool:
        """Return True if this file has already been processed by this pipeline."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("""
                    SELECT 1 FROM processed_files
                    WHERE pipeline_name = :pn AND source_key = :sk AND filepath = :fp
                """),
                {"pn": pipeline_name, "sk": source_key, "fp": filepath},
            ).fetchone()
        return row is not None

    def mark_processed(self, pipeline_name: str, source_key: str, filepath: str) -> None:
        """Record a file as successfully processed. Silently ignores duplicates."""
        now = datetime.now(UTC).isoformat()
        try:
            # update_columns=() → insert-if-absent (DO NOTHING / INSERT IGNORE).
            self._upsert(
                "processed_files",
                {
                    "pipeline_name": pipeline_name,
                    "source_key": source_key,
                    "filepath": filepath,
                    "processed_at": now,
                },
                key_columns=("pipeline_name", "source_key", "filepath"),
                update_columns=(),
            )
        except Exception as exc:
            logger.warning(
                "Failed to mark file as processed",
                extra={"pipeline": pipeline_name, "filepath": filepath, "error": str(exc)},
            )

    def get_processed_set(
        self,
        pipeline_name: str,
        source_key: str,
        filepaths: Iterable[str],
    ) -> set[str]:
        """Return the subset of *filepaths* already recorded as processed.

        Chunks ``IN (...)`` clauses at ``_PROCESSED_BATCH_CHUNK_SIZE`` (500)
        parameters so large batches stay well below SQLite's bind-variable limit
        while eliminating N+1 per-file lookups.
        """
        unique_paths = list(dict.fromkeys(filepaths))
        if not unique_paths:
            return set()
        found: set[str] = set()
        with self._engine.connect() as conn:
            for start in range(0, len(unique_paths), _PROCESSED_BATCH_CHUNK_SIZE):
                chunk = unique_paths[start : start + _PROCESSED_BATCH_CHUNK_SIZE]
                placeholders = ", ".join(f":fp_{i}" for i in range(len(chunk)))
                params: dict[str, object] = {"pn": pipeline_name, "sk": source_key}
                for i, fp in enumerate(chunk):
                    params[f"fp_{i}"] = fp
                rows = conn.execute(
                    text(
                        f"SELECT filepath FROM processed_files "
                        f"WHERE pipeline_name = :pn AND source_key = :sk "
                        f"AND filepath IN ({placeholders})"
                    ),
                    params,
                ).fetchall()
                found.update(row[0] for row in rows)
        return found

    filter_processed_batch = get_processed_set

    def mark_processed_many(
        self,
        pipeline_name: str,
        source_key: str,
        filepaths: Iterable[str],
    ) -> int:
        """Record multiple files as processed in a single batched transaction."""
        unique_paths = list(dict.fromkeys(filepaths))
        if not unique_paths:
            return 0
        now = datetime.now(UTC).isoformat()
        dialect = self._engine.dialect.name
        rows = [
            {"pn": pipeline_name, "sk": source_key, "fp": fp, "ts": now}
            for fp in unique_paths
        ]
        try:
            if dialect in ("sqlite", "postgresql"):
                with self._engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO processed_files "
                            "(pipeline_name, source_key, filepath, processed_at) "
                            "VALUES (:pn, :sk, :fp, :ts) "
                            "ON CONFLICT (pipeline_name, source_key, filepath) DO NOTHING"
                        ),
                        rows,
                    )
            else:
                for fp in unique_paths:
                    self._upsert(
                        "processed_files",
                        {
                            "pipeline_name": pipeline_name,
                            "source_key": source_key,
                            "filepath": fp,
                            "processed_at": now,
                        },
                        key_columns=("pipeline_name", "source_key", "filepath"),
                        update_columns=(),
                    )
        except Exception as exc:
            logger.warning(
                "Failed to batch-mark files as processed",
                extra={"pipeline": pipeline_name, "count": len(unique_paths), "error": str(exc)},
            )
            return 0
        return len(unique_paths)

    # ── User passwords ─────────────────────────────────────────────────────

    def get_password_hash(self, username: str) -> str | None:
        """Return the stored password hash for *username*, or None if not overridden."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT password_hash FROM user_passwords WHERE username = :u"),
                {"u": username},
            ).fetchone()
        return row[0] if row else None

    def has_password_users(self) -> bool:
        """Return True when at least one DB-backed browser-auth user exists."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT 1 FROM user_passwords LIMIT 1"),
            ).fetchone()
        return row is not None

    def set_password_hash(self, username: str, password_hash: str) -> None:
        """Upsert a password hash for *username*."""
        now = datetime.now(UTC).isoformat()
        self._upsert(
            "user_passwords",
            {"username": username, "password_hash": password_hash, "updated_at": now},
            key_columns=("username",),
        )

    # ── v1.2.0: stopped flag (replaces paused) ────────────────────────────

    def stop_pipeline(self, name: str) -> None:
        """Set stopped=1: pipeline will not be auto-restarted by sync or rebalance."""
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE registered_pipelines SET stopped = 1, updated_at = :now WHERE name = :name"),
                {"now": now, "name": name},
            )

    def start_pipeline_flag(self, name: str) -> None:
        """Clear stopped=0: pipeline is free to be scheduled again."""
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE registered_pipelines SET stopped = 0, updated_at = :now WHERE name = :name"),
                {"now": now, "name": name},
            )

    def is_pipeline_stopped(self, name: str) -> bool:
        """Return True if the pipeline has been explicitly stopped by the user."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT stopped FROM registered_pipelines WHERE name = :name AND deleted = 0"),
                {"name": name},
            ).fetchone()
        return bool(row[0]) if row else False

    def get_stopped_pipeline_names(self) -> list[str]:
        """Return names of non-deleted pipelines that are explicitly stopped."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name FROM registered_pipelines WHERE deleted = 0 AND stopped = 1")
            ).fetchall()
        return [r[0] for r in rows]

    def save_pipeline(self, name: str, yaml_text: str, source: str = "api") -> None:
        """Upsert a pipeline YAML into the shared registry (marks deleted=False).

        source: 'api'  — saved by the UI or REST API (user owns it; disk seed will not overwrite)
                'disk' — seeded from ConfigMap/filesystem (may be overwritten by later disk seed
                         as long as the user has never saved it via API/UI)
        """
        now = datetime.now(UTC).isoformat()
        # created_at is deliberately excluded from update_columns — it is set on
        # first insert and preserved across later saves (legacy behavior).
        self._upsert(
            "registered_pipelines",
            {
                "name": name,
                "yaml_text": yaml_text,
                "created_at": now,
                "updated_at": now,
                "deleted": 0,
                "source": source,
            },
            key_columns=("name",),
            update_columns=("yaml_text", "updated_at", "deleted", "source"),
        )

    def delete_pipeline(self, name: str) -> None:
        """Soft-delete a pipeline from the shared registry."""
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE registered_pipelines SET deleted = 1, updated_at = :now WHERE name = :name"),
                {"now": now, "name": name},
            )

    def get_pipeline_source(self, name: str) -> str | None:
        """Return the source ('disk' or 'api') of a pipeline, or None if not found."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT source FROM registered_pipelines WHERE name = :name AND deleted = 0"),
                {"name": name},
            ).fetchone()
        return row[0] if row else None

    def get_all_pipelines(self) -> list[tuple[str, str]]:
        """Return (name, yaml_text) for all non-deleted registered pipelines."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name, yaml_text FROM registered_pipelines WHERE deleted = 0 ORDER BY name")
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def get_deleted_pipeline_names(self) -> list[str]:
        """Return names of soft-deleted pipelines (used by sync to deregister)."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT name FROM registered_pipelines WHERE deleted = 1")
            ).fetchall()
        return [r[0] for r in rows]

    # ── Settings (v1.1.4) ─────────────────────────────────────────────────

    def get_setting(self, key: str) -> str | None:
        """Return the stored value for *key*, or None if not set."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT value FROM settings WHERE key = :k"),
                {"k": key},
            ).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Upsert a key-value setting."""
        now = datetime.now(UTC).isoformat()
        self._upsert(
            "settings",
            {"key": key, "value": value, "updated_at": now},
            key_columns=("key",),
        )

    def delete_setting(self, key: str) -> None:
        """Remove a setting, reverting to env-var / default."""
        with self._engine.begin() as conn:
            conn.execute(text("DELETE FROM settings WHERE key = :k"), {"k": key})

    # ── AI usage audit (v1.4.1, A10) ──────────────────────────────────────

    def append_ai_usage(
        self,
        ts: str,
        mode: str,
        client: str,
        provider: str,
        model: str,
        tokens_in: int | None,
        tokens_out: int | None,
        ok: bool,
        schema_version: str | None = None,
    ) -> None:
        """Append one AI-call audit row. Append-only: every call gets a fresh
        UUID, so nothing is ever updated or deleted. ``schema_version`` is the
        content hash of the connector schema the prompt was built against
        (Issue #24); None for callers/rows that predate the field."""
        with self._engine.begin() as conn:
            conn.execute(
                text("""
                    INSERT INTO ai_usage
                      (id, ts, mode, client, provider, model, tokens_in, tokens_out, ok, schema_version)
                    VALUES
                      (:id, :ts, :mode, :client, :provider, :model, :tokens_in, :tokens_out, :ok, :schema_version)
                """),
                {
                    "id": str(uuid.uuid4()),
                    "ts": ts,
                    "mode": mode,
                    "client": client,
                    "provider": provider,
                    "model": model,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "ok": 1 if ok else 0,
                    "schema_version": schema_version,
                },
            )

    def get_ai_usage(self, limit: int = 100) -> list[dict]:
        """Return the most recent AI-audit rows, newest first."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("""
                    SELECT id, ts, mode, client, provider, model, tokens_in, tokens_out, ok, schema_version
                    FROM ai_usage
                    ORDER BY ts DESC, id DESC
                    LIMIT :limit
                """),
                {"limit": limit},
            ).mappings().fetchall()
        return [dict(r) for r in rows]

    # ── Broadcast placements (v1.3.0) ────────────────────────────────────

    def save_broadcast_placement(
        self,
        placement_group_id: str,
        pipeline_name: str,
        slots: list[dict],
        target_count: str | int,
        status: str,
        started_at: datetime | None = None,
    ) -> None:
        now = (started_at or datetime.now(UTC)).isoformat()
        self._upsert(
            "broadcast_placements",
            {
                "placement_group_id": placement_group_id,
                "pipeline_name": pipeline_name,
                "slots_json": json.dumps(slots),
                "target_count": target_count,
                "started_at": now,
                "status": status,
                "stopped_at": None,
            },
            key_columns=("placement_group_id",),
        )

    def get_active_broadcast_placements(self) -> list[dict]:
        with self._engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT placement_group_id, pipeline_name, slots_json, target_count, started_at, status, stopped_at
                FROM broadcast_placements
                WHERE stopped_at IS NULL AND status NOT IN ('stopped', 'stopping')
                ORDER BY started_at
            """)).mappings().fetchall()
        placements = []
        for row in rows:
            placements.append({
                "placement_group_id": row["placement_group_id"],
                "pipeline_name": row["pipeline_name"],
                "slots": json.loads(row["slots_json"]),
                "target_count": row["target_count"],
                "started_at": datetime.fromisoformat(row["started_at"]),
                "status": row["status"],
                "stopped_at": datetime.fromisoformat(row["stopped_at"]) if row["stopped_at"] else None,
            })
        return placements

    def update_broadcast_placement_status(
        self,
        placement_group_id: str,
        status: str,
        slots: list[dict] | None = None,
    ) -> int:
        """Update broadcast placement status with state-transition CAS (M1).

        Once a placement has transitioned to ``'stopped'``, non-stopped status
        updates are rejected (0 rows updated) so a stale/re-promoted leader
        cannot resurrect a stopped placement. Returns the updated rowcount.
        """
        stopped_at = datetime.now(UTC).isoformat() if status == "stopped" else None
        sql = """
            UPDATE broadcast_placements
            SET status = :status,
                stopped_at = :stopped_at
        """
        params: dict[str, object] = {
            "placement_group_id": placement_group_id,
            "status": status,
            "stopped_at": stopped_at,
        }
        if slots is not None:
            sql += ", slots_json = :slots_json"
            params["slots_json"] = json.dumps(slots)
        sql += " WHERE placement_group_id = :placement_group_id"
        if status != "stopped":
            sql += " AND status != 'stopped' AND stopped_at IS NULL"
        with self._engine.begin() as conn:
            result = conn.execute(text(sql), params)
        return result.rowcount

    def deactivate_other_placements(self, pipeline_name: str, keep_placement_group_id: str) -> int:
        """Mark every other active placement row for a pipeline as stopped.

        Enforces the one-active-row-per-pipeline invariant (§7.5): a crash
        between a redispatch and a stop could otherwise leave two active rows.
        A single dialect-free UPDATE — no per-dialect JSON extraction needed
        because the WHERE clause only touches scalar columns.
        """
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE broadcast_placements
                SET status = 'stopped', stopped_at = :now
                WHERE pipeline_name = :pipeline_name
                  AND stopped_at IS NULL
                  AND status != 'stopped'
                  AND placement_group_id != :keep
            """), {
                "now": now,
                "pipeline_name": pipeline_name,
                "keep": keep_placement_group_id,
            })
        return result.rowcount

    def update_slot_run_id(
        self,
        placement_group_id: str,
        worker_index: int,
        current_run_id: str,
        status: str = "running",
        restart_count: int | None = None,
        expected_run_id: str | None = None,
    ) -> int:
        """Set a placement slot's current run id via a per-slot, CAS-scoped update.

        Replaces the previous read-modify-write (which scanned every active
        placement, mutated a slot copy, and wrote the whole placement back —
        clobbering concurrent slot updates, review A13). The write now targets
        the single placement row and is keyed on the full slot identity
        (placement_group_id + worker_index) plus, when *expected_run_id* is
        given, an optimistic-concurrency check that the slot still holds that
        run id — so a stale writer (a late stats payload or an old dispatch
        path racing a redispatch) detects the lost race instead of overwriting
        the newer run id (plan D.1).

        Returns the number of rows updated: 1 on success, 0 when the placement
        or slot is absent, the placement is stopped, or the slot no longer
        matches *expected_run_id* (lost race).
        """
        dialect = self._engine.dialect.name
        with self._engine.begin() as conn:
            row = conn.execute(text("""
                SELECT placement_group_id, pipeline_name, slots_json, target_count,
                       started_at, status, stopped_at
                FROM broadcast_placements
                WHERE placement_group_id = :placement_group_id
                  AND stopped_at IS NULL
                  AND status != 'stopped'
            """), {"placement_group_id": placement_group_id}).mappings().fetchone()
            if row is None:
                return 0
            slots = json.loads(row["slots_json"])
            slot = next(
                (s for s in slots if int(s.get("worker_index", -1)) == worker_index),
                None,
            )
            if slot is None:
                return 0
            if expected_run_id is not None and (slot.get("current_run_id") or "") != expected_run_id:
                return 0
            slot["current_run_id"] = current_run_id
            slot["status"] = status
            if restart_count is not None:
                slot["restart_count"] = restart_count

            params: dict[str, object] = {
                "placement_group_id": placement_group_id,
                "worker_index": worker_index,
                "slots_json": json.dumps(slots),
            }
            if expected_run_id is not None:
                params["expected_run_id"] = expected_run_id
            result = conn.execute(text(f"""
                UPDATE broadcast_placements
                SET slots_json = :slots_json
                WHERE placement_group_id = :placement_group_id
                  AND stopped_at IS NULL
                  AND status != 'stopped'
                  AND {_slot_matches_clause(dialect, expected_run_id is not None)}
            """), params)
            return result.rowcount

    # ── Queued manual runs (v1.4.0 / E.2, GH #21) ──────────────────────────

    @staticmethod
    def _parse_utc_ts(raw: str | None) -> datetime | None:
        """Parse an ISO-8601 timestamp, coercing naive values to UTC.

        Mirrors the reconciler's ``_slot_dispatch_time`` handling
        (reconciler.py): ``datetime.fromisoformat``, tzinfo-coerced to UTC.
        """
        if raw is None:
            return None
        parsed = datetime.fromisoformat(raw)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    def _queued_run_row(self, row) -> dict:
        """Shape a queued_runs row as a dict with UTC-aware datetimes."""
        return {
            "run_id": row["run_id"],
            "pipeline_name": row["pipeline_name"],
            "yaml_snapshot": row["yaml_snapshot"],
            "status": row["status"],
            "requested_at": self._parse_utc_ts(row["requested_at"]),
            "expires_at": self._parse_utc_ts(row["expires_at"]),
            "dispatched_at": self._parse_utc_ts(row["dispatched_at"]),
        }

    def save_queued_run(
        self,
        run_id: str,
        pipeline_name: str,
        yaml_snapshot: str,
        requested_at: datetime,
        expires_at: datetime,
    ) -> None:
        """Persist a queued manual run (enqueue path; uses ``_upsert``).

        ``run_id`` is the primary key — a re-save of the same run_id refreshes
        the whole row (pipeline, snapshot, timestamps), matching the broadcast
        placement upsert semantics.
        """
        self._upsert(
            "queued_runs",
            {
                "run_id": run_id,
                "pipeline_name": pipeline_name,
                "yaml_snapshot": yaml_snapshot,
                "status": "queued",
                "requested_at": requested_at.isoformat(),
                "expires_at": expires_at.isoformat(),
                "dispatched_at": None,
            },
            key_columns=("run_id",),
        )

    def get_active_queued_runs(self) -> list[dict]:
        """Return all rows with status='queued', ordered by requested_at (drain order)."""
        with self._engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT run_id, pipeline_name, yaml_snapshot, status,
                       requested_at, expires_at, dispatched_at
                FROM queued_runs
                WHERE status = 'queued'
                ORDER BY requested_at
            """)).mappings().fetchall()
        return [self._queued_run_row(r) for r in rows]

    def get_queued_run_view(self) -> list[dict]:
        """Return non-terminal queued/dispatching rows, ordered by requested_at (API merge)."""
        with self._engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT run_id, pipeline_name, yaml_snapshot, status,
                       requested_at, expires_at, dispatched_at
                FROM queued_runs
                WHERE status IN ('queued', 'dispatching')
                ORDER BY requested_at
            """)).mappings().fetchall()
        return [self._queued_run_row(r) for r in rows]

    def get_active_queued_run_for_pipeline(self, pipeline_name: str) -> dict | None:
        """Return the active (non-terminal) queued run for a pipeline, or None."""
        with self._engine.connect() as conn:
            row = conn.execute(text("""
                SELECT run_id, pipeline_name, yaml_snapshot, status,
                       requested_at, expires_at, dispatched_at
                FROM queued_runs
                WHERE pipeline_name = :pipeline_name
                  AND status IN ('queued', 'dispatching')
                ORDER BY requested_at
                LIMIT 1
            """), {"pipeline_name": pipeline_name}).mappings().fetchone()
        return self._queued_run_row(row) if row is not None else None

    def claim_queued_run_row(self, run_id: str) -> int:
        """queued → dispatching. Conditional UPDATE; rowcount 1 is the single-claim fence."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs SET status = 'dispatching'
                WHERE run_id = :run_id AND status = 'queued'
            """), {"run_id": run_id})
        return result.rowcount

    def mark_queued_run_dispatched(self, run_id: str, dispatched_at: datetime) -> int:
        """dispatching → dispatched (worker accepted the run). Records dispatched_at."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs
                SET status = 'dispatched', dispatched_at = :dispatched_at
                WHERE run_id = :run_id AND status = 'dispatching'
            """), {"run_id": run_id, "dispatched_at": dispatched_at.isoformat()})
        return result.rowcount

    def revert_queued_run_row(self, run_id: str) -> int:
        """dispatching → queued (dispatch failed / capacity vanished mid-pass)."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs SET status = 'queued'
                WHERE run_id = :run_id AND status = 'dispatching'
            """), {"run_id": run_id})
        return result.rowcount

    def expire_queued_run_row(self, run_id: str) -> int:
        """queued → expired (TTL elapsed without capacity)."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs SET status = 'expired'
                WHERE run_id = :run_id AND status = 'queued'
            """), {"run_id": run_id})
        return result.rowcount

    def refresh_queued_run_yaml(self, pipeline_name: str, yaml_text: str) -> int:
        """Refresh yaml_snapshot for a pipeline's queued rows (config currency).

        Only status='queued' rows are refreshed — a 'dispatching' row has
        already handed its snapshot to the worker.
        """
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs SET yaml_snapshot = :yaml_text
                WHERE pipeline_name = :pipeline_name AND status = 'queued'
            """), {"pipeline_name": pipeline_name, "yaml_text": yaml_text})
        return result.rowcount

    def delete_queued_runs(self, pipeline_name: str) -> int:
        """Purge a pipeline's non-terminal queued rows (delete/stop); keep audit rows."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                DELETE FROM queued_runs
                WHERE pipeline_name = :pipeline_name
                  AND status IN ('queued', 'dispatching')
            """), {"pipeline_name": pipeline_name})
        return result.rowcount

    def reset_dispatching_queued_runs(self) -> int:
        """dispatching → queued for every row (boot recovery; nothing in flight)."""
        with self._engine.begin() as conn:
            result = conn.execute(text("""
                UPDATE queued_runs SET status = 'queued'
                WHERE status = 'dispatching'
            """))
        return result.rowcount

    # ── Transform state (F.1 / GH #W-5.1) ─────────────────────────────────

    def load_transform_state(self, pipeline_name: str, *, strict_json: bool = False) -> dict | None:
        """Return a pipeline's transform_state row, or None when absent.

        The ``state`` value is the decoded JSON blob (``{state_key: blob}``);
        ``config_sha256`` lets the executor discard state on config change
        (D.2 §6.1 convention, design §3.2d). ``generation``/``revision`` are
        the frozen §7 CAS identity of the row (the checkpoint CAS advances
        ``revision`` and fences on it; ``generation`` is NULL for M5 legacy
        rows), exposed so a run hydrating state adopts the stored revision as
        its checkpoint CAS base instead of assuming 0.
        """
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT state_json, config_sha256, updated_at, updated_by, "
                    "generation, revision "
                    "FROM transform_state WHERE pipeline_name = :pn"
                ),
                {"pn": pipeline_name},
            ).mappings().fetchone()
        if row is None:
            return None
        if strict_json:
            def unique_pairs(pairs):
                decoded = {}
                for key, val in pairs:
                    if key in decoded:
                        raise ValueError("duplicate key in transform state")
                    decoded[key] = val
                return decoded

            def reject_constant(_value):
                raise ValueError("non-finite constant in transform state")

            state = json.loads(row["state_json"], object_pairs_hook=unique_pairs,
                               parse_constant=reject_constant)
        else:
            state = _loads_json(row["state_json"])
        return {
            "state": state,
            "config_sha256": row["config_sha256"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
            "generation": row["generation"],
            "revision": row["revision"],
        }

    def save_transform_state(
        self,
        pipeline_name: str,
        state: dict,
        config_sha256: str,
        updated_by: str = "",
        *,
        pre_encoded: bytes | str | None = None,
        generation: int | None = None,
    ) -> None:
        """Upsert a pipeline's transform-state blob (one row per pipeline).

        Uses single-pass ``orjson.dumps`` serialization (or a caller-provided
        ``pre_encoded`` JSON payload) and suppresses no-op row updates atomically
        in SQL (``IS DISTINCT FROM`` on PostgreSQL, ``IS NOT`` on SQLite) so
        multi-manager HA failover and external checkpoint writers never see
        stale in-process caches.

        V18-08 (plan F): the write is budget-enforced BEFORE it is persisted —
        serialized size over ``TRAM_TRANSFORM_MAX_STATE_BYTES`` or top-level
        key cardinality over ``TRAM_TRANSFORM_MAX_CARDINALITY`` raises
        :class:`TransformStateBudgetExceeded` with the reason (``0`` disables
        a bound). The rejection is explicit and visible to the caller/logs;
        the state is never silently truncated or evicted.
        """
        if pre_encoded is not None:
            if isinstance(pre_encoded, bytes):
                raw_bytes = pre_encoded
                state_json: str | None = None
            else:
                state_json = pre_encoded
                raw_bytes = pre_encoded.encode("utf-8")
        else:
            raw_bytes = _dumps_json_bytes(state)
            state_json = None
        state_bytes = len(raw_bytes)
        from tram.core.config import transform_max_cardinality, transform_max_state_bytes

        max_bytes = transform_max_state_bytes()
        if max_bytes > 0 and state_bytes > max_bytes:
            raise TransformStateBudgetExceeded(
                f"transform-state write rejected for pipeline {pipeline_name!r}: "
                f"{state_bytes} serialized bytes exceeds the "
                f"{max_bytes} budget (TRAM_TRANSFORM_MAX_STATE_BYTES)"
            )
        max_cardinality = transform_max_cardinality()
        cardinality = _count_transform_state_cardinality(state)
        if max_cardinality > 0 and cardinality > max_cardinality:
            raise TransformStateBudgetExceeded(
                f"transform-state write rejected for pipeline {pipeline_name!r}: "
                f"{cardinality} state keys exceed the {max_cardinality} budget "
                f"(TRAM_TRANSFORM_MAX_CARDINALITY)"
            )

        if state_json is None:
            state_json = raw_bytes.decode("utf-8")
        now = datetime.now(UTC).isoformat()
        distinct_op = (
            "IS DISTINCT FROM"
            if self._engine.dialect.name == "postgresql"
            else "IS NOT"
        )
        with self._engine.begin() as conn:
            if generation is not None:
                res = conn.execute(
                    text(
                        "INSERT INTO transform_state "
                        "(pipeline_name, state_json, config_sha256, updated_at, updated_by, generation) "
                        "VALUES (:pipeline_name, :state_json, :config_sha256, :updated_at, :updated_by, :generation) "
                        "ON CONFLICT (pipeline_name) DO UPDATE SET "
                        "state_json = EXCLUDED.state_json, "
                        "config_sha256 = EXCLUDED.config_sha256, "
                        "updated_at = EXCLUDED.updated_at, "
                        "updated_by = EXCLUDED.updated_by, "
                        "generation = EXCLUDED.generation "
                        "WHERE (transform_state.generation IS NULL OR transform_state.generation <= EXCLUDED.generation) "
                        f"AND (transform_state.state_json {distinct_op} EXCLUDED.state_json "
                        f"OR transform_state.config_sha256 {distinct_op} EXCLUDED.config_sha256 "
                        f"OR transform_state.generation {distinct_op} EXCLUDED.generation)"
                    ),
                    {
                        "pipeline_name": pipeline_name,
                        "state_json": state_json,
                        "config_sha256": config_sha256,
                        "updated_at": now,
                        "updated_by": updated_by,
                        "generation": generation,
                    },
                )
                if res.rowcount == 0:
                    existing = conn.execute(
                        text(
                            "SELECT generation FROM transform_state WHERE pipeline_name = :pipeline_name"
                        ),
                        {"pipeline_name": pipeline_name},
                    ).fetchone()
                    if existing is not None and existing[0] is not None and int(existing[0]) > generation:
                        raise StaleTransformStateGenerationError(
                            f"stale transform-state generation {generation} < {existing[0]} "
                            f"for pipeline {pipeline_name!r}"
                        )
            else:
                conn.execute(
                    text(
                        "INSERT INTO transform_state "
                        "(pipeline_name, state_json, config_sha256, updated_at, updated_by) "
                        "VALUES (:pipeline_name, :state_json, :config_sha256, :updated_at, :updated_by) "
                        "ON CONFLICT (pipeline_name) DO UPDATE SET "
                        "state_json = EXCLUDED.state_json, "
                        "config_sha256 = EXCLUDED.config_sha256, "
                        "updated_at = EXCLUDED.updated_at, "
                        "updated_by = EXCLUDED.updated_by "
                        f"WHERE transform_state.state_json {distinct_op} EXCLUDED.state_json "
                        f"OR transform_state.config_sha256 {distinct_op} EXCLUDED.config_sha256"
                    ),
                    {
                        "pipeline_name": pipeline_name,
                        "state_json": state_json,
                        "config_sha256": config_sha256,
                        "updated_at": now,
                        "updated_by": updated_by,
                    },
                )

    def delete_transform_state(self, pipeline_name: str) -> None:
        """Remove a pipeline's transform-state row.

        Belt-and-braces config currency (design §3.2d): a changed transform
        list may change key semantics, so ``controller.update()``/``delete()``
        delete the row outright instead of letting hydration discard it.
        """
        with self._engine.begin() as conn:
            conn.execute(
                text("DELETE FROM transform_state WHERE pipeline_name = :pn"),
                {"pn": pipeline_name},
            )

    # ── API Keys & RBAC (v1.11.2, GH #63) ──────────────────────────────────

    @staticmethod
    def _api_key_row_to_dict(row, include_hash: bool = False) -> dict:
        allowed_raw = row.allowed_pipelines
        allowed = json.loads(allowed_raw) if allowed_raw else None
        out = {
            "name": row.name,
            "key_prefix": row.key_prefix,
            "role": row.role,
            "allowed_pipelines": allowed,
            "created_by": row.created_by,
            "created_at": row.created_at,
            "expires_at": row.expires_at,
            "last_used_at": row.last_used_at,
            "revoked": bool(row.revoked),
            "revoked_at": row.revoked_at,
        }
        if include_hash:
            out["key_hash"] = row.key_hash
        return out

    def create_api_key(
        self,
        *,
        name: str,
        key_hash: str,
        key_prefix: str,
        role: str = "viewer",
        allowed_pipelines: list[str] | None = None,
        created_by: str | None = None,
        expires_at: str | None = None,
    ) -> dict:
        if not name or not name.strip():
            raise ValueError("API key name must be non-empty")
        if role not in ("viewer", "operator", "admin"):
            raise ValueError(f"Invalid role: {role!r}")
        now = datetime.now(UTC).isoformat()
        allowed_json = json.dumps(list(allowed_pipelines)) if allowed_pipelines is not None else None
        with self._engine.begin() as conn:
            existing = conn.execute(
                text("SELECT name, revoked FROM api_keys WHERE name = :name"),
                {"name": name},
            ).fetchone()
            if existing is not None:
                if not existing.revoked:
                    raise ValueError(f"API key '{name}' already exists")
                conn.execute(
                    text("DELETE FROM api_keys WHERE name = :name"),
                    {"name": name},
                )
            dup_hash = conn.execute(
                text("SELECT name FROM api_keys WHERE key_hash = :kh"),
                {"kh": key_hash},
            ).fetchone()
            if dup_hash is not None:
                raise ValueError("An API key with this secret already exists")
            conn.execute(
                text(
                    "INSERT INTO api_keys "
                    "(name, key_prefix, key_hash, role, allowed_pipelines, "
                    "created_by, created_at, expires_at, last_used_at, revoked, revoked_at) "
                    "VALUES (:name, :kp, :kh, :role, :ap, :cb, :ca, :ea, NULL, 0, NULL)"
                ),
                {
                    "name": name,
                    "kp": key_prefix,
                    "kh": key_hash,
                    "role": role,
                    "ap": allowed_json,
                    "cb": created_by,
                    "ca": now,
                    "ea": expires_at,
                },
            )
            row = conn.execute(
                text("SELECT * FROM api_keys WHERE name = :name"),
                {"name": name},
            ).fetchone()
        return self._api_key_row_to_dict(row, include_hash=False)

    def list_api_keys(self, include_revoked: bool = False) -> list[dict]:
        sql = "SELECT * FROM api_keys"
        if not include_revoked:
            sql += " WHERE revoked = 0"
        sql += " ORDER BY created_at DESC"
        with self._engine.connect() as conn:
            rows = conn.execute(text(sql)).fetchall()
        return [self._api_key_row_to_dict(r, include_hash=False) for r in rows]

    def get_api_key(self, name: str) -> dict | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM api_keys WHERE name = :name"),
                {"name": name},
            ).fetchone()
        return self._api_key_row_to_dict(row, include_hash=False) if row else None

    def lookup_api_key_by_hash(self, key_hash: str) -> dict | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM api_keys WHERE key_hash = :kh AND revoked = 0"),
                {"kh": key_hash},
            ).fetchone()
        return self._api_key_row_to_dict(row, include_hash=True) if row else None

    def touch_api_key_last_used(self, name: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            conn.execute(
                text("UPDATE api_keys SET last_used_at = :now WHERE name = :name"),
                {"now": now, "name": name},
            )

    def revoke_api_key(self, name: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._engine.begin() as conn:
            res = conn.execute(
                text(
                    "UPDATE api_keys SET revoked = 1, revoked_at = :now "
                    "WHERE name = :name AND revoked = 0"
                ),
                {"now": now, "name": name},
            )
        return (res.rowcount or 0) > 0

    def has_active_api_keys(self) -> bool:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT 1 FROM api_keys WHERE revoked = 0 LIMIT 1")
            ).fetchone()
        return row is not None

    # ── Audit Log (v1.11.2, GH #63) ────────────────────────────────────────

    def record_audit_log(
        self,
        *,
        actor: str,
        role: str,
        method: str,
        path: str,
        resource_type: str,
        status_code: int,
        resource_id: str | None = None,
        request_id: str | None = None,
        summary: dict | None = None,
        timestamp: str | None = None,
    ) -> str:
        entry_id = str(uuid.uuid4())
        ts = timestamp or datetime.now(UTC).isoformat()
        summary_json = json.dumps(summary) if summary is not None else None
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_log "
                    "(id, timestamp, actor, role, method, path, "
                    "resource_type, resource_id, status_code, request_id, summary_json) "
                    "VALUES (:id, :ts, :actor, :role, :method, :path, "
                    ":rt, :rid, :sc, :req_id, :sj)"
                ),
                {
                    "id": entry_id,
                    "ts": ts,
                    "actor": actor,
                    "role": role,
                    "method": method.upper(),
                    "path": path,
                    "rt": resource_type,
                    "rid": resource_id,
                    "sc": int(status_code),
                    "req_id": request_id,
                    "sj": summary_json,
                },
            )
        return entry_id

    def get_audit_logs(
        self,
        *,
        actor: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        method: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        clauses: list[str] = []
        params: dict = {"limit": limit, "offset": offset}
        if actor:
            clauses.append("actor = :actor")
            params["actor"] = actor
        if resource_type:
            clauses.append("resource_type = :rt")
            params["rt"] = resource_type
        if resource_id:
            clauses.append("resource_id = :rid")
            params["rid"] = resource_id
        if method:
            clauses.append("method = :method")
            params["method"] = method.upper()
        if since:
            clauses.append("timestamp >= :since")
            params["since"] = since
        if until:
            clauses.append("timestamp <= :until")
            params["until"] = until

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._engine.connect() as conn:
            total = conn.execute(
                text(f"SELECT COUNT(*) FROM audit_log{where}"),
                params,
            ).scalar() or 0
            rows = conn.execute(
                text(
                    f"SELECT * FROM audit_log{where} "
                    "ORDER BY timestamp DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            ).fetchall()

        items = [
            {
                "id": r.id,
                "timestamp": r.timestamp,
                "actor": r.actor,
                "role": r.role,
                "method": r.method,
                "path": r.path,
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
                "status_code": r.status_code,
                "request_id": r.request_id,
                "summary": json.loads(r.summary_json) if r.summary_json else None,
            }
            for r in rows
        ]
        return {"items": items, "total": int(total), "limit": limit, "offset": offset}

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def close(self) -> None:
        self._engine.dispose()
