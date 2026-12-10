"""Regression unit tests for all 14 v1.11.0 release-gate hardening findings."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
import types
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from tram.alerts.evaluator import AlertEvaluator
from tram.api.auth import (
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    create_token,
    generate_api_key,
)
from tram.api.middleware import APIKeyMiddleware, _is_key_expired
from tram.api.routers import dlq as dlq_router
from tram.api.routers import health as health_router
from tram.api.routers import internal as internal_router
from tram.api.routers import keys as keys_router
from tram.api.routers import pipelines as pipelines_router
from tram.api.routers import runs as runs_router
from tram.api.routers import stats as stats_router
from tram.connectors.gnmi.source import GnmiSource
from tram.connectors.kafka.sink import KafkaSink
from tram.connectors.opensearch.sink import OpenSearchSink, _parse_retry_after
from tram.connectors.s3.sink import S3Sink
from tram.core.config import AppConfig
from tram.core.context import RunResult, RunStatus
from tram.core.exceptions import SinkError, StaleLeaderError
from tram.core.log_config import get_log_hub
from tram.models.pipeline import AlertRuleConfig, PipelineConfig
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml
from tram.transforms.window_aggregate import WindowAggregateTransform


def _minimal_yaml(
    name: str,
    *,
    alerts_yaml: str = "",
    schedule_type: str = "manual",
    src_path: str = "/tmp/in",
    out_path: str = "/tmp/out",
) -> str:
    sched = "  type: manual" if schedule_type == "manual" else "  type: interval\n  interval_seconds: 3600"
    return f"""
name: {name}
enabled: true
schedule:
{sched}
source:
  type: local
  path: {src_path}
  file_pattern: "*.json"
serializer_in:
  type: json
serializer_out:
  type: json
