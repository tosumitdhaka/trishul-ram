"""Processed-file HTTP routes: fast happy path, durable failure isolation."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from tram.api.routers.internal import router
from tram.persistence.db import TramDB

PREFIX = "/api/internal/processed-files/"


@pytest.fixture
def app_db(tmp_path):
    app = FastAPI()
    app.include_router(router)
    db = app.state.db = TramDB(url=f"sqlite:///{tmp_path}/tracking.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        yield app, client, db
    db.close()


def payload(items, pipeline="p"):
    return {
        "pipeline_name": pipeline,
        "files": [{"source_key": source, "filepath": path} for source, path in items],
    }


def durable(db):
    with db._engine.connect() as c:
        return {(p, s, f): t for p, s, f, t in c.execute(text(
            "SELECT pipeline_name, source_key, filepath, processed_at FROM processed_files"
        ))}


@contextmanager
def statements(db):
    counts = dict(inserts=0, selects=0, commits=0)

    def cursor(conn, cursor, statement, params, context, executemany):
        sql = statement.strip().upper()
        if "PROCESSED_FILES" in sql:
            counts["inserts"] += int(sql.startswith("INSERT"))
            counts["selects"] += int(sql.startswith("SELECT"))

    def commit(conn):
        counts["commits"] += 1

    event.listen(db._engine, "before_cursor_execute", cursor)
    event.listen(db._engine, "commit", commit)
    try:
        yield counts
    finally:
        event.remove(db._engine, "before_cursor_execute", cursor)
        event.remove(db._engine, "commit", commit)


@pytest.mark.parametrize("n,queries", [(0, 0), (1, 1), (10, 1), (500, 1), (501, 2), (1000, 2)])
def test_disk_api_batches_and_bind_limits(app_db, n, queries):
    _, client, db = app_db
    body = payload([("src", f"f{i}") for i in range(n)])
    with statements(db) as c:
        assert client.post(PREFIX + "check", json=body).json() == {"processed": [False] * n}
        assert client.post(PREFIX + "mark", json=body).json() == {"ok": True}
    assert c == {"selects": queries, "commits": int(n > 0), "inserts": int(n > 0)}
    assert set(durable(db)) == {("p", "src", f"f{i}") for i in range(n)}


def test_empty_and_singleton_use_original_db_methods(app_db, monkeypatch):
    _, client, db = app_db
    calls = []
    old_check = db.is_processed
    old_mark = db.mark_processed

    def direct_check(*args):
        calls.append(("check", *args))
        return old_check(*args)

    def direct_mark(*args):
        calls.append(("mark", *args))
        return old_mark(*args)

    def forbidden(*args):
        pytest.fail("empty/singleton request used a batch helper")

    monkeypatch.setattr(db, "is_processed", direct_check)
    monkeypatch.setattr(db, "mark_processed", direct_mark)
    monkeypatch.setattr(db, "get_processed_set", forbidden)
    monkeypatch.setattr(db, "mark_processed_many", forbidden)
    assert client.post(PREFIX + "check", json=payload([])).json() == {"processed": []}
    assert client.post(PREFIX + "mark", json=payload([])).json() == {"ok": True}
    assert calls == []
    one = payload([("s", "a")])
    assert client.post(PREFIX + "check", json=one).json() == {"processed": [False]}
    assert client.post(PREFIX + "mark", json=one).json() == {"ok": True}
    assert client.post(PREFIX + "check", json=one).json() == {"processed": [True]}
    assert calls == [("check", "p", "s", "a"), ("mark", "p", "s", "a"), ("check", "p", "s", "a")]


def test_input_order_duplicates_and_namespaces(app_db):
    _, client, db = app_db
    db.mark_processed("other", "A", "not-mine")
    keys = [("A", "x"), ("B", "y"), ("B", "y"), ("A", "z"), ("A", "x")]
    body = payload(keys)
    assert client.post(PREFIX + "mark", json=body).json() == {"ok": True}
    rows = durable(db)
    assert client.post(PREFIX + "mark", json=body).json() == {"ok": True}
    assert durable(db) == rows  # idempotent, including original timestamps
    probe = payload([("B", "x"), ("A", "x"), ("A", "not-mine"), ("B", "y"), ("A", "x")])
    assert client.post(PREFIX + "check", json=probe).json() == {
        "processed": [False, True, False, True, True]}


def test_one_bad_row_does_not_lose_unaffected_marks(app_db):
    _, client, db = app_db
    with db._engine.begin() as c:
        c.execute(text(
            "CREATE TRIGGER reject_one BEFORE INSERT ON processed_files "
            "WHEN NEW.filepath='bad' BEGIN SELECT RAISE(ABORT,'unavailable'); END"
        ))
    items = [("A", "old"), ("A", "good1"), ("A", "bad"), ("A", "good2"),
             ("B", "good1"), ("B", "good2"), ("A", "bad"), ("A", "good1")]
    db.mark_processed("p", "A", "old")
    original = durable(db)
    resp = client.post(PREFIX + "mark", json=payload(items))
    assert (resp.status_code, resp.json()) == (200, {"ok": True})
    result = durable(db)
    assert set(result) == {("p", s, f) for s, f in items if f != "bad"}
    assert result["p", "A", "old"] == original["p", "A", "old"]


@pytest.mark.parametrize("readback_lost", [False, True])
def test_lost_commit_receipt_preserves_first_timestamps(app_db, monkeypatch, readback_lost):
    _, client, db = app_db
    batch = db.mark_processed_many
    saved = {}
    singles = []

    def lost(*args):
        assert batch(*args) == 2
        saved.update(durable(db))  # actually committed; response was lost
        return 0

    single = db.mark_processed

    def replay(*args):
        singles.append(args)
        single(*args)

    monkeypatch.setattr(db, "mark_processed_many", lost)
    monkeypatch.setattr(db, "mark_processed", replay)
    if readback_lost:
        def unavailable(*args):
            raise RuntimeError("readback unavailable")
        monkeypatch.setattr(db, "get_processed_set", unavailable)
    items = [("s", "a"), ("s", "a"), ("s", "b")]
    assert client.post(PREFIX + "mark", json=payload(items)).json() == {"ok": True}
    assert set(saved) == {("p", "s", "a"), ("p", "s", "b")}
    assert durable(db) == saved
    assert singles == ([("p", s, f) for s, f in items] if readback_lost else [])


def test_unavailable_store_never_turns_check_into_false(app_db):
    app, client, db = app_db
    items = payload([("s", "a"), ("s", "b")])
    app.state.controller = SimpleNamespace(is_leader=False)
    assert client.post(PREFIX + "mark", json=items).status_code == 503
    assert not durable(db)
    app.state.controller = SimpleNamespace(is_leader=True)
    with db._engine.begin() as c:
        c.execute(text("DROP TABLE processed_files"))
    assert client.post(PREFIX + "check", json=items).status_code == 500
    # The pre-existing best-effort mark endpoint does not report durable
    # success for individual keys, even though it acknowledges the request.
    assert client.post(PREFIX + "mark", json=items).json() == {"ok": True}
    app.state.db = None
    for action in ("check", "mark"):
        assert client.post(PREFIX + action, json=items).status_code == 503
