"""Unit tests for v1.11.1 Wave 2: Ops Backend (#62 — WS live log tail + cron alerts)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from tram.alerts.evaluator import AlertEvaluator
from tram.api.auth import create_token
from tram.api.routers.pipelines import router as pipelines_router
from tram.core.config import AppConfig
from tram.core.context import RunResult, RunStatus
from tram.core.log_config import LogBufferHub, RingBufferLogHandler, get_log_hub
from tram.models.pipeline import AlertRuleConfig, PipelineConfig
from tram.persistence.db import TramDB
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import load_pipeline_from_yaml


def _make_ws_app(*, api_key: str = "", auth_users: str = "", pipeline_names: tuple[str, ...] = ("pipe-a",)):
    app = FastAPI()
    app.include_router(pipelines_router)
    cfg = replace(AppConfig.from_env(), api_key=api_key, auth_users=auth_users)
    app.state.config = cfg

    ctrl = MagicMock()
    ctrl.manager.exists.side_effect = lambda name: name in pipeline_names
    app.state.controller = ctrl
    return app


class TestLogBufferHub:
    def test_tail_filters_by_pipeline_run_id_and_level(self):
        hub = LogBufferHub(max_entries=50)
        hub.publish({"pipeline": "p1", "run_id": "r1", "level": "INFO", "message": "m1"}, logging.INFO)
        hub.publish({"pipeline": "p1", "run_id": "r2", "level": "WARNING", "message": "m2"}, logging.WARNING)
        hub.publish({"pipeline": "p2", "run_id": "r1", "level": "ERROR", "message": "m3"}, logging.ERROR)

        assert [e["message"] for e in hub.tail(pipeline="p1")] == ["m1", "m2"]
        assert [e["message"] for e in hub.tail(pipeline="p1", run_id="r2")] == ["m2"]
        assert [e["message"] for e in hub.tail(level="ERROR")] == ["m3"]
        assert [e["message"] for e in hub.tail(limit=2)] == ["m2", "m3"]

    def test_backpressure_drops_oldest_when_queue_full(self):
        hub = LogBufferHub(max_entries=50)
        loop = asyncio.new_event_loop()
        try:
            sub = hub.subscribe(loop, pipeline="p1", maxsize=2)
            hub.publish({"pipeline": "p1", "message": "1"}, logging.INFO)
            hub.publish({"pipeline": "p1", "message": "2"}, logging.INFO)
            hub.publish({"pipeline": "p1", "message": "3"}, logging.INFO)
            loop.run_until_complete(asyncio.sleep(0))

            assert sub.dropped == 1
            items = [sub.queue.get_nowait()["message"], sub.queue.get_nowait()["message"]]
            assert items == ["2", "3"]
            hub.unsubscribe(sub)
        finally:
            loop.close()

    def test_ring_buffer_log_handler_captures_extra_fields(self):
        hub = LogBufferHub(max_entries=10)
        handler = RingBufferLogHandler(hub)
        test_logger = logging.getLogger("tram.test.ring")
        test_logger.setLevel(logging.INFO)
        test_logger.addHandler(handler)
        try:
            test_logger.info("hello ws", extra={"pipeline": "p-ring", "run_id": "run-99"})
            entries = hub.tail(pipeline="p-ring")
            assert len(entries) == 1
            assert entries[0]["message"] == "hello ws"
            assert entries[0]["run_id"] == "run-99"
        finally:
            test_logger.removeHandler(handler)


class TestWebSocketLogStream:
    def test_ws_auth_rejects_missing_and_accepts_api_key_or_bearer(self):
        app = _make_ws_app(api_key="secret-key", auth_users="alice:pw")
        client = TestClient(app)

        # Unauthenticated rejected
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/api/pipelines/pipe-a/logs/stream"):
                pass

        # Wrong API key rejected
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/api/pipelines/pipe-a/logs/stream",
                headers={"X-API-Key": "wrong"},
            ):
                pass

        # Valid X-API-Key accepted
        with client.websocket_connect(
            "/api/pipelines/pipe-a/logs/stream?tail=0",
            headers={"X-API-Key": "secret-key"},
        ):
            pass

        # Valid Bearer token accepted
        token = create_token("alice")
        with client.websocket_connect(
            "/api/pipelines/pipe-a/logs/stream?tail=0",
            headers={"Authorization": f"Bearer {token}"},
        ):
            pass

        # Valid ?token= query param accepted
        with client.websocket_connect(
            f"/api/pipelines/pipe-a/logs/stream?tail=0&token={token}",
        ):
            pass

    def test_ws_tails_filtered_logs_and_cleans_up(self):
        hub = get_log_hub()
        hub.clear()
        hub.publish({"pipeline": "pipe-a", "run_id": "r-1", "level": "INFO", "message": "skip-info"}, logging.INFO)
        hub.publish({"pipeline": "pipe-a", "run_id": "r-1", "level": "ERROR", "message": "keep-err"}, logging.ERROR)
        hub.publish({"pipeline": "pipe-b", "run_id": "r-1", "level": "ERROR", "message": "other-pipe"}, logging.ERROR)

        app = _make_ws_app(pipeline_names=("pipe-a", "pipe-b"))
        client = TestClient(app)

        with client.websocket_connect("/api/pipelines/pipe-a/logs/stream?run_id=r-1&level=ERROR&tail=10") as ws:
            msg = ws.receive_json()
            assert msg["message"] == "keep-err"
            assert msg["pipeline"] == "pipe-a"

        # Subscriber cleaned up on disconnect
        assert len(hub._subscribers) == 0


class TestCronAlertEvaluation:
    def _pipeline_with_cron_alert(self, *, cron: str = "*/5 * * * *") -> PipelineConfig:
        yaml_text = f"""