sinks:
  - type: local
    path: {out_path}
    filename_template: "{name}.json"
{alerts_yaml}
"""


def _seed_key(
    db: TramDB,
    name: str,
    role: str,
    *,
    allowed_pipelines: list[str] | None = None,
    expires_at: str | None = None,
) -> str:
    raw, prefix, kh = generate_api_key()
    db.create_api_key(
        name=name,
        key_hash=kh,
        key_prefix=prefix,
        role=role,
        allowed_pipelines=allowed_pipelines,
        expires_at=expires_at,
    )
    return raw


def _build_hardening_app(
    tmp_path: Path,
    *,
    legacy_api_key: str = "",
    auth_users: str = "",
) -> tuple[FastAPI, TramDB, PipelineController]:
    db = TramDB(f"sqlite:///{tmp_path / 'hardening.db'}")
    ctrl = PipelineController(db=db)
    mgr = ctrl.manager

    app = FastAPI()
    app.state.config = replace(AppConfig.from_env(), api_key=legacy_api_key, auth_users=auth_users)
    app.state.db = db
    app.state.controller = ctrl
    app.state.manager = mgr
    app.state.stats_store = None
    app.state.worker_pool = None
    app.add_middleware(APIKeyMiddleware)

    app.include_router(pipelines_router.router)
    app.include_router(runs_router.router)
    app.include_router(stats_router.router)
    app.include_router(health_router.router)
    app.include_router(keys_router.router)
    app.include_router(dlq_router.router)
    app.include_router(internal_router.router)
    return app, db, ctrl


# ── Critical #1: /api/internal/* RBAC & scoping ──────────────────────────────


class TestCritical1InternalEndpointRBAC:
    def test_low_privilege_and_scoped_keys_rejected_with_403_on_internal(self, tmp_path):
        app, db, _ = _build_hardening_app(
            tmp_path, legacy_api_key="legacy-worker-secret", auth_users="bob:pass"
        )
        viewer_key = _seed_key(db, "v1", ROLE_VIEWER)
        operator_key = _seed_key(db, "o1", ROLE_OPERATOR)
        scoped_admin_key = _seed_key(db, "sa1", ROLE_ADMIN, allowed_pipelines=["staging-*"])
        unrestricted_admin_key = _seed_key(db, "ua1", ROLE_ADMIN, allowed_pipelines=None)
        viewer_bearer = create_token("bob", role=ROLE_VIEWER, allowed_pipelines=["staging-*"])

        client = TestClient(app)
        payload = {"pipeline_name": "prod-1", "run_id": "r1", "status": "success"}

        for hdr in (
            {"X-API-Key": viewer_key},
            {"X-API-Key": operator_key},
            {"X-API-Key": scoped_admin_key},
            {"Authorization": f"Bearer {viewer_bearer}"},
        ):
            r1 = client.post("/api/internal/run-complete", headers=hdr, json=payload)
            assert r1.status_code == 403
            r2 = client.put(
                "/api/internal/transform-state/prod-1",
                headers=hdr,
                json={"state": {}},
            )
            assert r2.status_code == 403
            r3 = client.post(
                "/api/internal/processed-files/mark",
                headers=hdr,
                json={"pipeline": "prod-1", "source_key": "s", "files": ["a.json"]},
            )
            assert r3.status_code == 403

        # Legacy worker key and unrestricted admin key still succeed
        ok_legacy = client.post(
            "/api/internal/run-complete",
            headers={"X-API-Key": "legacy-worker-secret"},
            json=payload,
        )
        assert ok_legacy.status_code == 200

        ok_admin = client.post(
            "/api/internal/run-complete",
            headers={"X-API-Key": unrestricted_admin_key},
            json=payload,
        )
        assert ok_admin.status_code == 200
        db.close()


# ── Critical #2: WS /api/pipelines/*/logs/stream wildcard scoping ────────────


class TestCritical2WebSocketWildcardScoping:
    def test_scoped_key_and_bearer_rejected_on_wildcard_log_stream(self, tmp_path):
        app, db, ctrl = _build_hardening_app(tmp_path, auth_users="alice:pass")
        ctrl.register(load_pipeline_from_yaml(_minimal_yaml("prod-1")), _minimal_yaml("prod-1"))
        ctrl.register(load_pipeline_from_yaml(_minimal_yaml("staging-1")), _minimal_yaml("staging-1"))

        scoped_key = _seed_key(db, "scoped-v", ROLE_VIEWER, allowed_pipelines=["prod-*"])
        empty_scope_key = _seed_key(db, "empty-v", ROLE_VIEWER, allowed_pipelines=[])
        admin_key = _seed_key(db, "admin-all", ROLE_ADMIN, allowed_pipelines=None)
        scoped_bearer = create_token("alice", role=ROLE_VIEWER, allowed_pipelines=["prod-*"])

        client = TestClient(app)
        hub = get_log_hub()
        hub.clear()

        # Wildcard rejected with 1008 for scoped API keys and scoped Bearer tokens
        for hdrs, qs in (
            ({"X-API-Key": scoped_key}, ""),
            ({"X-API-Key": empty_scope_key}, ""),
            ({}, f"?token={scoped_bearer}"),
        ):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(f"/api/pipelines/*/logs/stream{qs}", headers=hdrs):
                    pass
            assert exc_info.value.code == 1008

        # Scoped key CAN connect to its authorized specific pipeline
        with client.websocket_connect(
            "/api/pipelines/prod-1/logs/stream?tail=0",
            headers={"X-API-Key": scoped_key},
        ):
            pass

        # Scoped key CANNOT connect to unauthorized pipeline
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                "/api/pipelines/staging-1/logs/stream?tail=0",
                headers={"X-API-Key": scoped_key},
            ):
                pass
        assert exc_info.value.code == 1008

        # Unrestricted admin CAN connect to wildcard "*"
        with client.websocket_connect(
            "/api/pipelines/*/logs/stream?tail=0",
            headers={"X-API-Key": admin_key},
        ):
            pass
        db.close()


# ── High #3: Scoping on /api/runs, /api/runs?format=csv, /api/runs/count, /api/stats, /api/cluster/streams


class TestHigh3ScopedCollectionEndpoints:
    def test_runs_csv_count_stats_and_cluster_streams_filter_by_allowed_pipelines(self, tmp_path):
        app, db, ctrl = _build_hardening_app(tmp_path)
        ctrl.register(load_pipeline_from_yaml(_minimal_yaml("prod-1")), _minimal_yaml("prod-1"))
        ctrl.register(load_pipeline_from_yaml(_minimal_yaml("staging-1")), _minimal_yaml("staging-1"))

        now = datetime.now(UTC)
        db.save_run(
            RunResult(
                run_id="run-prod-1",
                pipeline_name="prod-1",
                status=RunStatus.SUCCESS,
                started_at=now - timedelta(seconds=10),
                finished_at=now - timedelta(seconds=5),
                records_in=100,
                records_out=100,
                records_skipped=0,
                bytes_in=1000,
                bytes_out=1000,
            )
        )
        db.save_run(
            RunResult(
                run_id="run-staging-1",
                pipeline_name="staging-1",
                status=RunStatus.FAILED,
                started_at=now - timedelta(seconds=8),
                finished_at=now - timedelta(seconds=2),
                records_in=500,
                records_out=0,
                records_skipped=0,
                bytes_in=5000,
                bytes_out=0,
            )
        )

        # Seed active broadcast placements for cluster/streams
        mock_stats_store = MagicMock()
        prod_live = MagicMock(
            pipeline_name="prod-1",
            run_id="live-prod",
            is_final=False,
            records_in=10,
            records_out=10,
            records_skipped=0,
            bytes_in=100,
            bytes_out=100,
            error_count=0,
            timestamp=now.isoformat(),
            worker_url="http://w1:9000",
        )
        staging_live = MagicMock(
            pipeline_name="staging-1",
            run_id="live-staging",
            is_final=False,
            records_in=999,
            records_out=999,
            bytes_in=9999,
            bytes_out=9999,
            error_count=5,
            timestamp=now.isoformat(),
            worker_url="http://w1:9000",
        )
        mock_stats_store.all_active.return_value = [prod_live, staging_live]
        app.state.stats_store = mock_stats_store

        scoped_key = _seed_key(db, "prod-viewer", ROLE_VIEWER, allowed_pipelines=["prod-*"])
        hdr = {"X-API-Key": scoped_key}
        client = TestClient(app)

        # GET /api/runs
        runs_resp = client.get("/api/runs", headers=hdr)
        assert runs_resp.status_code == 200
        runs_data = runs_resp.json()
        assert [r["pipeline"] for r in runs_data] == ["prod-1"]

        # GET /api/runs?format=csv
        csv_resp = client.get("/api/runs?format=csv", headers=hdr)
        assert csv_resp.status_code == 200
        assert "prod-1" in csv_resp.text
        assert "staging-1" not in csv_resp.text

        # GET /api/runs/count
        cnt_resp = client.get("/api/runs/count", headers=hdr)
        assert cnt_resp.status_code == 200
        assert cnt_resp.json()["total"] == 1

        # GET /api/stats
        stats_resp = client.get("/api/stats", headers=hdr)
        assert stats_resp.status_code == 200
        st = stats_resp.json()
        assert st["pipelines_total"] == 1
        assert st["runs_today"] == 1
        assert st["runs_last_hour"] == 1
        assert st["records_in_last_15m"] == 110  # 100 DB + 10 live (not 500 + 999)
        assert st["errors_last_15m"] == 0
        assert [p["name"] for p in st["per_pipeline"]] == ["prod-1"]

        # GET /api/cluster/streams
        streams_resp = client.get("/api/cluster/streams", headers=hdr)
        assert streams_resp.status_code == 200
        streams = streams_resp.json()["streams"]
        assert [s["pipeline_name"] for s in streams] == ["prod-1"]
        db.close()


# ── High #4: Standby HA assert_leader() on register/delete/restart & 503 ─────


class TestHigh4StandbyHAMutationsRejected:
    def test_standby_rejects_register_delete_restart_and_router_returns_503(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'ha4.db'}")
        leader = PipelineController(
            db=db, ha_enabled=True, node_id="leader-1", ha_lease_ttl_seconds=30
        )
        standby = PipelineController(
            db=db, ha_enabled=True, node_id="standby-1", ha_lease_ttl_seconds=30
        )

        # Leader acquires lease; standby remains standby
        assert leader._ha_step() is True
        assert standby._ha_step() is False

        cfg = load_pipeline_from_yaml(_minimal_yaml("ha-pipe"))
        leader.register(cfg, _minimal_yaml("ha-pipe"))
        standby._hydrate_standby_pipelines()

        with pytest.raises(StaleLeaderError):
            standby.register(load_pipeline_from_yaml(_minimal_yaml("p2")), _minimal_yaml("p2"))
        with pytest.raises(StaleLeaderError):
            standby.delete("ha-pipe")
        with pytest.raises(StaleLeaderError):
            standby.restart_pipeline("ha-pipe")

        # HTTP router POST /api/pipelines returns 503 on standby
        app = FastAPI()
        app.state.controller = standby
        app.state.manager = standby.manager
        app.state.db = db
        app.include_router(pipelines_router.router)
        client = TestClient(app)
        resp = client.post(
            "/api/pipelines",
            content=_minimal_yaml("standby-created"),
            headers={"Content-Type": "application/x-yaml"},
        )
        assert resp.status_code == 503
        db.close()


# ── High #5: HA lease deadline demotion on DB outage & _boot_loaded reset ────


class TestHigh5HALeaseOutageAndRepromotion:
    def test_demotes_on_db_outage_past_lease_deadline_and_reloads_on_repromotion(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'ha5.db'}")
        ctrl = PipelineController(
            db=db,
            ha_enabled=True,
            node_id="node-a",
            ha_lease_ttl_seconds=1,
            ha_renew_interval_seconds=1,
        )
        ctrl.start()
        try:
            assert ctrl.is_leader is True
            assert ctrl._boot_loaded is True
            ctrl.register(load_pipeline_from_yaml(_minimal_yaml("old-pipe", schedule_type="interval")), _minimal_yaml("old-pipe", schedule_type="interval"))
            assert ctrl.manager.exists("old-pipe")

            # Simulate DB outage past monotonic lease deadline
            ctrl._lease_deadline = time.monotonic() - 0.5
            with patch.object(ctrl, "_ha_step", side_effect=RuntimeError("db unreachable")):
                # Run one iteration of _ha_lease_loop
                with patch.object(ctrl._ha_stop, "wait", side_effect=[False, True]):
                    ctrl._ha_lease_loop()

            assert ctrl.is_leader is False
            assert ctrl._boot_loaded is False
            assert ctrl.manager.get_ha_state()["role"] == "standby"

            # Intervening leader deletes old-pipe and adds new-pipe in DB
            db.delete_pipeline("old-pipe")
            db.save_pipeline("new-pipe", _minimal_yaml("new-pipe", schedule_type="interval"), source="api")

            # Re-promotion must reload from DB, dropping old-pipe and loading new-pipe
            ctrl._promote_to_leader()
            assert ctrl.is_leader is True
            assert ctrl._boot_loaded is True
            assert not ctrl.manager.exists("old-pipe")
            assert ctrl.manager.exists("new-pipe")
        finally:
            ctrl.stop()
            db.close()


# ── High #6: POST /api/keys/upload min_length & key_prefix ───────────────────


class TestHigh6UploadKeyPrefixAndLength:
    def test_short_upload_rejected_and_prefix_capped_at_8(self, tmp_path):
        app, db, _ = _build_hardening_app(tmp_path)
        admin_key = _seed_key(db, "admin", ROLE_ADMIN)
        client = TestClient(app)

        # Too short (< 16 chars) rejected with 422
        short_resp = client.post(
            "/api/keys/upload",
            headers={"X-API-Key": admin_key},
            json={"name": "short-key", "key": "12345678", "role": "viewer"},
        )
        assert short_resp.status_code == 422

        # Valid 20-char key accepted; key_prefix is at most 8 chars
        secret = "abcdefghijklmnopqrst"
        ok_resp = client.post(
            "/api/keys/upload",
            headers={"X-API-Key": admin_key},
            json={"name": "long-key", "key": secret, "role": "viewer"},
        )
        assert ok_resp.status_code == 201
        data = ok_resp.json()
        assert data["key_prefix"] == secret[:8]
        assert len(data["key_prefix"]) <= 8
        assert data["key_prefix"] != secret
        db.close()


# ── High #7: window_aggregate align_timezone multi-day & DST ─────────────────


class TestHigh7WindowAggregateTimezoneAlignment:
    def test_multi_day_windows_align_by_epoch_day_without_overlap(self):
        tf = WindowAggregateTransform({
            "window_seconds": 2 * 86400,
            "align_timezone": "America/New_York",
            "timestamp_field": "ts",
            "operations": {"n": {"op": "count", "field": "v"}},
        })
        tz = ZoneInfo("America/New_York")
        # Pick 4 consecutive days and verify non-overlapping 2-day tumbling windows
        bounds = []
        for day in (10, 11, 12, 13):
            ts = datetime(2026, 6, day, 12, 0, tzinfo=tz).timestamp()
            bounds.append(tf._window_bounds(ts))

        # Either (10,11) share a window and (12,13) share the next, or (11,12) share one
        unique_windows = sorted(set(bounds))
        for (s1, e1), (s2, e2) in zip(unique_windows, unique_windows[1:]):
            assert e1 == s2, f"Overlapping or gapped multi-day windows: {(s1, e1)} vs {(s2, e2)}"
        # Every timestamp lies strictly inside its window
        for day, (s, e) in zip((10, 11, 12, 13), bounds):
            ts = datetime(2026, 6, day, 12, 0, tzinfo=tz).timestamp()
            assert s <= ts < e

    def test_dst_spring_forward_and_fall_back_partition_without_overlap(self):
        tz = ZoneInfo("America/New_York")
        for window_seconds in (6 * 3600, 1800):
            tf = WindowAggregateTransform({
                "window_seconds": window_seconds,
                "align_timezone": "America/New_York",
                "timestamp_field": "ts",
                "operations": {"n": {"op": "count", "field": "v"}},
            })
            # Spring forward: 2026-03-08 (23h day) & Fall back: 2026-11-01 (25h day)
            for start_dt, hours in (
                (datetime(2026, 3, 8, 0, 0, tzinfo=tz), 23),
                (datetime(2026, 11, 1, 0, 0, tzinfo=tz), 25),
            ):
                base_ts = int(start_dt.timestamp())
                seen: set[tuple[int, int]] = set()
                # Sample every 15 minutes across the entire DST transition day
                for offset in range(0, hours * 3600, 900):
                    ts = base_ts + offset
                    ws, we = tf._window_bounds(ts)
                    assert ws <= ts < we
                    seen.add((ws, we))
                ordered = sorted(seen)
                assert ordered[0][0] == base_ts
                assert ordered[-1][1] == base_ts + hours * 3600
                for (s1, e1), (s2, e2) in zip(ordered, ordered[1:]):
                    assert e1 == s2, f"DST window overlap/gap: {(s1, e1)} vs {(s2, e2)}"


# ── High #8: Cron alert jobs cleanup & no prefix collision ───────────────────


class TestHigh8CronAlertJobLifecycle:
    def test_alert_jobs_removed_on_stop_update_delete_restart_without_prefix_collision(self, tmp_path):
        db = TramDB(f"sqlite:///{tmp_path / 'alerts8.db'}")
        ctrl = PipelineController(db=db)
        ctrl.start()
        try:
            alert_block = """alerts:
  - name: stale-check
    condition: "seconds_since_last_run > 60"
    action: webhook
    webhook_url: "https://example.invalid/hook"
    cron: "*/5 * * * *"
