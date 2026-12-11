"""Phase 4 unit tests — journal GC/recovery (M3), health/ready (M4),
idempotent pre-auth admission (M5), post-start & completion fallback (M11),
token binding (M12), and v1.13.0 SQLite journal outbox migration (M13).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from tram.agent.auth_tokens import mint_start_authorization
from tram.agent.journal import JournalUnavailableError, WorkerJournal
from tram.agent.server import (
    _drain_outbox_once,
    create_worker_app,
)

_MINIMAL_YAML = """\
name: test-pipe
schedule:
  type: manual
source:
  type: local
  path: /tmp/in
serializer_in:
  type: json
sinks:
  - type: local
    path: /tmp/out
"""

SECRET = "phase4-test-secret"
_T0_DT = datetime(2026, 6, 1, tzinfo=UTC)
T0 = int(_T0_DT.timestamp())


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._t = start or _T0_DT

    def __call__(self) -> datetime:
        return self._t

    def advance(self, seconds: float) -> None:
        self._t += timedelta(seconds=seconds)

    def rewind(self, seconds: float) -> None:
        self._t -= timedelta(seconds=seconds)


def _mint(
    app,
    *,
    attempt_id="a1",
    run_id="r1",
    generation=1,
    slot_id="s1",
    ttl_s=300,
    secret=SECRET,
    issued_at_unix=T0,
):
    return mint_start_authorization(
        secret=secret,
        run_id=run_id,
        attempt_id=attempt_id,
        generation=generation,
        worker_session=app.state.worker_session,
        slot_id=slot_id,
        issued_at_unix=issued_at_unix,
        ttl_s=ttl_s,
    )


# ── M3: Journal GC, reservation retention pruning, clock recovery ──────────


class TestM3JournalLifecycle:
    def test_cleanup_retention_prunes_old_terminal_reservations(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRAM_WORKER_JOURNAL_AUDIT_RETENTION_S", "60")
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        try:
            # Admit two attempts; mark one completed, leave one running.
            app = create_worker_app(worker_id="w0", journal=j)
            t1 = _mint(app, attempt_id="a-done", run_id="r1", slot_id="s1")
            t2 = _mint(app, attempt_id="a-live", run_id="r2", slot_id="s2")
            j.validate_and_admit(t1, "test-pipe", worker_session=app.state.worker_session, current_secret=SECRET)
            j.validate_and_admit(t2, "test-pipe", worker_session=app.state.worker_session, current_secret=SECRET)
            j.mark_running("a-done")
            j.mark_running("a-live")
            j.record_completion_and_enqueue("a-done", "{}")
            for row in j.fetch_due_outbox(limit=10):
                j.mark_acked(row.attempt_id)

            # Before retention window elapses, nothing terminal is pruned.
            rep_early = j.cleanup_retention()
            assert rep_early.reservations_deleted == 0

            # Advance past retention window: completed reservation is pruned, active stays.
            clock.advance(120)
            rep_late = j.cleanup_retention()
            assert rep_late.reservations_deleted == 1
            assert j.get_attempt("a-live") is not None
        finally:
            j.close()

    def test_recover_clock_endpoint_clears_wedge_and_requires_auth(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        monkeypatch.setenv("TRAM_API_KEY", "secret-key")
        monkeypatch.setenv("TRAM_API_AUTH_MODE", "enforce")
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)

            # Admit at T0 -> advances watermark to T0.
            tok = _mint(app, attempt_id="a1", run_id="r1")
            j.validate_and_admit(tok, "test-pipe", worker_session=app.state.worker_session, current_secret=SECRET)

            # Rewind clock beyond skew -> clock wedged!
            clock.rewind(600)
            assert client.get("/agent/ready").status_code == 503
            health = client.get("/agent/health").json()
            assert health["ready"] is False
            assert health["clock_admitting"] is False

            # Unauthenticated recovery call rejected with 401.
            assert client.post("/agent/journal/recover-clock").status_code == 401

            # Authenticated recovery call advances epoch and restores readiness.
            resp = client.post(
                "/agent/journal/recover-clock",
                headers={"X-API-Key": "secret-key"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["recovered"] is True
            assert body["session_epoch"] >= 2
            assert client.get("/agent/ready").status_code == 200
        finally:
            j.close()

    def test_lifespan_periodic_gc_wakes_on_request_journal_gc(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        gc_called = threading.Event()
        orig_gc = j.gc_expired

        def _spy_gc(*args, **kwargs):
            gc_called.set()
            return orig_gc(*args, **kwargs)

        j.gc_expired = _spy_gc  # type: ignore[method-assign]
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            with TestClient(app):
                app.state.worker.request_journal_gc()
                assert gc_called.wait(timeout=3.0)
        finally:
            j.close()


# ── M4: /agent/health & /agent/ready truthfulness ──────────────────────────


class TestM4HealthAndReady:
    def test_health_surfaces_ready_admission_and_journal_state(self, tmp_path):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)

            h = client.get("/agent/health").json()
            assert h["ready"] is True
            assert h["admission_state"] == "admitting"
            assert h["journal_state"] == "ok"
            assert client.get("/agent/ready").status_code == 200

            # Draining closes readiness while keeping health 200.
            app.state.worker.begin_drain(time.monotonic() + 30.0)
            h_drain = client.get("/agent/health").json()
            assert h_drain["ready"] is False
            assert h_drain["admission_state"] == "draining"
            assert h_drain["journal_state"] == "ok"
            assert client.get("/agent/ready").status_code == 503
        finally:
            j.close()

    def test_ready_503_on_corrupt_or_quota_full_journal(self, tmp_path):
        bad_path = tmp_path / "corrupt.db"
        bad_path.write_bytes(b"not a sqlite database at all")
        j = WorkerJournal(bad_path, clock=FakeClock())
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)
            h = client.get("/agent/health").json()
            assert h["ready"] is False
            assert h["journal_state"] in ("corrupt", "unavailable")
            assert h["admission_state"] == "admitting"
            assert client.get("/agent/ready").status_code == 503
        finally:
            j.close()


# ── M5: Pre-auth idempotent lookup before drain_event & slot reservation ───


class TestM5PreAuthIdempotentLookup:
    def test_duplicate_retry_returns_200_even_when_draining_and_slots_full(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        monkeypatch.setenv("TRAM_WORKER_BATCH_SLOTS", "1")
        gate = threading.Event()

        def _slow_batch(*args, **kwargs):
            gate.wait(timeout=5)
            return SimpleNamespace(
                records_in=1, records_out=1, records_skipped=0,
                bytes_in=10, bytes_out=10, errors=[], spool=None,
            )

        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)
            tok1 = _mint(app, attempt_id="a1", run_id="r1", generation=1, slot_id="s1")

            with patch("tram.pipeline.executor.PipelineExecutor.batch_run", side_effect=_slow_batch):
                r1 = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r1",
                    "attempt_id": "a1",
                    "generation": 1,
                    "slot_id": "s1",
                    "schedule_type": "batch",
                    "authorization": tok1,
                })
                assert r1.status_code == 202

                # Slot is now full (1/1). Duplicate retry of a1 MUST return 200!
                r_dup_full = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r1",
                    "attempt_id": "a1",
                    "generation": 1,
                    "slot_id": "s1",
                    "schedule_type": "batch",
                    "authorization": tok1,
                })
                assert r_dup_full.status_code == 200
                assert r_dup_full.json()["already_admitted"] is True

                # Genuinely new attempt gets 429 (slot full).
                tok2 = _mint(app, attempt_id="a2", run_id="r2", generation=1, slot_id="s2")
                r_new_full = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r2",
                    "schedule_type": "batch",
                    "authorization": tok2,
                })
                assert r_new_full.status_code == 503

                # Now enter drain mode: duplicate retry of a1 STILL returns 200!
                app.state.worker.begin_drain(time.monotonic() + 30.0)
                r_dup_drain = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r1",
                    "schedule_type": "batch",
                    "authorization": tok1,
                })
                assert r_dup_drain.status_code == 200
                assert r_dup_drain.json()["already_admitted"] is True

                # Conflicting identity retry returns 409 even during drain.
                tok_conflict = _mint(
                    app, attempt_id="a1", run_id="r1", generation=99, slot_id="s1"
                )
                r_conflict = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r1",
                    "schedule_type": "batch",
                    "authorization": tok_conflict,
                })
                assert r_conflict.status_code == 409

                # New attempt during drain returns 503.
                r_new_drain = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r2",
                    "schedule_type": "batch",
                    "authorization": tok2,
                })
                assert r_new_drain.status_code == 503
                gate.set()
        finally:
            gate.set()
            j.close()


# ── M11: Post-start journal guard & authorized completion fallback ─────────


class TestM11JournalFaultTolerance:
    def test_post_start_mark_running_failure_still_returns_202(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        done = threading.Event()

        def _fast_batch(*args, **kwargs):
            done.set()
            return SimpleNamespace(
                records_in=1, records_out=1, records_skipped=0,
                bytes_in=10, bytes_out=10, errors=[], spool=None,
            )

        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)
            tok = _mint(app, attempt_id="a-guard", run_id="r-guard")

            with (
                patch.object(j, "mark_running", side_effect=JournalUnavailableError("disk hiccup")),
                patch("tram.pipeline.executor.PipelineExecutor.batch_run", side_effect=_fast_batch),
            ):
                resp = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r-guard",
                    "schedule_type": "batch",
                    "authorization": tok,
                })
                assert resp.status_code == 202
                assert done.wait(timeout=3.0)
        finally:
            j.close()

    def test_authorized_completion_falls_back_to_direct_post_on_journal_error(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        posted_payloads: list[dict] = []
        posted_event = threading.Event()

        def _fake_post_complete(
            callback_url, run_id, pipeline_name, worker_id, status, *args, **kwargs
        ):
            posted_payloads.append({
                "callback_url": callback_url,
                "run_id": run_id,
                "status": status,
                "attempt_id": kwargs.get("attempt_id"),
                "generation": kwargs.get("generation"),
            })
            posted_event.set()

        def _fast_batch(*args, **kwargs):
            return SimpleNamespace(
                records_in=2, records_out=2, records_skipped=0,
                bytes_in=20, bytes_out=20, errors=[], spool=None,
            )

        try:
            app = create_worker_app(
                worker_id="w0", manager_url="http://manager", journal=j
            )
            client = TestClient(app)
            tok = _mint(app, attempt_id="a-fb", run_id="r-fb", generation=7)

            with (
                patch.object(
                    j,
                    "record_completion_and_enqueue",
                    side_effect=JournalUnavailableError("readonly fs"),
                ),
                patch("tram.agent.server._post_run_complete", side_effect=_fake_post_complete),
                patch("tram.pipeline.executor.PipelineExecutor.batch_run", side_effect=_fast_batch),
            ):
                resp = client.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r-fb",
                    "schedule_type": "batch",
                    "authorization": tok,
                })
                assert resp.status_code == 202
                assert posted_event.wait(timeout=3.0)

            assert len(posted_payloads) == 1
            assert posted_payloads[0]["run_id"] == "r-fb"
            assert posted_payloads[0]["attempt_id"] == "a-fb"
            assert posted_payloads[0]["generation"] == 7
        finally:
            j.close()


# ── M12: Token binding & body-vs-token conflict rejection ──────────────────


class TestM12TokenBinding:
    def test_admission_result_exposes_verified_claims(self, tmp_path):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            tok = _mint(
                app, attempt_id="a-bind", run_id="r-bind", generation=4, slot_id="slot-9"
            )
            res = j.validate_and_admit(
                tok, "test-pipe", worker_session=app.state.worker_session, current_secret=SECRET
            )
            assert res.outcome == "admitted"
            assert res.run_id == "r-bind"
            assert res.generation == 4
            assert res.slot_id == "slot-9"
        finally:
            j.close()

    @pytest.mark.parametrize(
        "field,bad_value",
        [
            ("run_id", "wrong-run"),
            ("attempt_id", "wrong-attempt"),
            ("generation", 999),
            ("slot_id", "wrong-slot"),
        ],
    )
    def test_conflicting_body_fields_rejected_400(
        self, tmp_path, monkeypatch, field, bad_value
    ):
        clock = FakeClock()
        j = WorkerJournal(tmp_path / "j.db", clock=clock)
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)
        try:
            app = create_worker_app(worker_id="w0", journal=j)
            client = TestClient(app)
            tok = _mint(
                app, attempt_id="a-ok", run_id="r-ok", generation=2, slot_id="s-ok"
            )
            body = {
                "pipeline_name": "test-pipe",
                "yaml_text": _MINIMAL_YAML,
                "run_id": "r-ok",
                "attempt_id": "a-ok",
                "generation": 2,
                "slot_id": "s-ok",
                "schedule_type": "batch",
                "authorization": tok,
            }
            body[field] = bad_value
            resp = client.post("/agent/run", json=body)
            assert resp.status_code in (400, 409)
            # Nothing should have been admitted to the journal.
            assert j.get_attempt("a-ok") is None
        finally:
            j.close()


# ── M13: v1.13.0 SQLite journal upgrade migration & callback_url outbox ────


class TestM13JournalUpgradeAndCallbackUrl:
    def test_v1_13_0_journal_upgrades_outbox_with_callback_url_idempotently(
        self, tmp_path
    ):
        """Pre-v1.14 SQLite journal without outbox.callback_url migrates cleanly."""
        db_path = tmp_path / "v113_journal.db"
        # Bootstrap a journal, then downgrade its outbox table to the exact v1.13.0
        # schema (without callback_url) and seed a pre-upgrade outbox row.
        j0 = WorkerJournal(db_path, clock=FakeClock())
        j0.close()
        conn = sqlite3.connect(str(db_path))
        try:
            conn.executescript(
                """
                DROP TABLE outbox;
                CREATE TABLE outbox (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    attempt_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    next_attempt_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT
                );
                INSERT INTO outbox (
                    attempt_id, kind, payload_json, created_at, next_attempt_at, attempts
                )
                VALUES (
                    'legacy-a0', 'run_complete', '{"run_id":"r0","status":"success"}',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 0
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

        # First open migrates outbox with callback_url column.
        j1 = WorkerJournal(db_path, clock=FakeClock())
        try:
            cols = [
                row[1]
                for row in j1._conn.execute("PRAGMA table_info(outbox)").fetchall()
            ]
            assert "callback_url" in cols

            due = j1.fetch_due_outbox(limit=10)
            assert len(due) == 1
            assert due[0].attempt_id == "legacy-a0"
            assert due[0].callback_url is None

            # New completion persists explicit callback_url.
            j1.record_completion_and_enqueue(
                "a-custom-cb",
                json.dumps({"run_id": "r-cb", "status": "success"}),
                run_id="r-cb",
                callback_url="http://custom-callback.internal/hook",
            )
            due2 = j1.fetch_due_outbox(limit=10)
            by_id = {r.attempt_id: r for r in due2}
            assert by_id["a-custom-cb"].callback_url == "http://custom-callback.internal/hook"
        finally:
            j1.close()

        # Second open is idempotent (no OperationalError: duplicate column name).
        j2 = WorkerJournal(db_path, clock=FakeClock())
        try:
            posted_urls: list[str] = []

            def _handler(request: httpx.Request) -> httpx.Response:
                posted_urls.append(str(request.url))
                return httpx.Response(200, json={"ok": True})

            transport = httpx.MockTransport(_handler)
            with httpx.Client(transport=transport) as client:
                _drain_outbox_once(
                    j2,
                    manager_url="http://default-manager",
                    api_key="",
                    client=client,
                )

            assert "http://default-manager/api/internal/run-complete" in posted_urls
            assert "http://custom-callback.internal/hook" in posted_urls
        finally:
            j2.close()


class TestAdversarialReviewRegressions:
    def test_corrupt_journal_returns_503_not_500_on_lookup_and_admit(
        self, tmp_path, monkeypatch
    ):
        """M5 regression: JournalUnavailableError returns 503 (not 500) at both sites."""
        monkeypatch.setenv("TRAM_AUTH_SESSION_SECRET", SECRET)

        # Site 1: corrupt journal raises JournalUnavailableError in lookup_authorized_attempt.
        bad_path = tmp_path / "corrupt.db"
        bad_path.write_bytes(b"corrupt sqlite bytes")
        j_bad = WorkerJournal(bad_path, clock=FakeClock())
        try:
            app_bad = create_worker_app(worker_id="w0", journal=j_bad)
            client_bad = TestClient(app_bad, raise_server_exceptions=False)
            tok = _mint(app_bad, attempt_id="a-corrupt", run_id="r-corrupt")
            resp = client_bad.post("/agent/run", json={
                "pipeline_name": "test-pipe",
                "yaml_text": _MINIMAL_YAML,
                "run_id": "r-corrupt",
                "schedule_type": "batch",
                "authorization": tok,
            })
            assert resp.status_code == 503
            assert resp.json()["detail"]["admission"] == "closed"
        finally:
            j_bad.close()

        # Site 2: lookup succeeds (new attempt), validate_and_admit raises JournalUnavailableError.
        j_ok = WorkerJournal(tmp_path / "ok.db", clock=FakeClock())
        try:
            app_ok = create_worker_app(worker_id="w0", journal=j_ok)
            client_ok = TestClient(app_ok, raise_server_exceptions=False)
            tok2 = _mint(app_ok, attempt_id="a-admit-err", run_id="r-admit-err")
            with patch.object(
                j_ok,
                "validate_and_admit",
                side_effect=JournalUnavailableError("journal unavailable: disk full"),
            ):
                resp2 = client_ok.post("/agent/run", json={
                    "pipeline_name": "test-pipe",
                    "yaml_text": _MINIMAL_YAML,
                    "run_id": "r-admit-err",
                    "schedule_type": "batch",
                    "authorization": tok2,
                })
            assert resp2.status_code == 503
            assert resp2.json()["detail"]["admission"] == "closed"
            # Reserved slot must have been released.
            assert app_ok.state.worker.try_reserve_slot("batch", 1) is True
            app_ok.state.worker.release_slot("batch")
        finally:
            j_ok.close()

    def test_txn_converts_mid_run_operational_and_database_errors(self, tmp_path):
        """M11 regression: _txn translates OperationalError/DatabaseError to JournalUnavailableError."""
        # OperationalError -> fatal unavailable + JournalUnavailableError.
        j_op = WorkerJournal(tmp_path / "op.db", clock=FakeClock())
        try:
            j_op._ensure_open()

            def _raise_op(_conn):
                raise sqlite3.OperationalError("database or disk is full")

            with pytest.raises(JournalUnavailableError, match="disk is full"):
                j_op._txn(_raise_op)
            assert j_op.health().state == "unavailable"
        finally:
            j_op.close()

        # Non-IntegrityError DatabaseError -> fatal corrupt + quarantine + JournalUnavailableError.
        j_db = WorkerJournal(tmp_path / "db.db", clock=FakeClock())
        try:
            j_db._ensure_open()

            def _raise_corrupt(_conn):
                raise sqlite3.DatabaseError("database disk image is malformed")

            with pytest.raises(JournalUnavailableError, match="malformed"):
                j_db._txn(_raise_corrupt)
            assert j_db.health().state == "corrupt"
            quarantined = list(tmp_path.glob("db.db.corrupt-*"))
            assert len(quarantined) >= 1
        finally:
            j_db.close()

        # IntegrityError must still propagate unchanged.
        j_int = WorkerJournal(tmp_path / "int.db", clock=FakeClock())
        try:
            j_int._ensure_open()

            def _raise_int(_conn):
                raise sqlite3.IntegrityError("UNIQUE constraint failed")

            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                j_int._txn(_raise_int)
            assert j_int.health().state == "ok"
        finally:
            j_int.close()
