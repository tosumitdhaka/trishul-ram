"""One isolated A0134 ASGI/SQL functional + timing trial; only synthetic fixtures."""

import csv
import hashlib
import io
import json
import logging
import os
import random
import subprocess
import sys
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path


def insist(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pg_url():
    from sqlalchemy.engine import make_url

    raw = os.environ.get("TRAM_AUTH_HISTORY_TEST_PG_URL", "")
    insist(bool(raw), "dedicated disposable PostgreSQL service is mandatory")
    u = make_url(raw)
    insist(
        u.drivername == "postgresql+psycopg2"
        and u.host == "127.0.0.1"
        and u.database == "tram_auth_history_test"
        and u.username == "tram_fixture"
        and u.password == "tram_fixture"
        and u.port
        and not u.query,
        "refusing URL other than the dedicated synthetic loopback service",
    )
    return u


def source_refs(root):
    return [
        subprocess.check_output(["git", "-C", root, "rev-parse", ref], text=True).strip()
        for ref in ("HEAD", "HEAD^{tree}")
    ]


def verify_modules(root):
    import importlib

    names = [
        "tram",
        "tram.api.app",
        "tram.api.routers.runs",
        "tram.api.auth",
        "tram.core.config",
        "tram.pipeline.manager",
        "tram.persistence.db",
    ]
    if (root / "tram/api/run_history_view.py").is_file():
        names.append("tram.api.run_history_view")
    receipts = {}
    for name in names:
        path = Path(importlib.import_module(name).__file__).resolve()
        rel = name.replace(".", "/") + ("/__init__.py" if name == "tram" else ".py")
        insist(path == (root / rel).resolve(), "import provenance mismatch: " + name)
        content = path.read_bytes()
        blob = subprocess.check_output(["git", "-C", root, "show", "HEAD:" + rel])
        insist(content == blob, "uncommitted imported source: " + name)
        receipts[rel] = sha(content)
    return receipts


@contextmanager
def database(backend, work):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, text

    from tram.api.app import create_app
    from tram.api.auth import generate_api_key
    from tram.core.config import AppConfig

    admin = None
    schema = None
    created = False
    app = None
    try:
        if backend == "postgresql":
            u = pg_url()
            admin = create_engine(u, connect_args={"connect_timeout": 5})
            with admin.begin() as c:
                identity = c.execute(
                    text(
                        "SELECT current_database(),current_user,current_setting('server_version_num')::integer"
                    )
                ).one()
                insist(
                    identity[:2] == (u.database, u.username) and 170000 <= identity[2] < 180000,
                    "incorrect disposable PostgreSQL database/role/version",
                )
                schema = "auth_bench_" + uuid.uuid4().hex
                c.exec_driver_sql(f"CREATE SCHEMA {schema}")
            created = True
            db_url = u.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
                hide_password=False
            )
        else:
            insist(backend == "sqlite", "unknown backend")
            f = (work / "history.sqlite").resolve()
            insist(not f.exists(), "nonempty fixture path")
            db_url = f"sqlite:///{f}"
        cfg = replace(
            AppConfig.from_env(),
            db_url=db_url,
            api_key=generate_api_key()[0],
            manager_url="",
            pipeline_dir=str(work),
            state_dir=str(work),
            ui_dir="",
            ui_next_dir="",
            watch_pipelines=False,
            reload_on_start=False,
            tram_mode="standalone",
            rate_limit=0,
        )
        app = create_app(cfg)
        db = app.state.db
        insist(
            db is not None and db._engine.dialect.name == backend,
            "database missing or silent fallback",
        )
        with db._engine.begin() as c:
            if schema:
                current = c.execute(
                    text("SELECT current_database(), current_user, current_schema(), version()")
                ).one()
                insist(current[:3] == (u.database, u.username, schema), "wrong active schema")
                verified = {
                    "backend": backend,
                    "database": current[0],
                    "schema": current[2],
                    "version": current[3],
                }
            else:
                file = c.exec_driver_sql("PRAGMA database_list").all()
                insist(
                    any(x[1] == "main" and Path(x[2]).resolve() == f for x in file),
                    "using different or in-memory SQLite",
                )
                verified = {
                    "backend": backend,
                    "file": f.name,
                    "version": c.exec_driver_sql("select sqlite_version()").scalar_one(),
                }
            for table in ("run_history", "queued_runs"):
                insist(
                    c.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == 0,
                    "nonempty test database",
                )
        keys = {}
        for name, allowed in {"sparse": ["orchard-*"], "broad": ["*"], "admin": None}.items():
            raw, prefix, hashed = generate_api_key()
            db.create_api_key(
                name=name,
                key_hash=hashed,
                key_prefix=prefix,
                role="admin" if name == "admin" else "viewer",
                allowed_pipelines=allowed,
            )
            keys[name] = raw
        # In-process production routes; do not start any external services/clients.
        with TestClient(app) as client:
            yield client, db._engine, keys, verified
    finally:
        if app is not None and app.state.db is not None:
            app.state.db._engine.dispose()
        if admin is not None:
            try:
                if created:
                    with admin.begin() as c:
                        c.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            finally:
                admin.dispose()


