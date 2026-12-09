"""Unit tests for Wave C (v1.9.3) reliability, API, CLI, and pipeline hardening."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import typer
from fastapi import HTTPException

from tram.api.middleware import RateLimitMiddleware
from tram.api.routers.dlq import _replay_envelope_sync
from tram.cli.main import _api_get, _get_api_url, _print_json


def test_rate_limit_middleware_hard_cap_evicts_oldest_non_inflight():
    """RateLimitMiddleware enforces max_tracked_ips even when all slots are recent."""
    mw = RateLimitMiddleware(app=MagicMock(), rate_limit=100, window_seconds=60, max_tracked_ips=502)
    now = time.monotonic()
    for i in range(510):
        ip = f"10.0.0.{i}"
        mw._locks[ip] = asyncio.Lock()
        mw._windows[ip] = deque([now])
        mw._last_seen[ip] = now + i * 0.001

    mw._evict_if_large()
    assert len(mw._windows) <= 502
    assert len(mw._locks) <= 502
    # Oldest entries were evicted, newest retained
    assert "10.0.0.0" not in mw._windows
    assert "10.0.0.509" in mw._windows


def test_dlq_replay_atomic_claim_restores_on_failure(tmp_path, monkeypatch):
    """If the DLQ sink write fails, the atomically claimed envelope is restored."""
    envelope_path = tmp_path / "env_001.json"
    payload = {"_pipeline": "demo", "id": 1}
    envelope_path.write_text(json.dumps(payload), encoding="utf-8")

    class FailingSink:
        def write(self, data, meta):
            raise RuntimeError("sink down")

        def close(self):
            pass

    monkeypatch.setattr(
        "tram.api.routers.dlq.PipelineExecutor._build_dlq_sink",
        lambda self, cfg: FailingSink(),
    )

    with pytest.raises(HTTPException) as exc_info:
        _replay_envelope_sync(envelope_path, MagicMock(), payload, "demo")
    assert exc_info.value.status_code == 502
    # Restored to original path and no leftover claiming files
    assert envelope_path.is_file()
    assert list(tmp_path.glob(".*.claiming-*")) == []


def test_dlq_replay_atomic_claim_conflict_when_already_claimed(tmp_path):
    """Concurrent replay when file was already claimed raises 409 Conflict."""
    missing = tmp_path / "already_claimed.json"
    with pytest.raises(HTTPException) as exc_info:
        _replay_envelope_sync(missing, MagicMock(), {"_pipeline": "demo"}, "demo")
    assert exc_info.value.status_code == 409


def test_cli_api_url_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("TRAM_API_URL", "http://tram.internal:8765///")
    assert _get_api_url() == "http://tram.internal:8765"


def test_cli_print_json_emits_raw_stdout(capsys):
    long_val = "x" * 200
    _print_json({"long_key": long_val, "count": 42})
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed == {"long_key": long_val, "count": 42}


def test_cli_api_get_handles_timeout_cleanly(monkeypatch):
    def _raise_timeout(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "get", _raise_timeout)
    with pytest.raises(typer.Exit) as exc_info:
        _api_get("/api/health")
    assert exc_info.value.exit_code == 1


def test_kafka_to_clickhouse_demo_expressions_valid():
    """Demo pipeline YAML loads, passes lint with 0 errors, and uses bound names."""
    from tram.pipeline.linter import lint
    from tram.pipeline.loader import load_pipeline

    cfg, _ = load_pipeline(Path("pipelines/kafka-to-clickhouse-demo.yaml"))
    errors = [f for f in lint(cfg) if f.severity == "error"]
    assert errors == []
    filter_t = [t for t in cfg.transforms if t.type == "filter"][0]
    assert "record." not in filter_t.condition
    assert "record." not in cfg.sinks[0].condition
    assert cfg.alerts[0].condition == "status == 'failed'"