"""
            in_dir = tmp_path / "in"
            out_dir = tmp_path / "out"
            in_dir.mkdir()
            out_dir.mkdir()
            y_prod = _minimal_yaml(
                "prod", alerts_yaml=alert_block, schedule_type="interval",
                src_path=str(in_dir), out_path=str(out_dir),
            )
            y_prod_v2 = _minimal_yaml(
                "prod-v2", alerts_yaml=alert_block, schedule_type="interval",
                src_path=str(in_dir), out_path=str(out_dir),
            )
            ctrl.register(load_pipeline_from_yaml(y_prod), y_prod)
            ctrl.register(load_pipeline_from_yaml(y_prod_v2), y_prod_v2)

            job_ids = {j.id for j in ctrl._scheduler.get_jobs()}
            assert "alert-prod-stale-check" in job_ids
            assert "alert-prod-v2-stale-check" in job_ids

            # Stopping "prod" removes ONLY "prod"'s alert job — NOT "prod-v2"'s!
            ctrl.stop_pipeline("prod")
            job_ids = {j.id for j in ctrl._scheduler.get_jobs()}
            assert "alert-prod-stale-check" not in job_ids
            assert "alert-prod-v2-stale-check" in job_ids

            # Updating "prod-v2" to remove alert rules removes its cron alert job
            y_prod_v2_no_alert = _minimal_yaml("prod-v2", schedule_type="interval", src_path=str(in_dir), out_path=str(out_dir))
            ctrl.update("prod-v2", y_prod_v2_no_alert)
            job_ids = {j.id for j in ctrl._scheduler.get_jobs()}
            assert "alert-prod-v2-stale-check" not in job_ids

            # Re-add alert on prod-v2, restart keeps it, delete removes it
            ctrl.update("prod-v2", y_prod_v2)
            assert "alert-prod-v2-stale-check" in {j.id for j in ctrl._scheduler.get_jobs()}
            ctrl.restart_pipeline("prod-v2")
            assert "alert-prod-v2-stale-check" in {j.id for j in ctrl._scheduler.get_jobs()}
            ctrl.delete("prod-v2")
            assert "alert-prod-v2-stale-check" not in {j.id for j in ctrl._scheduler.get_jobs()}
        finally:
            ctrl.stop()
            db.close()


# ── High #9: POST /api/pipelines scoping & unscoped DLQ envelopes ────────────


class TestHigh9RegisterAndDlqScoping:
    def test_register_pipeline_enforces_allowed_pipelines_and_dlq_denies_unscoped(
        self, tmp_path, monkeypatch
    ):
        spool_dir = tmp_path / "dlq_spool"
        spool_dir.mkdir()
        (spool_dir / "unscoped.json").write_text(
            json.dumps({"_error": "boom", "records": [{"a": 1}]}), encoding="utf-8"
        )
        (spool_dir / "staging.json").write_text(
            json.dumps({"_pipeline": "staging-1", "_error": "boom"}), encoding="utf-8"
        )
        monkeypatch.setenv("TRAM_DLQ_SPOOL_DIR", str(spool_dir))

        app, db, _ = _build_hardening_app(tmp_path)
        scoped_admin = _seed_key(db, "stg-admin", ROLE_ADMIN, allowed_pipelines=["staging-*"])
        full_admin = _seed_key(db, "full-admin", ROLE_ADMIN, allowed_pipelines=None)
        client = TestClient(app)

        # POST /api/pipelines outside scope -> 403
        r_deny = client.post(
            "/api/pipelines",
            headers={"X-API-Key": scoped_admin, "Content-Type": "application/x-yaml"},
            content=_minimal_yaml("prod-forbidden"),
        )
        assert r_deny.status_code == 403

        # POST /api/pipelines inside scope -> 201
        r_ok = client.post(
            "/api/pipelines",
            headers={"X-API-Key": scoped_admin, "Content-Type": "application/x-yaml"},
            content=_minimal_yaml("staging-ok"),
        )
        assert r_ok.status_code == 201

        # Scoped key listing DLQ does NOT see unscoped envelope
        dlq_list = client.get("/api/dlq", headers={"X-API-Key": scoped_admin}).json()
        assert [i["id"] for i in dlq_list["items"]] == ["staging.json"]

        # Scoped key inspecting unscoped envelope -> 403
        dlq_inspect = client.get("/api/dlq/unscoped.json", headers={"X-API-Key": scoped_admin})
        assert dlq_inspect.status_code == 403

        # Unrestricted admin still sees both
        dlq_all = client.get("/api/dlq", headers={"X-API-Key": full_admin}).json()
        assert len(dlq_all["items"]) == 2
        db.close()


# ── Medium #10: gNMI inline PEM temp-file materialization & cleanup ──────────


class TestMedium10GnmiInlinePemTempFiles:
    def test_inline_pem_materialized_to_0600_temp_files_and_cleaned_up(self, monkeypatch):
        inline_cert = "-----BEGIN CERTIFICATE-----\nFAKECERT\n-----END CERTIFICATE-----\n"
        inline_key = "-----BEGIN PRIVATE KEY-----\nFAKEKEY\n-----END PRIVATE KEY-----\n"
        inline_ca = "-----BEGIN CERTIFICATE-----\nFAKECA\n-----END CERTIFICATE-----\n"

        captured: dict = {}

        class _FakeClient:
            def __init__(self, **kwargs):
                captured["kwargs"] = kwargs
                # Temp files must exist with 0600 permissions during client lifetime
                for k in ("path_cert", "path_key", "path_root"):
                    p = Path(kwargs[k])
                    assert p.is_file()
                    mode = stat.S_IMODE(os.stat(p).st_mode)
                    assert mode == 0o600
                captured["cert_content"] = Path(kwargs["path_cert"]).read_text(encoding="utf-8")
                captured["key_content"] = Path(kwargs["path_key"]).read_text(encoding="utf-8")
                captured["ca_content"] = Path(kwargs["path_root"]).read_text(encoding="utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def subscribe_stream(self, subscribe):
                return iter([{"update": {"timestamp": 1, "update": [{"path": "/a", "val": 1}]}}])

        fake_pygnmi = types.ModuleType("pygnmi")
        fake_pygnmi_client = types.ModuleType("pygnmi.client")
        fake_pygnmi_client.gNMIclient = _FakeClient
        monkeypatch.setitem(sys.modules, "pygnmi", fake_pygnmi)
        monkeypatch.setitem(sys.modules, "pygnmi.client", fake_pygnmi_client)

        src = GnmiSource({
            "host": "127.0.0.1",
            "port": 57400,
            "tls": True,
            "tls_client_cert": inline_cert,
            "tls_client_key": inline_key,
            "tls_ca": inline_ca,
            "subscription_mode": "once",
            "subscriptions": [{"path": "/interfaces"}],
        })
        with patch.object(src, "_validate_mtls_credentials"):
            items = list(src.read())

        assert len(items) == 1
        assert captured["cert_content"] == inline_cert
        assert captured["key_content"] == inline_key
        assert captured["ca_content"] == inline_ca
        # Temp files must be cleaned up after read() finishes
        for k in ("path_cert", "path_key", "path_root"):
            assert not Path(captured["kwargs"][k]).exists()


# ── Medium #11: OpenSearch Retry-After inf/nan & max_backoff_seconds=0 ───────


class TestMedium11OpenSearchRetryAfterAndZeroCeiling:
    def test_non_finite_retry_after_rejected_and_zero_max_backoff_caps_to_zero(self):
        assert _parse_retry_after("inf") is None
        assert _parse_retry_after("-inf") is None
        assert _parse_retry_after("nan") is None
        assert _parse_retry_after(float("inf")) is None
        assert _parse_retry_after(float("nan")) is None

        sink = OpenSearchSink({
            "hosts": ["http://localhost:9200"],
            "index": "test-idx",
            "retry_delay_seconds": 5.0,
            "max_backoff_seconds": 0.0,
        })
        assert sink._compute_backoff(0, retry_after=30.0) == 0.0
        assert sink._compute_backoff(3, retry_after=None) == 0.0


# ── Medium #12: AlertRuleConfig cron validation & evaluate_scheduled_rule ────


class TestMedium12AlertCronAndNullFinishedAt:
    def test_invalid_alert_cron_rejected_at_validation(self):
        with pytest.raises(ValidationError, match="invalid alert cron"):
            AlertRuleConfig(
                name="bad-cron",
                condition="failed",
                action="webhook",
                webhook_url="https://example.invalid/hook",
                cron="99 99 99 99 99",
            )

    def test_evaluate_scheduled_rule_handles_none_and_naive_finished_at(self):
        db = MagicMock()
        started_naive = datetime(2026, 12, 10, 10, 0, 0)  # naive
        # Case 1: finished_at is None
        run_none_fin = RunResult(
            run_id="r-none",
            pipeline_name="p1",
            status=RunStatus.SUCCESS,
            started_at=started_naive,
            finished_at=None,
            records_in=10,
            records_out=10,
            records_skipped=0,
        )
        db.get_runs.return_value = [run_none_fin]
        cfg = PipelineConfig.model_validate(load_pipeline_from_yaml(_minimal_yaml("p1")).model_dump())
        rule = AlertRuleConfig(
            name="check",
            condition="duration_seconds == 0 and seconds_since_last_run >= 0",
            action="webhook",
            webhook_url="https://example.invalid/hook",
            cron="*/5 * * * *",
        )
        ev = AlertEvaluator(db=db)
        with patch.object(ev, "_fire_webhook", return_value=True):
            res1 = ev.evaluate_scheduled_rule(cfg, rule, now=datetime(2026, 12, 10, 10, 5, tzinfo=UTC))
        assert res1["matched"] is True

        # Case 2: mixed naive started_at and aware finished_at
        run_mixed = RunResult(
            run_id="r-mixed",
            pipeline_name="p1",
            status=RunStatus.SUCCESS,
            started_at=started_naive,
            finished_at=datetime(2026, 12, 10, 10, 1, 0, tzinfo=UTC),
            records_in=10,
            records_out=10,
            records_skipped=0,
        )
        db.get_runs.return_value = [run_mixed]
        with patch.object(ev, "_fire_webhook", return_value=True):
            res2 = ev.evaluate_scheduled_rule(cfg, rule, now=datetime(2026, 12, 10, 10, 5, tzinfo=UTC))
        assert res2["matched"] is False  # duration_seconds == 60 != 0


# ── Medium #13: api_keys.key_hash UNIQUE & fail-closed _is_key_expired ───────


class TestMedium13UniqueKeyHashAndFailClosedExpiry:
    def test_duplicate_key_hash_rejected_and_invalid_expiry_fails_closed(self, tmp_path):
        app, db, _ = _build_hardening_app(tmp_path)
        admin_key = _seed_key(db, "admin", ROLE_ADMIN)
        client = TestClient(app)

        secret = "shared-secret-value-123456"
        r1 = client.post(
            "/api/keys/upload",
            headers={"X-API-Key": admin_key},
            json={"name": "k1", "key": secret, "role": "viewer"},
        )
        assert r1.status_code == 201

        r2 = client.post(
            "/api/keys/upload",
            headers={"X-API-Key": admin_key},
            json={"name": "k2", "key": secret, "role": "admin"},
        )
        assert r2.status_code == 409

        # Fail-closed expiry parsing
        assert _is_key_expired("not-a-valid-iso-timestamp") is True
        assert _is_key_expired(None) is False
        db.close()


# ── Medium #14: Kafka multi-chunk retries & S3 create_multipart_upload wrap ──


class TestMedium14KafkaMultiChunkRetryAndS3MultipartCreateWrap:
    def test_kafka_multi_chunk_retries_retriable_send_and_ack_errors(self):
        class _RetriableErr(Exception):
            pass

        _RetriableErr.__name__ = "KafkaTimeoutError"

        sink = KafkaSink({
            "brokers": ["localhost:9092"],
            "topic": "events",
            "chunk_records": 1,
            "producer_max_retries": 2,
            "producer_retry_backoff_seconds": 0.0,
            "producer_max_backoff_seconds": 0.0,
        })

        send_calls = {"count": 0}
        get_calls = {"count": 0}

        class _FlakyFuture:
            def __init__(self, fail_once: bool):
                self._fail_once = fail_once

            def get(self, timeout=10):
                get_calls["count"] += 1
                if self._fail_once:
                    self._fail_once = False
                    raise _RetriableErr("broker timeout")
                return None

        producer = MagicMock()

        def _send(topic, value=None, key=None, partition=None):
            send_calls["count"] += 1
            if send_calls["count"] == 1:
                raise _RetriableErr("transient send error")
            # Fail once on future.get() for the second chunk
            return _FlakyFuture(fail_once=(send_calls["count"] == 3))

        producer.send.side_effect = _send
        producer.partitions_for.return_value = {0}
        sink._producer = producer

        payload = json.dumps([{"id": 1}, {"id": 2}]).encode("utf-8")
        sink.write(payload, {"serializer_type": "json"})
        # 2 chunks + 1 send retry + 1 ack retry = 4 send calls
        assert send_calls["count"] == 4

    def test_s3_create_multipart_upload_error_wrapped_in_sink_error(self):
        sink = S3Sink({
            "bucket": "test-bucket",
            "key_template": "data.bin",
            "multipart_threshold_bytes": 10,
            "multipart_chunksize_bytes": 5,
        })
        fake_client = MagicMock()
        fake_client.create_multipart_upload.side_effect = RuntimeError("AccessDenied")
        sink._client = fake_client

        with pytest.raises(SinkError, match="S3 multipart upload failed"):
            sink._write_multipart(fake_client, "data.bin", b"0123456789abcdef")