def fixture(engine, phase):
    from sqlalchemy import text

    term = phase == "terminal"
    n = 12000 if term else 1000
    order = list(range(n))
    random.Random(73).shuffle(order)
    epoch = datetime(2025, 1, 1, tzinfo=UTC)

    def entry(i):
        if term:
            name = ("orchard-west" if i % 2 else "orchard-east") if i < 5 else f"meadow-{i % 17}"
            rid = f"run-{i:05}"
        else:
            name = "orchard-east" if i % 10 == 0 else f"meadow-{i % 17}"
            rid = f"queue-{i:04}"
        return {
            "rid": rid,
            "name": name,
            "start": (epoch + timedelta(seconds=i)).isoformat(),
            "end": (epoch + timedelta(seconds=i + (1 if term else 86400))).isoformat(),
        }

    rows = [entry(i) for i in order]
    sql = (
        "INSERT INTO run_history(run_id,pipeline_name,status,started_at,finished_at) "
        "VALUES (:rid,:name,'success',:start,:end)"
        if term
        else "INSERT INTO queued_runs(run_id,pipeline_name,yaml_snapshot,status,requested_at,expires_at) "
        "VALUES (:rid,:name,'{}','queued',:start,:end)"
    )
    table = "run_history" if term else "queued_runs"
    with engine.begin() as db:
        db.execute(text(sql), rows)
        insist(
            db.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one() == n, "incomplete seed"
        )
    return sha(json.dumps(rows, separators=(",", ":")).encode())


def cases(phase):
    result = {}

    def pages(label, principal, expected, step, offsets, params):
        result[label + "_count"] = (principal, "/api/runs/count", params, len(expected))
        for off in offsets:
            p = {**params, "limit": step, "offset": off}
            result[f"{label}_page{off}"] = (principal, "/api/runs", p, expected[off : off + step])

    if phase == "terminal":
        all_ = [f"run-{i:05}" for i in range(11999, -1, -1)]
        pages("sparse", "sparse", all_[-5:], 2, (0, 2, 4, 6), {})
        pages(
            "explicit",
            "sparse",
            [all_[-5], all_[-3], all_[-1]],
            2,
            (0, 2),
            {"pipeline": "orchard-east"},
        )
        for k in ("broad", "admin"):
            pages(k, k, all_, 100, (0, 7000), {})
        for o in (0, 2, 4):
            principal, path, p, expect = result[f"sparse_page{o}"]
            result[f"sparse_csv{o}"] = (principal, path, {**p, "format": "csv"}, expect)
    else:
        p = {"status": "queued", "from_dt": "2025-01-01T00:08:20+00:00"}
        for name, scope in [("sparse", range(990, 499, -10)), ("admin", range(999, 499, -1))]:
            pages("queue_" + name, name, [f"queue-{i:04}" for i in scope], 10, (0, 40, 300), p)
    return result


