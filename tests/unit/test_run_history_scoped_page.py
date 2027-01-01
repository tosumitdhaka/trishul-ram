"""Functional regression on ordinary scoped run history: filter identities before paging."""

import csv
import io
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tram.api.app import create_app
from tram.api.auth import generate_api_key
from tram.core.config import AppConfig


@pytest.fixture(params=["sqlite", "postgresql"])
def history_app(request, tmp_path):
    """PostgreSQL opt-in must point at the dedicated disposable loopback service."""
    backend = request.param
    admin = None
    schema = None
    if backend == "sqlite":
        db_url = f"sqlite:///{tmp_path / 'history.db'}"
    else:
        raw = os.environ.get("TRAM_AUTH_HISTORY_TEST_PG_URL")
        if not raw:
            pytest.skip("set TRAM_AUTH_HISTORY_TEST_PG_URL for disposable PostgreSQL service")
        url = make_url(raw)
        assert url.get_backend_name() == "postgresql"
        assert url.host in ("localhost", "127.0.0.1", "::1")
        assert url.database == "tram_auth_history_test"
        assert not url.query
        admin = create_engine(url)
        schema = "auth_history_" + uuid.uuid4().hex
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        db_url = url.update_query_dict(
            {"options": f"-csearch_path={schema} -ctimezone=America/New_York"}
        ).render_as_string(hide_password=False)
    config = replace(
        AppConfig.from_env(),
        db_url=db_url,
        api_key=generate_api_key()[0],
        rate_limit=0,
        manager_url="",
        tram_mode="standalone",
        pipeline_dir=str(tmp_path),
        state_dir=str(tmp_path),
        ui_dir="",
        ui_next_dir="",
        watch_pipelines=False,
        reload_on_start=False,
    )
    app = None
    try:
        app = create_app(config)
        assert app.state.db is not None
        db = app.state.db
        assert db._engine.dialect.name == backend
        if schema:
            with db._engine.connect() as conn:
                assert conn.execute(text("SELECT current_schema()")).scalar_one() == schema
                assert conn.execute(text("SHOW TIMEZONE")).scalar_one() == "America/New_York"
        yield app, config
    finally:
        if app is not None and app.state.db is not None:
            app.state.db._engine.dispose()
        if admin is not None:
            # Only the randomly named schema created by this fixture.
            with admin.begin() as conn:
                conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            admin.dispose()


@pytest.mark.parametrize("other_pipelines", [8, 257], ids=["bounded-name-filter", "streamed-scope"])
def test_old_scoped_rows_page_count_and_csv(history_app, other_pipelines):
    app, config = history_app
    db = app.state.db
    raw, prefix, digest = generate_api_key()
    db.create_api_key(
        name="fixture",
        key_hash=digest,
        key_prefix=prefix,
        role="viewer",
        allowed_pipelines=["orchard-*"],
    )
    t0 = datetime(2025, 1, 1, tzinfo=UTC)

    def stamp(i):
        return (t0 + timedelta(seconds=i)).isoformat()

    # Equal finish times, opposite insertion/tiebreak order. Every irrelevant row is newer.
    own = [
        ("a2", "orchard-east", "success", stamp(1), stamp(1)),
        ("a1", "orchard-west", "success", stamp(1), stamp(1)),
        ("a0", "orchard-east", "success", stamp(0), stamp(0)),
        ("a3", "orchard-west", "success", stamp(2), stamp(2)),
        ("a4", "orchard-east", "success", stamp(3), stamp(3)),
    ]
    rows = own + [
        (f"other-{i}", f"field-{i % other_pipelines}", "success", stamp(5 + i), stamp(5 + i))
        for i in range(11995)
    ]
    stmt = text(
        "INSERT INTO run_history(run_id,pipeline_name,status,started_at,finished_at) "
        "VALUES (:rid,:pipeline,:status,:start,:finish)"
    )
    with db._engine.begin() as fixture:
        fixture.execute(
            stmt, [dict(zip(("rid", "pipeline", "status", "start", "finish"), row)) for row in rows]
        )
    with TestClient(app, headers={"X-API-Key": raw}) as client:

        def fetch(path, **params):
            r = client.get(path, params=params)
            assert r.status_code == 200
            return r

        assert fetch("/api/runs/count").json() == {"total": 5}
        assert [r["run_id"] for r in fetch("/api/runs", limit=2).json()] == ["a4", "a3"]

        # Simulate dispatch completion preceding removal of the queue row.
        db.save_queued_run("a4", "orchard-east", "{}", t0, t0 + timedelta(days=1))
        db.save_queued_run("queue", "orchard-west", "{}", t0, t0 + timedelta(days=1))
        expected = ["queue", "a4", "a3", "a1", "a2", "a0"]
        for offset in (0, 2, 4, 6):
            page = expected[offset : offset + 2]
            assert [r["run_id"] for r in fetch("/api/runs", limit=2, offset=offset).json()] == page
            exported = fetch("/api/runs", limit=2, offset=offset, format="csv")
            assert [r["run_id"] for r in csv.DictReader(io.StringIO(exported.text))] == page
        assert fetch("/api/runs/count").json() == {"total": len(expected)}
        assert fetch("/api/runs/count", status="queued").json() == {"total": 1}
        assert [r["run_id"] for r in fetch("/api/runs", status="queued").json()] == ["queue"]
        assert fetch("/api/runs/count", pipeline="orchard-west").json() == {"total": 3}
        assert fetch("/api/runs/count", status="failed").json() == {"total": 0}
        assert fetch("/api/runs/count", from_dt="2025-01-01T01:00:03+01:00").json() == {"total": 1}

        # Unrestricted deep OFFSET cutting through a tie group uses the same
        # stable key as the ordinary route, including at the last valid page.
        with db._engine.begin() as fixture:
            fixture.execute(
                text("UPDATE run_history SET finished_at=:stamp WHERE run_id LIKE 'other-%'"),
                {"stamp": stamp(9)},
            )
        full_types = [
            "queue",
            *sorted(f"other-{i}" for i in range(11995)),
            "a4",
            "a3",
            "a1",
            "a2",
            "a0",
        ]
        for offset in (7000, 11994, 12000, 12001):
            res = client.get(
                "/api/runs",
                params={"limit": 5, "offset": offset},
                headers={"X-API-Key": config.api_key},
            )
            assert res.status_code == 200
            assert [r["run_id"] for r in res.json()] == full_types[offset : offset + 5]


