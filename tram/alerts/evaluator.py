"""Alert rule evaluation and firing."""

from __future__ import annotations

import logging
import os
import smtplib
import uuid
from datetime import UTC, datetime
from email.mime.text import MIMEText
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from tram.api.routers._net_checks import PinnedIPTransport, forbidden_url_reason
from tram.core.context import RunResult, RunStatus

if TYPE_CHECKING:
    from tram.models.pipeline import AlertRuleConfig, PipelineConfig
    from tram.persistence.db import TramDB

logger = logging.getLogger(__name__)


class AlertEvaluator:
    """Evaluates alert rules after pipeline runs or on cron schedules."""

    def __init__(self, db: TramDB | None = None) -> None:
        self._db = db

    def check(self, result: RunResult, config: PipelineConfig) -> None:
        """Check all run-triggered alert rules for a pipeline after a run."""
        if not config.alerts:
            return

        try:
            from simpleeval import EvalWithCompoundTypes
        except ImportError:
            logger.warning(
                "simpleeval not installed; alert rules will not be evaluated",
                extra={"pipeline": config.name},
            )
            return

        records_in = result.records_in
        records_skipped = result.records_skipped
        error_rate = records_skipped / records_in if records_in > 0 else 0.0
        duration_seconds = (result.finished_at - result.started_at).total_seconds()

        namespace = {
            "records_in": records_in,
            "records_out": result.records_out,
            "records_skipped": records_skipped,
            "error_rate": error_rate,
            "status": result.status.value,
            "failed": result.status.value == "failed",
            "duration_seconds": duration_seconds,
            "dlq_count": getattr(result, "dlq_count", 0),
        }

        for rule in config.alerts:
            if getattr(rule, "cron", None):
                continue
            try:
                evaluator = EvalWithCompoundTypes(names=namespace)
                matched = bool(evaluator.eval(rule.condition))
                if not matched:
                    self._record_evaluation(
                        config.name,
                        rule.name,
                        trigger_type="run",
                        matched=False,
                        fired=False,
                        details={"run_id": result.run_id, "status": result.status.value},
                    )
                    continue

                if self._is_in_cooldown(config.name, rule):
                    logger.debug(
                        "Alert rule in cooldown, skipping",
                        extra={"pipeline": config.name, "rule": rule.name},
                    )
                    self._record_evaluation(
                        config.name,
                        rule.name,
                        trigger_type="run",
                        matched=True,
                        fired=False,
                        details={"run_id": result.run_id, "in_cooldown": True},
                    )
                    continue

                fired = False
                if rule.action == "webhook":
                    fired = self._fire_webhook(rule, result, config)
                elif rule.action == "email":
                    fired = self._fire_email(rule, result, config)

                if fired:
                    self._set_cooldown(config.name, rule)

                self._record_evaluation(
                    config.name,
                    rule.name,
                    trigger_type="run",
                    matched=True,
                    fired=fired,
                    details={"run_id": result.run_id, "action": rule.action},
                )

            except Exception as exc:
                logger.error(
                    "Alert rule evaluation error",
                    extra={"pipeline": config.name, "rule": rule.name, "error": str(exc)},
                )

    def evaluate_scheduled_rule(
        self,
        config: PipelineConfig,
        rule: AlertRuleConfig,
        *,
        now: datetime | None = None,
    ) -> dict:
        """Evaluate a cron-scheduled alert rule decoupled from run completion."""
        now_dt = now or datetime.now(UTC)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
        try:
            from simpleeval import EvalWithCompoundTypes
        except ImportError:
            logger.warning(
                "simpleeval not installed; scheduled alert rule will not be evaluated",
                extra={"pipeline": config.name, "rule": rule.name},
            )
            return {
                "pipeline": config.name,
                "rule": rule.name,
                "matched": False,
                "fired": False,
                "in_cooldown": False,
            }

        latest_run: RunResult | None = None
        if self._db is not None:
            runs = self._db.get_runs(pipeline_name=config.name, limit=1)
            if runs:
                latest_run = runs[0]

        if latest_run is not None:
            records_in = latest_run.records_in
            records_skipped = latest_run.records_skipped
            error_rate = records_skipped / records_in if records_in > 0 else 0.0
            started_at = latest_run.started_at
            finished_at = latest_run.finished_at
            if started_at is not None and started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            if finished_at is not None and finished_at.tzinfo is None:
                finished_at = finished_at.replace(tzinfo=UTC)
            if started_at is not None and finished_at is not None:
                duration_seconds = max(0.0, (finished_at - started_at).total_seconds())
            else:
                duration_seconds = 0.0
            ref_dt = finished_at or started_at
            seconds_since_last_run = (
                max(0.0, (now_dt - ref_dt).total_seconds())
                if ref_dt is not None
                else float("inf")
            )
            namespace = {
                "records_in": records_in,
                "records_out": latest_run.records_out,
                "records_skipped": records_skipped,
                "error_rate": error_rate,
                "status": latest_run.status.value,
                "failed": latest_run.status.value == "failed",
                "duration_seconds": duration_seconds,
                "dlq_count": getattr(latest_run, "dlq_count", 0),
                "has_runs": True,
                "seconds_since_last_run": seconds_since_last_run,
            }
            eval_result = latest_run
        else:
            namespace = {
                "records_in": 0,
                "records_out": 0,
                "records_skipped": 0,
                "error_rate": 0.0,
                "status": "none",
                "failed": False,
                "duration_seconds": 0.0,
                "dlq_count": 0,
                "has_runs": False,
                "seconds_since_last_run": float("inf"),
            }
            eval_result = RunResult(
                run_id=f"cron-{uuid.uuid4().hex[:12]}",
                pipeline_name=config.name,
                status=RunStatus.SUCCESS,
                started_at=now_dt,
                finished_at=now_dt,
                records_in=0,
                records_out=0,
                records_skipped=0,
            )

        matched = False
        fired = False
        in_cooldown = False
        try:
            evaluator = EvalWithCompoundTypes(names=namespace)
            matched = bool(evaluator.eval(rule.condition))
            if matched:
                if self._is_in_cooldown(config.name, rule):
                    in_cooldown = True
                    logger.debug(
                        "Scheduled alert rule in cooldown, skipping",
                        extra={"pipeline": config.name, "rule": rule.name},
                    )
                else:
                    if rule.action == "webhook":
                        fired = self._fire_webhook(rule, eval_result, config)
                    elif rule.action == "email":
                        fired = self._fire_email(rule, eval_result, config)
                    if fired:
                        self._set_cooldown(config.name, rule)

            self._record_evaluation(
                config.name,
                rule.name,
                trigger_type="cron",
                matched=matched,
                fired=fired,
                details={
                    "in_cooldown": in_cooldown,
                    "has_runs": namespace["has_runs"],
                    "status": namespace["status"],
                },
                evaluated_at=now_dt,
            )
        except Exception as exc:
            logger.error(
                "Scheduled alert rule evaluation error",
                extra={"pipeline": config.name, "rule": rule.name, "error": str(exc)},
            )
            self._record_evaluation(
                config.name,
                rule.name,
                trigger_type="cron",
                matched=False,
                fired=False,
                details={"error": str(exc)},
                evaluated_at=now_dt,
            )

        return {
            "pipeline": config.name,
            "rule": rule.name,
            "matched": matched,
            "fired": fired,
            "in_cooldown": in_cooldown,
        }

    def _record_evaluation(
        self,
        pipeline_name: str,
        rule_name: str,
        *,
        trigger_type: str,
        matched: bool,
        fired: bool,
        details: dict | None = None,
        evaluated_at: datetime | None = None,
    ) -> None:
        if self._db is None:
            return
        try:
            self._db.record_alert_evaluation(
                pipeline_name,
                rule_name,
                trigger_type=trigger_type,
                matched=matched,
                fired=fired,
                details=details,
                evaluated_at=evaluated_at,
            )
        except Exception as exc:
            logger.warning(
                "Failed to persist alert evaluation history",
                extra={"pipeline": pipeline_name, "rule": rule_name, "error": str(exc)},
            )

    def _is_in_cooldown(self, pipeline_name: str, rule: AlertRuleConfig) -> bool:
        if self._db is None:
            return False
        last_alerted = self._db.get_alert_cooldown(pipeline_name, rule.name)
        if last_alerted is None:
            return False
        elapsed = (datetime.now(UTC) - last_alerted).total_seconds()
        return elapsed < rule.cooldown_seconds

    def _set_cooldown(self, pipeline_name: str, rule: AlertRuleConfig) -> None:
        if self._db is not None:
            self._db.set_alert_cooldown(
                pipeline_name, rule.name, datetime.now(UTC)
            )

    def _fire_webhook(
        self,
        rule: AlertRuleConfig,
        result: RunResult,
        config: PipelineConfig,
    ) -> bool:
        webhook_url = rule.webhook_url or ""
        try:
            import httpx

            reason = forbidden_url_reason(webhook_url)
            if reason:
                logger.error(
                    "Alert webhook blocked by SSRF policy",
                    extra={"pipeline": config.name, "rule": rule.name, "reason": reason},
                )
                return False

            payload = {
                "pipeline": config.name,
                "rule": rule.name,
                "status": result.status.value,
                "records_in": result.records_in,
                "records_out": result.records_out,
                "records_skipped": result.records_skipped,
                "error": result.error,
                "run_id": result.run_id,
                "timestamp": datetime.now(UTC).isoformat(),
            }
            with httpx.Client(timeout=10, follow_redirects=False, transport=PinnedIPTransport()) as client:
                response = client.post(webhook_url, json=payload)
                response.raise_for_status()
            parsed = urlsplit(webhook_url)
            logger.info(
                "Alert webhook fired",
                extra={
                    "pipeline": config.name,
                    "rule": rule.name,
                    "webhook_host": parsed.hostname or "",
                },
            )
            return True
        except Exception as exc:
            parsed = urlsplit(webhook_url)
            safe_host = parsed.hostname or ""
            err_msg = str(exc)
            if webhook_url:
                err_msg = err_msg.replace(webhook_url, f"{parsed.scheme}://{safe_host}/***")
            logger.error(
                "Alert webhook fire failed",
                extra={
                    "pipeline": config.name,
                    "rule": rule.name,
                    "webhook_host": safe_host,
                    "error_type": type(exc).__name__,
                    "error": err_msg,
                },
            )
            return False

    def _fire_email(
        self,
        rule: AlertRuleConfig,
        result: RunResult,
        config: PipelineConfig,
    ) -> bool:
        try:
            smtp_host = os.environ.get("TRAM_SMTP_HOST", "localhost")
            smtp_port = int(os.environ.get("TRAM_SMTP_PORT", "587"))
            smtp_user = os.environ.get("TRAM_SMTP_USER")
            smtp_pass = os.environ.get("TRAM_SMTP_PASS")
            smtp_tls = os.environ.get("TRAM_SMTP_TLS", "true").lower() != "false"
            smtp_from = os.environ.get("TRAM_SMTP_FROM", "tram@localhost")

            subject = rule.subject.format(pipeline=config.name)
            body = (
                f"TRAM Alert for pipeline: {config.name}\n"
                f"Rule: {rule.name}\n"
                f"Condition: {rule.condition}\n"
                f"Status: {result.status.value}\n"
                f"Records in: {result.records_in}\n"
                f"Records out: {result.records_out}\n"
                f"Records skipped: {result.records_skipped}\n"
                f"Run ID: {result.run_id}\n"
                f"Error: {result.error}\n"
            )

            msg = MIMEText(body)
            msg["Subject"] = subject
            msg["From"] = smtp_from
            msg["To"] = rule.email_to

            with smtplib.SMTP(smtp_host, smtp_port) as smtp:
                if smtp_tls:
                    smtp.starttls()
                if smtp_user and smtp_pass:
                    smtp.login(smtp_user, smtp_pass)
                smtp.send_message(msg)

            logger.info(
                "Alert email fired",
                extra={"pipeline": config.name, "rule": rule.name, "to": rule.email_to},
            )
            return True
        except Exception as exc:
            logger.error(
                "Alert email fire failed",
                extra={"pipeline": config.name, "rule": rule.name, "error": str(exc)},
            )
            return False
