"""Request-local, repeatable read of scoped queued and terminal run identities."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import bindparam, text

from tram.api.auth import pipeline_allowed

# Typical sparse scopes can use an indexed IN list. Never assemble an
# unbounded SQL parameter list or depend on wildcard semantics of a database.
_NAME_LIMIT = 128
_BATCH = 128


def _queued_run_to_dict(row: dict) -> dict:
    """Shape a queued_runs row exactly like RunResult.to_dict() (E.2 §8.1).

    ``started_at`` = the queue request time; ``finished_at`` stays None (the
    request is not a completed run). ``status`` renders as "queued" for both
    queued and dispatching rows — the run is not running until dispatched.
    """
    return {
        "run_id": row["run_id"],
        "pipeline": row["pipeline_name"],
        "status": "queued",
        "started_at": row["requested_at"].isoformat(),
        "finished_at": None,
        "records_in": 0,
        "records_out": 0,
        "records_skipped": 0,
        "bytes_in": 0,
        "bytes_out": 0,
        "dlq_count": 0,
        "error": None,
        "errors": [],
        "node": None,
        "records_failed": 0,
        "dlq_succeeded": 0,
        "dlq_failed": 0,
        "disposition": {},
        "spool": {},
    }


def _outcome_from_status(status: str | None) -> str | None:
    """Derive the outcome-domain value from a run status when the recorded
    ``run_history.outcome`` column is absent (pre-M2 rows / in-memory mode).

    Identical to ``get_run_detail``'s fallback: the outcome domain is
    ``success | partial | failed | aborted``; anything else (legacy ``error``
    statuses, ``queued``) carries no outcome.
    """
    if status in ("success", "partial", "failed", "aborted"):
        return status
    return None


@contextmanager
def _snapshot(engine):
    with engine.connect() as conn:
        if conn.dialect.name == "sqlite":
            # Python sqlite3 legacy transactions do not issue BEGIN for SELECT.
            conn.exec_driver_sql("BEGIN")
        else:  # PostgreSQL
            conn = conn.execution_options(isolation_level="REPEATABLE READ")
        try:
            yield conn
        finally:
            conn.rollback()


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _queue_utc_micros(stamp):
    """Exact UTC ordering even for legacy naive or fractional timestamps."""
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    delta = value - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _queue_time_expr(conn):
    if conn.dialect.name == "sqlite":
        # SQLite date/julianday functions round away sub-millisecond precision.
        # Use the same datetime parser as TramDB; no row/schema rewrite.
        conn.connection.driver_connection.create_function(
            "tram_queue_utc_micros", 1, _queue_utc_micros, deterministic=True
        )
        return "tram_queue_utc_micros(v.requested_at)", "tram_queue_utc_micros(:since)"
    # Most daemon-written values are ISO UTC, and legacy naive text is UTC
    # by contract. Cast those directly (TIMESTAMP ignores the zero offset).
    # Do not run the offset regex for the common path, or depend on the
    # PostgreSQL session's timezone for naive values.
    #
    # Python datetime.isoformat can emit offsets with seconds / fractions,
    # and offsets up to 24h. PostgreSQL timestamptz alone rejects some of
    # those valid stored values. Split the standard isoformat suffix and
    # subtract a typed interval. Other legacy ISO inputs use the native cast.
    stamp = "v.requested_at"
    zone = f"substring({stamp} from '([+-][0-9]{{2}}:[0-9]{{2}}(?::[0-9]{{2}}(?:[.][0-9]{{1,6}})?)?)$')"
    # The timezone sign, if present, is after the date and its separator.
    # In the standard extended form it follows the time (column 12 onward);
    # Z and naive ISO forms are also UTC. The native timestamptz fallback is
    # only reached with an explicit nonzero offset (e.g. old compact form).
    utc = (
        f"CASE WHEN right({stamp},6) = '+00:00' OR "
        f"(position('+' in substring({stamp} from 12)) = 0 AND "
        f"position('-' in substring({stamp} from 12)) = 0) THEN "
        f"CAST({stamp} AS timestamp) "
        f"WHEN {zone} IS NOT NULL THEN "
        f"CAST(left({stamp},length({stamp})-length({zone})) AS timestamp) "
        f"- CAST({zone} AS interval) "
        f"ELSE (CAST({stamp} AS timestamptz) AT TIME ZONE 'UTC') END"
    )
    # Cutoff is normalized to UTC at the API boundary; timestamp cast keeps
    # the same UTC-naive SQL type as the projected queue instant.
    return utc, "CAST(:since AS timestamp)"


def _name_filter(conn, scope, pipeline):
    """Return (fixed exact names or None, stream-and-check flag).

    Names and result pages are read from the same snapshot: a new name or a
    terminal/queue transition cannot slip between discovery and hydration.
    """
    if pipeline is not None:
        return ([pipeline] if pipeline_allowed(pipeline, scope) else []), False
    if scope is None or "*" in scope:
        return None, False
    if not scope:
        return [], False
    names = set()
    for table, where in (
        ("run_history", ""),
        ("queued_runs", " WHERE status IN ('queued','dispatching')"),
    ):
        # Bytewise grouping/comparison preserves fnmatchcase even on a
        # database whose default collation is not case-sensitive.
        collate = 'COLLATE "C"' if conn.dialect.name == "postgresql" else "COLLATE BINARY"
        found = (
            conn.execute(
                text(f"SELECT DISTINCT pipeline_name {collate} FROM {table}{where} LIMIT :cap"),
                {"cap": _NAME_LIMIT + 1},
            )
            .scalars()
            .all()
        )
        names.update(found)
        if len(names) > _NAME_LIMIT:
            return None, True
    return sorted(n for n in names if pipeline_allowed(n, scope)), False


def read_view(db, *, scope, pipeline, status, from_dt, limit=None, offset=0):
    """Count (limit=None) or page. Only returned terminal rows get hydrated.

    Every queue row shadowed by a terminal row is excluded *before* filters;
    live telemetry is deliberately a separate surface. Paging is consistent
    within one request, not across arbitrarily concurrent requests.
    """
    with _snapshot(db._engine) as conn:
        # Counting does not need name discovery followed by a second scan:
        # stream grouped, bytewise-exact names and apply the same matcher.
        # This also stays bounded when there are many distinct names.
        if limit is None and pipeline is None and scope is not None and "*" not in scope:
            names, test_in_stream = (None, True) if scope else ([], False)
        else:
            names, test_in_stream = _name_filter(conn, scope, pipeline)
        if names == [] or (limit is not None and offset > 2**63 - 1):
            return 0 if limit is None else []
        # Queue occupies the front of the virtual stream. Visit the sources
        # separately: a UNION ORDER BY phase would sort all terminal identities
        # even for an unrestricted page with a small limit on an indexed history.
        total, answer = 0, []
        collate = 'COLLATE "C"' if conn.dialect.name == "postgresql" else "COLLATE BINARY"
        for queued in (True, False):
            if status is not None and ((status == "queued") != queued):
                continue
            table, timestamp = (
                ("queued_runs", "requested_at") if queued else ("run_history", "finished_at")
            )
            time_order = f"v.{timestamp}"
            if queued:
                time_order, time_cutoff = _queue_time_expr(conn)
            filters, params = [], {}
            if queued:
                filters += [
                    "v.status IN ('queued','dispatching')",
                    "NOT EXISTS (SELECT 1 FROM run_history h WHERE h.run_id=v.run_id)",
                ]
            elif status is not None:
                filters.append("v.status=:status")
                params["status"] = status
            if from_dt is not None:
                if queued:
                    filters.append(f"({time_order}) >= {time_cutoff}")
                    params["since"] = from_dt.astimezone(UTC).isoformat()
                else:
                    filters.append("v.started_at >= :since")
                    params["since"] = from_dt.isoformat()
            if names is not None:
                # PostgreSQL's existing pipeline index uses the column's
                # default collation. An ordinary equality prefilter permits
                # that index, but never replaces the bytewise-exact predicate
                # (even if the default collation has broader equivalences).
                if conn.dialect.name == "postgresql":
                    filters.append("v.pipeline_name IN :names")
                filters.append(f"v.pipeline_name {collate} IN :names")
                params["names"] = names
            where = " WHERE " + " AND ".join(filters) if filters else ""
            source = f" FROM {table} v" + where

            def query(cols, suffix="", **extra):
                stmt = text("SELECT " + cols + source + suffix)
                if names is not None:
                    stmt = stmt.bindparams(bindparam("names", expanding=True))
                # SQL LIMIT caps ordinary pages (max 1000); native COUNT
                # yields one row. Use server-side streaming only where the
                # full candidate domain can be large, avoiding a costly
                # cursor declare/fetch roundtrip on each small PostgreSQL read.
                if test_in_stream:
                    stmt = stmt.execution_options(yield_per=_BATCH)
                return conn.execute(stmt, {**params, **extra})

            if limit is None:
                if test_in_stream:
                    pname = f"v.pipeline_name {collate}"
                    with query(pname + ", COUNT(*)", f" GROUP BY {pname}") as groups:
                        total += sum(n for name, n in groups if pipeline_allowed(name, scope))
                else:
                    with query("COUNT(*)") as counts:
                        total += counts.scalar_one()
                continue

            # Queue-only pages have no terminal source to compensate for;
            # their SQL OFFSET is already exact, so no preliminary count.
            if queued and status is None and offset and not test_in_stream:
                with query("COUNT(*)") as counts:
                    queue_count = counts.scalar_one()
                if offset >= queue_count:
                    offset -= queue_count
                    continue
            remaining = limit - len(answer)
            # Index seek for deep, unrestricted history. Sorting every timestamp
            # tie up to a large OFFSET makes even unique timestamps expensive.
            # Find the boundary using the existing time index, then apply the
            # strict (timestamp, run_id) order only on the visible suffix.
            if not queued and not test_in_stream and not filters and offset >= 512:
                with query(
                    "finished_at",
                    " ORDER BY finished_at DESC LIMIT 2 OFFSET :prior",
                    prior=offset - 1,
                ) as edge:
                    stamps = edge.scalars().all()
                if len(stamps) < 2:
                    break
                pivot = stamps[1]
                if stamps[0] == pivot:
                    newer = conn.execute(
                        text("SELECT COUNT(*) FROM run_history WHERE finished_at > :pivot"),
                        {"pivot": pivot},
                    ).scalar_one()
                    offset -= newer
                else:
                    offset = 0
                source += " WHERE v.finished_at <= :pivot"
                params["pivot"] = pivot
            order = f" ORDER BY {time_order} DESC, v.run_id {collate}"
            if test_in_stream:
                # No SQL pattern approximation: scan compact identities by
                # bounded driver batches, hydrate only the accepted page.
                with query(f"v.run_id,v.pipeline_name,v.{timestamp}", order) as ids:
                    selected = []
                    for rid, pname, stamp in ids:
                        if not pipeline_allowed(pname, scope):
                            continue
                        if offset:
                            offset -= 1
                            continue
                        selected.append((rid, pname, stamp))
                        if len(selected) == remaining:
                            break
                if queued:
                    answer.extend(_queue_item(*r) for r in selected)
                else:
                    by_id = {}
                    ids = [r[0] for r in selected]
                    hydrate = text("SELECT * FROM run_history WHERE run_id IN :ids").bindparams(
                        bindparam("ids", expanding=True)
                    )
                    for i in range(0, len(ids), _BATCH):
                        with conn.execute(hydrate, {"ids": ids[i : i + _BATCH]}) as materialized:
                            for row in materialized.mappings():
                                by_id[row["run_id"]] = _history_item(db, row)
                    answer.extend(by_id[rid] for rid in ids)
            else:
                # Native exact filtering: SQL emits only the requested rows.
                columns = f"v.run_id,v.pipeline_name,v.{timestamp}" if queued else "v.*"
                with query(
                    columns, order + " LIMIT :lim OFFSET :off", lim=remaining, off=offset
                ) as rows:
                    if queued:
                        answer.extend(_queue_item(*r) for r in rows)
                    else:
                        answer.extend(_history_item(db, row) for row in rows.mappings())
                offset = 0
            if len(answer) == limit:
                break
        return total if limit is None else answer


def _queue_item(run_id, name, stamp):
    stamp = datetime.fromisoformat(stamp)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    item = _queued_run_to_dict({"run_id": run_id, "pipeline_name": name, "requested_at": stamp})
    item["outcome"] = None
    return item


def _history_item(db, row):
    item = db._row_to_run_result(row).to_dict()
    item["outcome"] = row["outcome"] or _outcome_from_status(item["status"])
    return item
