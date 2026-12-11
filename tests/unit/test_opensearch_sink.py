"""Unit tests for OpenSearch sink connector (including 429 Retry-After backoff)."""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest

from tram.connectors.opensearch.sink import (
    OpenSearchSink,
    _extract_status_and_retry_after,
    _parse_retry_after,
)
from tram.core.exceptions import SinkError


def _make_sink(**overrides) -> OpenSearchSink:
    cfg = {
        "hosts": ["http://localhost:9200"],
        "index": "pm-test",
        "retry_delay_seconds": 0.5,
        "max_backoff_seconds": 10.0,
    }
    cfg.update(overrides)
    return OpenSearchSink(cfg)


def _install_opensearch(mock_client: MagicMock):
    mock_mod = MagicMock()
    mock_mod.OpenSearch.return_value = mock_client
    return patch.dict(sys.modules, {"opensearchpy": mock_mod})


class Fake429Error(Exception):
    def __init__(self, message="429 Too Many Requests", status_code=429, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers or {}


class TestRetryAfterParsing:
    def test_delta_seconds(self):
        assert _parse_retry_after("5") == 5.0
        assert _parse_retry_after("1.5") == 1.5
        assert _parse_retry_after(3) == 3.0
        assert _parse_retry_after("-2") == 0.0

    def test_http_date(self):
        future = datetime.now(UTC) + timedelta(seconds=12)
        parsed = _parse_retry_after(format_datetime(future, usegmt=True))
        assert parsed is not None
        assert 8.0 <= parsed <= 13.0

    def test_invalid_returns_none(self):
        assert _parse_retry_after(None) is None
        assert _parse_retry_after("") is None
        assert _parse_retry_after("not-a-date") is None

    def test_extract_status_and_retry_after_case_insensitive(self):
        exc = Fake429Error(headers={"retry-after": "4"})
        status, retry_after = _extract_status_and_retry_after(exc)
        assert status == 429
        assert retry_after == 4.0


class TestOpenSearch429Handling:
    def test_import_error_raises_sink_error(self):
        sink = _make_sink()
        with patch.dict(sys.modules, {"opensearchpy": None}):
            with pytest.raises(SinkError, match="opensearch-py"):
                sink.write(json.dumps([{"a": 1}]).encode(), {})

    def test_http_429_retries_with_retry_after_and_succeeds(self):
        mock_client = MagicMock()
        mock_client.bulk.side_effect = [
            Fake429Error(headers={"Retry-After": "3"}),
            {"errors": False, "items": [{"index": {"status": 201}}]},
        ]
        sink = _make_sink(max_429_retries=2)
        sleeps: list[float] = []

        with _install_opensearch(mock_client), patch(
            "tram.connectors.opensearch.sink.time.sleep", side_effect=sleeps.append
        ):
            sink.write(json.dumps([{"id": 1}]).encode(), {})

        assert mock_client.bulk.call_count == 2
        assert len(sleeps) == 1
        assert sleeps[0] >= 3.0

    def test_http_429_exhausted_raises_sink_error(self):
        mock_client = MagicMock()
        mock_client.bulk.side_effect = Fake429Error(headers={"Retry-After": "1"})
        sink = _make_sink(max_429_retries=2)

        with _install_opensearch(mock_client), patch(
            "tram.connectors.opensearch.sink.time.sleep"
        ):
            with pytest.raises(SinkError, match="bulk request failed"):
                sink.write(json.dumps([{"id": 1}]).encode(), {})

        assert mock_client.bulk.call_count == 3

    def test_per_item_429_bulk_rejection_retries_only_rejected_records(self):
        mock_client = MagicMock()
        # First bulk: doc 0 ok, doc 1 rejected with 429
        # Second bulk: only doc 1 retried and succeeds
        mock_client.bulk.side_effect = [
            {
                "errors": True,
                "items": [
                    {"index": {"status": 201}},
                    {"index": {"status": 429, "error": {"type": "es_rejected_execution_exception"}}},
                ],
            },
            {
                "errors": False,
                "items": [{"index": {"status": 201}}],
            },
        ]
        sink = _make_sink(max_429_retries=2, retry_delay_seconds=0.1)

        with _install_opensearch(mock_client), patch(
            "tram.connectors.opensearch.sink.time.sleep"
        ):
            sink.write(json.dumps([{"id": 1}, {"id": 2}]).encode(), {})

        assert mock_client.bulk.call_count == 2
        second_body = mock_client.bulk.call_args_list[1].kwargs["body"].decode()
        second_docs = [json.loads(line) for line in second_body.strip().splitlines()[1::2]]
        assert second_docs == [{"id": 2}]

    def test_per_item_non_429_error_not_retried_and_raises(self):
        mock_client = MagicMock()
        mock_client.bulk.return_value = {
            "errors": True,
            "items": [
                {"index": {"status": 400, "error": {"type": "mapper_parsing_exception"}}},
            ],
        }
        sink = _make_sink(max_429_retries=3)

        with _install_opensearch(mock_client):
            with pytest.raises(SinkError, match="failed to index"):
                sink.write(json.dumps([{"id": 1}]).encode(), {})

        assert mock_client.bulk.call_count == 1

    def test_backoff_bounded_by_max_backoff_seconds(self):
        sink = _make_sink(retry_delay_seconds=2.0, max_backoff_seconds=5.0)
        delay = sink._compute_backoff(attempt=4, retry_after=30.0)
        assert delay == 5.0

    def test_model_accepts_429_fields(self):
        from tram.models.pipeline import OpenSearchSinkConfig

        cfg = OpenSearchSinkConfig(
            type="opensearch",
            hosts=["http://localhost:9200"],
            index="pm-test",
            max_429_retries=5,
            max_backoff_seconds=30.0,
        )
        assert cfg.max_429_retries == 5
        assert cfg.max_backoff_seconds == 30.0