name: alert-pipe
enabled: true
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
alerts:
  - name: stale-data
    condition: "not has_runs or seconds_since_last_run > 60"
    action: webhook
    webhook_url: https://hooks.example.com/alert
    cooldown_seconds: 300
    cron: "{cron}"
    timezone: UTC
  - name: run-failed
    condition: "failed"
    action: webhook
    webhook_url: https://hooks.example.com/fail
"""
        return load_pipeline_from_yaml(yaml_text)

    def test_alert_rule_config_validates_cron_and_timezone(self):
        with pytest.raises(ValidationError):
            AlertRuleConfig(
                name="bad-cron",
                condition="failed",
                action="webhook",
                webhook_url="https://hooks.example.com/a",
                cron="* *",
            )
        with pytest.raises(ValidationError):
            AlertRuleConfig(
                name="bad-tz",
                condition="failed",
                action="webhook",
                webhook_url="https://hooks.example.com/a",
                timezone="Not/A_Timezone",
            )

    def test_check_skips_cron_rules_and_evaluate_scheduled_rule_fires_and_persists(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path / 'alerts.db'}", node_id="mgr-a")
        config = self._pipeline_with_cron_alert()
        evaluator = AlertEvaluator(db=db)

        now = datetime.now(UTC)
        old_run = RunResult(
            run_id="run-old",
            pipeline_name="alert-pipe",
            status=RunStatus.SUCCESS,
            started_at=now - timedelta(minutes=10),
            finished_at=now - timedelta(minutes=9),
            records_in=10,
            records_out=10,
            records_skipped=0,
        )
        db.save_run(old_run)

        with patch.object(evaluator, "_fire_webhook", return_value=True) as mock_fire:
            # Run-triggered check() must skip cron rules and not fire on success
            evaluator.check(old_run, config)
            mock_fire.assert_not_called()

            # Cron-scheduled evaluation sees seconds_since_last_run > 60 and fires
            cron_rule = config.alerts[0]
            outcome = evaluator.evaluate_scheduled_rule(config, cron_rule, now=now)
            assert outcome["matched"] is True
            assert outcome["fired"] is True
            assert mock_fire.call_count == 1

            # Second evaluation within cooldown skips firing
            outcome2 = evaluator.evaluate_scheduled_rule(
                config, cron_rule, now=now + timedelta(seconds=10)
            )
            assert outcome2["matched"] is True
            assert outcome2["fired"] is False
            assert outcome2["in_cooldown"] is True
            assert mock_fire.call_count == 1

        history = db.get_alert_evaluations(pipeline_name="alert-pipe")
        cron_rows = [h for h in history if h["trigger_type"] == "cron"]
        assert len(cron_rows) == 2
        assert cron_rows[0]["pipeline_name"] == "alert-pipe"

    def test_controller_schedules_cron_alerts_and_respects_ha_leadership(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path / 'ctrl_alerts.db'}", node_id="mgr-a")
        yaml_text = """
name: alert-pipe
enabled: true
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
alerts:
  - name: cron-check
    condition: "not has_runs"
    action: webhook
    webhook_url: https://hooks.example.com/alert
    cron: "*/5 * * * *"
"""
        db.save_pipeline("alert-pipe", yaml_text, source="api")
        evaluator = AlertEvaluator(db=db)

        ctrl = PipelineController(
            db=db,
            node_id="mgr-a",
            ha_enabled=True,
            ha_cluster_key="prod",
            ha_lease_ttl_seconds=15,
            ha_renew_interval_seconds=60,
        )
        ctrl.manager._alert_evaluator = evaluator

        try:
            ctrl.start()
            job = ctrl._scheduler.get_job("alert-alert-pipe-cron-check")
            assert job is not None

            with patch.object(evaluator, "_fire_webhook", return_value=True) as mock_fire:
                # Leader runs scheduled alert
                ctrl._run_scheduled_alert("alert-pipe", "cron-check")
                assert mock_fire.call_count == 1

                # Demote to standby -> scheduled alert callback is skipped
                ctrl._demote_to_standby()
                ctrl._run_scheduled_alert("alert-pipe", "cron-check")
                assert mock_fire.call_count == 1
        finally:
            ctrl.stop(timeout=1)

    def test_alert_history_endpoint(self, tmp_path):
        db = TramDB(url=f"sqlite:///{tmp_path / 'api_alerts.db'}", node_id="mgr-a")
        db.record_alert_evaluation(
            "pipe-a",
            "rule-1",
            trigger_type="cron",
            matched=True,
            fired=True,
            details={"status": "success"},
        )
        app = _make_ws_app(pipeline_names=("pipe-a",))
        app.state.db = db
        client = TestClient(app)

        r = client.get("/api/pipelines/pipe-a/alerts/history")
        assert r.status_code == 200
        rows = r.json()
        assert len(rows) == 1
        assert rows[0]["rule_name"] == "rule-1"
        assert rows[0]["trigger_type"] == "cron"
        assert rows[0]["fired"] is True
