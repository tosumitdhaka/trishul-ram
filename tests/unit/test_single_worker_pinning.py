"""Unit tests for single-worker pinning (GH #69)."""

from __future__ import annotations

from unittest.mock import MagicMock

from tram.agent.worker_pool import DISPATCH_ACCEPTED, DispatchOutcome, WorkerPool
from tram.models.pipeline import PipelineConfig, WorkersConfig
from tram.pipeline.controller import PipelineController
from tram.pipeline.linter import _is_multi_worker_spec, lint


def _make_config(
    *,
    schedule_type: str = "stream",
    workers: dict | None = None,
    transforms: list[dict] | None = None,
    source: dict | None = None,
) -> PipelineConfig:
    return PipelineConfig.model_validate({
        "name": "pinned-pipe",
        "schedule": {"type": schedule_type},
        "source": source or {"type": "kafka", "brokers": ["localhost:9092"], "topic": "pm"},
        "serializer_in": {"type": "json"},
        "transforms": transforms or [],
        "sinks": [{"type": "local", "path": "/tmp/out"}],
        **({"workers": workers} if workers is not None else {}),
    })


class TestSingleWorkerPinningClassification:
    def test_is_broadcast_workers_false_for_single_worker_list(self):
        assert PipelineController._is_broadcast_workers(WorkersConfig(list=["worker-0"])) is False
        assert PipelineController._is_broadcast_workers(WorkersConfig(count=1)) is False
        assert PipelineController._is_broadcast_workers(None) is False

    def test_is_broadcast_workers_true_for_multi_worker_specs(self):
        assert PipelineController._is_broadcast_workers(
            WorkersConfig(list=["worker-0", "worker-1"])
        ) is True
        assert PipelineController._is_broadcast_workers(WorkersConfig(count=2)) is True
        assert PipelineController._is_broadcast_workers(WorkersConfig(count="all")) is True

    def test_linter_single_worker_list_does_not_trigger_l013_or_l007(self):
        stream_cfg = _make_config(
            schedule_type="stream",
            workers={"list": ["worker-0"]},
            transforms=[{
                "type": "window_aggregate",
                "window_seconds": 60,
                "operations": {"total": "sum:val"},
            }],
        )
        assert _is_multi_worker_spec(stream_cfg) is False
        findings = lint(stream_cfg, tram_mode="manager")
        assert not any(f.rule_id == "L013" for f in findings)

        batch_cfg = _make_config(
            schedule_type="manual",
            source={"type": "local", "path": "/tmp/in"},
            workers={"list": ["worker-0"]},
        )
        batch_findings = lint(batch_cfg, tram_mode="manager")
        assert not any(f.rule_id == "L007" for f in batch_findings)

    def test_linter_multi_worker_list_still_triggers_l013(self):
        stream_cfg = _make_config(
            schedule_type="stream",
            workers={"list": ["worker-0", "worker-1"]},
            transforms=[{
                "type": "window_aggregate",
                "window_seconds": 60,
                "operations": {"total": "sum:val"},
            }],
        )
        assert _is_multi_worker_spec(stream_cfg) is True
        findings = lint(stream_cfg, tram_mode="manager")
        assert any(f.rule_id == "L013" for f in findings)


class TestSingleWorkerPinningBatchDispatch:
    def test_worker_pool_resolve_single_worker_list(self):
        pool = WorkerPool(["http://w0:8001", "http://w1:8001"])
        pool._worker_ids = {"worker-0": "http://w0:8001", "worker-1": "http://w1:8001"}
        pool._url_to_worker_id = {"http://w0:8001": "worker-0", "http://w1:8001": "worker-1"}
        pool._health = {
            "http://w0:8001": {"ok": True, "active_runs": 5, "running_pipelines": []},
            "http://w1:8001": {"ok": True, "active_runs": 0, "running_pipelines": []},
        }
        assert pool.resolve(WorkersConfig(list=["worker-0"])) == ["http://w0:8001"]

    def test_run_batch_passes_single_worker_list_to_dispatch_with_result(self):
        mock_pool = MagicMock()
        mock_pool.dispatch_with_result.return_value = DispatchOutcome(
            worker_url="http://w0:8001",
            outcome=DISPATCH_ACCEPTED,
        )
        controller = PipelineController(worker_pool=mock_pool)
        cfg = _make_config(
            schedule_type="manual",
            source={"type": "local", "path": "/tmp/in"},
            workers={"list": ["worker-0"]},
        )
        controller.manager.register(cfg, "name: pinned-pipe\n")
        controller._run_batch("pinned-pipe", run_id="run-1", origin="manual")

        mock_pool.dispatch_with_result.assert_called_once()
        kwargs = mock_pool.dispatch_with_result.call_args.kwargs
        assert kwargs["workers_cfg"] == WorkersConfig(list=["worker-0"])