@pytest.mark.parametrize("other_pipelines", [0, 257], ids=["finite-scope", "streamed-scope"])
def test_queue_cutoff_precision_and_ties(history_app, other_pipelines):
    app, config = history_app
    db = app.state.db
    # Every timestamp is valid output from datetime.isoformat, including old
    # naive UTC strings and less common timezone offsets.
    stamps = {
        "q-naive": "2026-01-01T10:00:00",
        "q-offset-before": "2026-01-01T10:05:00+01:00",
        "q-utc": "2026-01-01T10:00:00+00:00",
        "q-equal-plus": "2026-01-01T11:00:00+01:00",
        "q-equal-minus": "2026-01-01T09:00:00-01:00",
        "q-fraction-before": "2026-01-01T09:59:59.999999+00:00",
        "q-fraction-after": "2026-01-01T11:00:00.000001+01:00",
        "q-offset-fraction": "2026-01-01T11:00:01.100001+01:00:01.100001",
        "q-large-offset": "2026-01-02T09:00:00+23:00",
        "q-compact-offset": "2026-01-01T11:00:00+0100",
        "q-zulu": "2026-01-01T10:00:00Z",
    }

    def instant(value):
        dt = datetime.fromisoformat(value)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

    cutoff = instant("2026-01-01T10:00:00+00:00")
    for rid, stamp in reversed(list(stamps.items())):
        dt = datetime.fromisoformat(stamp)
        db.save_queued_run(rid, "history-demo", "{}", dt, dt + timedelta(days=1))
    # Simulate terminal completion winning over a still-present dispatch row.
    duplicate = "q-equal-plus"
    with db._engine.begin() as fixture:
        fixture.execute(
            text(
                "INSERT INTO run_history(run_id,pipeline_name,status,started_at,finished_at) "
                "VALUES (:rid,'history-demo','success',:stamp,:stamp)"
            ),
            {"rid": duplicate, "stamp": cutoff.isoformat()},
        )
        # Old rows can keep a compact offset or Z instead of isoformat's
        # canonical colon offset; don't make the read depend on session TZ.
        for rid in ("q-compact-offset", "q-zulu"):
            fixture.execute(
                text("UPDATE queued_runs SET requested_at=:stamp WHERE run_id=:rid"),
                {"stamp": stamps[rid], "rid": rid},
            )
        if other_pipelines:
            fixture.execute(
                text(
                    "INSERT INTO run_history(run_id,pipeline_name,status,started_at,finished_at)"
                    " VALUES (:rid,:pipeline,'success',:stamp,:stamp)"
                ),
                [
                    {"rid": f"other-{i}", "pipeline": f"field-{i}", "stamp": cutoff.isoformat()}
                    for i in range(other_pipelines)
                ],
            )

    visible = [
        rid for rid, value in stamps.items() if rid != duplicate and instant(value) >= cutoff
    ]
    visible.sort()
    visible.sort(key=lambda rid: instant(stamps[rid]), reverse=True)
    raw, prefix, digest = generate_api_key()
    db.create_api_key(
        name="queue-fixture",
        key_hash=digest,
        key_prefix=prefix,
        role="viewer",
        allowed_pipelines=["history-*"],
    )
    with TestClient(app, headers={"X-API-Key": raw}) as client:
        # Both textual forms denote the same instant.
        for cutoff_text in ("2026-01-01T10:00:00+00:00", "2026-01-01T11:00:00+01:00"):
            args = {"status": "queued", "from_dt": cutoff_text}
            resp = client.get("/api/runs/count", params=args)
            assert resp.status_code == 200 and resp.json() == {"total": len(visible)}
            for offset in range(0, len(visible) + 2, 2):
                page = visible[offset : offset + 2]
                params = {**args, "limit": 2, "offset": offset}
                result = client.get("/api/runs", params=params)
                export = client.get("/api/runs", params={**params, "format": "csv"})
                assert result.status_code == export.status_code == 200
                assert [r["run_id"] for r in result.json()] == page
                assert [r["run_id"] for r in csv.DictReader(io.StringIO(export.text))] == page
    # Synthetic transition is complete: terminal identity still appears once.