def consumer(client, keys, spec):
    principal, path, params, _ = spec
    started = time.perf_counter_ns()
    response = client.get(path, params=params, headers={"X-API-Key": keys[principal]})
    insist(response.status_code == 200, f"bad response at {path}: {response.status_code}")
    if path.endswith("/count"):
        body = response.json()
        insist(set(body) == {"total"} and type(body["total"]) is int, "bad count contract")
        value = body["total"]
    elif params.get("format") == "csv":
        insist("text/csv" in response.headers["content-type"], "not CSV")
        value = [r["run_id"] for r in csv.DictReader(io.StringIO(response.text))]
    else:
        value = [r["run_id"] for r in response.json()]
    return value, time.perf_counter_ns() - started


def measure(client, engine, keys, phase, side, block, reps):
    from sqlalchemy import event

    definitions = cases(phase)
    receipts = {}
    for label, spec in definitions.items():
        expect = spec[3]
        # Known release bug only for nonempty implicit sparse terminal pages.
        observed = (
            [] if side == "A" and (label.startswith(("sparse_page", "sparse_csv"))) else expect
        )
        receipts[label] = {"expect": expect, "required_observed": observed, "samples_ns": []}
    rng = random.Random(143 + block)
    for rep in range(reps + 1):
        order = list(definitions)
        rng.shuffle(order)
        for label in order:
            value, ns = consumer(client, keys, definitions[label])
            item = receipts[label]
            insist(
                value == item["required_observed"],
                f"{side}/{phase}/{label}: unexpected ordered consumer result",
            )
            item["actual"] = value
            if rep:
                item["samples_ns"].append(ns)
    # Distinct untimed pass: SQL statement count / driver execute time, not total DB time.
    counts = Counter()

    def before(conn, cursor, statement, params, ctx, many):
        ctx._auth_start = time.perf_counter_ns()
        counts["statements"] += 1
        if "run_history" in statement.lower() or "queued_runs" in statement.lower():
            counts["history_statements"] += 1

    def after(conn, cursor, statement, params, ctx, many):
        counts["execute_ns"] += time.perf_counter_ns() - ctx._auth_start

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    try:
        for label, spec in definitions.items():
            counts.clear()
            value, ns = consumer(client, keys, spec)
            insist(
                value == receipts[label]["actual"]
                and counts["statements"]
                and counts["history_statements"],
                "instrumented pass skipped actual database or changed output",
            )
            receipts[label]["probe"] = {**counts, "consumer_ns": ns}
    finally:
        event.remove(engine, "after_cursor_execute", after)
        event.remove(engine, "before_cursor_execute", before)
    return receipts


def main():
    # The worker is invoked by absolute path, with source prepended before importing any product.
    root, work, out = [Path(x).resolve() for x in sys.argv[1:4]]
    work.mkdir(exist_ok=False)
    sys.path.insert(0, str(root))
    refs = source_refs(root)
    src = verify_modules(root)
    side, backend, block, reps = sys.argv[4:]
    insist(side in ("A", "B") and int(reps) > 0, "invalid arm")
    logging.disable(logging.WARNING)
    with database(backend, work) as (client, engine, keys, db):
        measured, fixtures = {}, {}
        for phase in ("terminal", "queue"):
            fixtures[phase] = fixture(engine, phase)
            measured.update(measure(client, engine, keys, phase, side, int(block), int(reps)))
        receipt = {
            "side": side,
            "backend": db,
            "block": int(block),
            "fixtures": fixtures,
            "modules": src,
            "source": refs,
            "cases": measured,
        }
    insist(source_refs(root) == refs and verify_modules(root) == src, "source drift within trial")
    with out.open("x") as f:
        json.dump(receipt, f, sort_keys=True)


if __name__ == "__main__":
    main()
