"""Regression tests for P13 (indexes, WAL PRAGMA, batch processed_files, lease update-first)
and P18 (single-pass orjson transform_state + dirty-hash no-op skip)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import event, text

from tram.core.context import RunResult, RunStatus
from tram.persistence.db import (
    TramDB,
    TransformStateBudgetExceeded,
    _set_sqlite_busy_timeout,
)
from tram.pipeline.state_store import DbTransformStateStore, HttpTransformStateStore


class TestP13IndexesAndQueryPlans:
    def test_composite_and_sort_indexes_exist_and_are_used(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/idx.db")

        with db._engine.connect() as conn:
            indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type = 'index'")
                ).fetchall()
            }

        assert "idx_rh_pipeline_finished" in indexes
        assert "idx_rh_finished" in indexes
        assert "idx_qr_status_req" in indexes

        # Seed rows so SQLite query planner chooses the indexes cleanly
        now = datetime.now(UTC)
        for i in range(5):
            db.save_run(
                RunResult(
                    run_id=f"r-{i}",
                    pipeline_name="pipe-a" if i % 2 == 0 else "pipe-b",
                    status=RunStatus.SUCCESS,
                    started_at=now - timedelta(minutes=10 - i),
                    finished_at=now - timedelta(minutes=5 - i),
                    records_in=10,
                    records_out=10,
                    records_skipped=0,
                )
            )
        db.save_queued_run(
            run_id="q-1",
            pipeline_name="pipe-a",
            yaml_snapshot="pipeline:\n  name: pipe-a\n",
            requested_at=now,
            expires_at=now + timedelta(minutes=5),
        )

        with db._engine.connect() as conn:
            plan_pipe = " ".join(
                str(r[-1])
                for r in conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT * FROM run_history "
                        "WHERE pipeline_name = 'pipe-a' "
                        "ORDER BY finished_at DESC LIMIT 10"
                    )
                ).fetchall()
            )
            plan_all = " ".join(
                str(r[-1])
                for r in conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT * FROM run_history "
                        "ORDER BY finished_at DESC LIMIT 10"
                    )
                ).fetchall()
            )
            plan_qr = " ".join(
                str(r[-1])
                for r in conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN "
                        "SELECT * FROM queued_runs "
                        "WHERE status = 'queued' "
                        "ORDER BY requested_at"
                    )
                ).fetchall()
            )

        assert "idx_rh_pipeline_finished" in plan_pipe
        assert "idx_rh_finished" in plan_all
        assert "idx_qr_status_req" in plan_qr


class TestP13WalPragmaMovedToInit:
    def test_wal_enabled_on_init_and_not_executed_on_connect_hook(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/wal.db")
        with db._engine.connect() as conn:
            mode = conn.execute(text("PRAGMA journal_mode")).scalar()
            fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
        assert str(mode).lower() == "wal"
        assert fk == 1

        # Verify _set_sqlite_busy_timeout itself does NOT issue PRAGMA journal_mode
        executed_pragmas: list[str] = []

        class _FakeCursor:
            def execute(self, sql: str) -> None:
                executed_pragmas.append(sql)

            def close(self) -> None:
                pass

        class _FakeConn:
            def cursor(self) -> _FakeCursor:
                return _FakeCursor()

        _set_sqlite_busy_timeout(_FakeConn(), None)
        assert not any("journal_mode" in p.lower() for p in executed_pragmas)
        assert any("busy_timeout" in p.lower() for p in executed_pragmas)
        assert any("synchronous" in p.lower() for p in executed_pragmas)
        assert any("foreign_keys" in p.lower() for p in executed_pragmas)


class TestP13BatchProcessedFiles:
    def test_empty_list_returns_empty_set_with_zero_queries(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/pf_empty.db")
        queries: list[str] = []

        @event.listens_for(db._engine, "before_cursor_execute")
        def _count(conn, cursor, statement, params, context, executemany):
            queries.append(statement)

        assert db.get_processed_set("pipe", "src", []) == set()
        assert db.filter_processed_batch("pipe", "src", []) == set()
        assert db.mark_processed_many("pipe", "src", []) == 0
        assert queries == []

    def test_batch_lookup_uses_single_query_for_200_and_chunks_over_500(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/pf_batch.db")
        files_200 = [f"/data/file_{i:04d}.csv" for i in range(200)]
        marked = db.mark_processed_many("pipe-a", "s3://bucket", files_200[:100])
        assert marked == 100
        # Idempotent re-mark does not fail
        assert db.mark_processed_many("pipe-a", "s3://bucket", files_200[:100]) == 100

        queries: list[str] = []

        @event.listens_for(db._engine, "before_cursor_execute")
        def _count(conn, cursor, statement, params, context, executemany):
            queries.append(statement)

        found = db.get_processed_set("pipe-a", "s3://bucket", files_200)
        assert found == set(files_200[:100])
        assert len(queries) == 1

        # Isolation across pipeline_name / source_key
        assert db.get_processed_set("pipe-b", "s3://bucket", files_200) == set()
        assert db.get_processed_set("pipe-a", "s3://other", files_200) == set()

        # >500 files chunked into 3 queries (500 + 500 + 200)
        queries.clear()
        files_1200 = [f"/data/file_{i:04d}.csv" for i in range(1200)]
        found_1200 = db.filter_processed_batch("pipe-a", "s3://bucket", files_1200)
        assert found_1200 == set(files_200[:100])
        assert len(queries) == 3


class TestP13LeaseUpdateFirst:
    def test_lease_renewal_is_update_first_with_no_insert_and_preserves_expiry_guard(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/lease.db")
        t0 = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)

        # Cold path: initial acquire inserts row with fencing_epoch=1
        first = db.try_acquire_or_renew_lease("cluster-a", "mgr-1", ttl_seconds=30, now=t0)
        assert first["acquired"] is True
        assert first["fencing_epoch"] == 1

        # Hot path: renewal before expiry executes UPDATE first, zero INSERTs
        stmts: list[str] = []

        @event.listens_for(db._engine, "before_cursor_execute")
        def _record(conn, cursor, statement, params, context, executemany):
            stmts.append(statement.strip().upper())

        renewed = db.try_acquire_or_renew_lease(
            "cluster-a", "mgr-1", ttl_seconds=30, now=t0 + timedelta(seconds=10)
        )
        assert renewed["acquired"] is True
        assert renewed["fencing_epoch"] == 1
        assert stmts[0].startswith("UPDATE MANAGER_LEASES")
        assert not any(s.startswith("INSERT") for s in stmts)

        # Non-expired guard: once expired, even the same holder must go through
        # takeover and increment fencing_epoch rather than silently renewing.
        stmts.clear()
        after_expiry = db.try_acquire_or_renew_lease(
            "cluster-a", "mgr-1", ttl_seconds=30, now=t0 + timedelta(seconds=60)
        )
        assert after_expiry["acquired"] is True
        assert after_expiry["fencing_epoch"] == 2

        # Another holder while valid is rejected
        other = db.try_acquire_or_renew_lease(
            "cluster-a", "mgr-2", ttl_seconds=30, now=t0 + timedelta(seconds=70)
        )
        assert other["acquired"] is False
        assert other["holder_id"] == "mgr-1"


class TestP18TransformStateOrjsonAndNoopSkip:
    def test_save_transform_state_single_pass_orjson_and_noop_skip(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/ts.db")
        state = {"counter_delta:0": {"host1": {"v": 42, "t": "2026-12-11T00:00:00Z"}}}

        writes: list[str] = []

        @event.listens_for(db._engine, "before_cursor_execute")
        def _record(conn, cursor, statement, params, context, executemany):
            if "INSERT INTO TRANSFORM_STATE" in statement.upper():
                writes.append(statement)

        # Stdlib json.dumps must not be called on normal dict payloads
        with patch("tram.persistence.db.json.dumps", side_effect=AssertionError("stdlib json.dumps used")):
            db.save_transform_state("pipe-1", state, "sha-v1", updated_by="run-1")
            assert len(writes) == 1

            # Identical (config_sha256, state) -> dirty-hash no-op skip (0 DB writes)
            db.save_transform_state("pipe-1", state, "sha-v1", updated_by="run-2")
            assert len(writes) == 1

            # Changed state -> writes
            state2 = {"counter_delta:0": {"host1": {"v": 99, "t": "2026-12-11T00:01:00Z"}}}
            db.save_transform_state("pipe-1", state2, "sha-v1", updated_by="run-3")
            assert len(writes) == 2

            # Changed config_sha256 -> writes
            db.save_transform_state("pipe-1", state2, "sha-v2", updated_by="run-4")
            assert len(writes) == 3

        # Deleting state invalidates the dirty-hash cache so re-saving writes again
        db.delete_transform_state("pipe-1")
        db.save_transform_state("pipe-1", state2, "sha-v2", updated_by="run-5")
        assert len(writes) == 4

        loaded = db.load_transform_state("pipe-1")
        assert loaded is not None
        assert loaded["state"] == state2
        assert loaded["config_sha256"] == "sha-v2"

    def test_db_state_store_encodes_once_and_skips_unchanged_puts(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path}/ts_store.db")
        store = DbTransformStateStore(db)
        state = {"counter_delta:0": {"k": {"v": 7}}}

        with patch.object(db, "save_transform_state", wraps=db.save_transform_state) as spy:
            store.put("pipe-a", state, "sha1", run_id="r1")
            store.put("pipe-a", state, "sha1", run_id="r2")  # unchanged -> skipped
            assert spy.call_count == 1
            assert isinstance(spy.call_args.kwargs.get("pre_encoded"), bytes)

            # Mutated state triggers a second save
            store.put("pipe-a", {"counter_delta:0": {"k": {"v": 8}}}, "sha1", run_id="r3")
            assert spy.call_count == 2

        loaded = store.get("pipe-a")
        assert loaded is not None
        assert loaded.state == {"counter_delta:0": {"k": {"v": 8}}}

    def test_http_state_store_uses_orjson_backward_compat_json_and_skips_unchanged(self):
        requests_seen: list[tuple[str, dict, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append((request.method, dict(request.headers), request.content))
            return httpx.Response(200, json={"ok": True})

        store = HttpTransformStateStore(
            "http://mgr:8765", "api-key-1", transport=httpx.MockTransport(handler)
        )
        state = {"counter_delta:0": {"k": {"v": 10}}}

        store.put("pipe-x", state, config_sha256="sha-a", run_id="run-1")
        assert len(requests_seen) == 1
        method, headers, body = requests_seen[0]
        assert method == "PUT"
        assert headers.get("x-api-key") == "api-key-1"
        assert headers.get("content-type") == "application/json"
        parsed = json.loads(body)
        assert parsed == {"state": state, "config_sha256": "sha-a", "run_id": "run-1"}

        # Identical state + config_sha256 -> no-op skip (0 extra HTTP PUTs)
        store.put("pipe-x", state, config_sha256="sha-a", run_id="run-2")
        assert len(requests_seen) == 1

        # Changed state -> sends PUT
        state_next = {"counter_delta:0": {"k": {"v": 11}}}
        store.put("pipe-x", state_next, config_sha256="sha-a", run_id="run-3")
        assert len(requests_seen) == 2
        assert json.loads(requests_seen[1][2])["state"] == state_next

    def test_byte_budget_enforced_with_orjson_encoding(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_TRANSFORM_MAX_STATE_BYTES", "32")
        db = TramDB(url=f"sqlite:///{tmp_path}/ts_budget.db")
        with pytest.raises(TransformStateBudgetExceeded, match="TRAM_TRANSFORM_MAX_STATE_BYTES"):
            db.save_transform_state("pipe-big", {"k": "x" * 100}, "sha")
