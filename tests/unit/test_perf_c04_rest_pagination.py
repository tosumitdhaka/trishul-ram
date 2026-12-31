"""Offset pagination must either advance or fail before any HTTP I/O."""

from contextlib import closing
from functools import partial
from itertools import islice
from unittest.mock import Mock

import httpx
import pytest

from tram.connectors.rest.source import RestSource
from tram.core.exceptions import SourceError

URL = "https://fixture.invalid/rows"
CONFIG_ERROR = "REST page_size must be >= 1 when pagination is enabled"


@pytest.mark.parametrize("size", [0, -2, "0"])
def test_invalid_paginated_size_rejected_before_client(monkeypatch, size):
    client = Mock(side_effect=AssertionError("invalid configuration opened HTTP client"))
    monkeypatch.setattr(httpx, "Client", client)
    with pytest.raises(SourceError, match=CONFIG_ERROR):
        list(RestSource({"url": URL, "paginate": True, "page_size": size}).read())
    client.assert_not_called()


def test_executor_surfaces_invalid_size_without_any_delivery(tmp_path, monkeypatch):
    from tram.models.pipeline import PipelineConfig
    from tram.pipeline.executor import PipelineExecutor

    client = Mock(side_effect=AssertionError("unexpected HTTP I/O"))
    monkeypatch.setattr(httpx, "Client", client)
    out = tmp_path / "sink"
    cfg = PipelineConfig(
        name="bad-rest-page-size",
        source={"type": "rest", "url": URL, "paginate": True, "page_size": 0},
        serializer_in={"type": "json"},
        serializer_out={"type": "json"},
        sinks=[{"type": "local", "path": str(out)}],
    )
    result = PipelineExecutor().batch_run(cfg).to_dict()
    assert result["status"] == "failed" and result["error"] == CONFIG_ERROR
    assert (result["records_in"], result["records_out"], result["disposition"]) == (0, 0, {})
    assert not list(out.glob("*"))
    client.assert_not_called()


@pytest.mark.parametrize("size", [None, 0, -1, 2])
def test_nonpaginated_ignores_numeric_page_size(monkeypatch, size):
    seen = []

    def response(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, content=b"one body")

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(response))
    )
    cfg = {"url": URL, "params": {"tenant": "test"}}
    if size is not None:
        cfg["page_size"] = size
    assert list(RestSource(cfg).read()) == [(b"one body", {"source_url": URL, "source_path": URL})]
    assert seen == [{"tenant": "test"}]


@pytest.mark.parametrize("size,n", [(None, 101), (1, 3), (2, 4), (8, 0), (512, 1500)])
def test_pages_progress_preserving_request_and_consumer(monkeypatch, size, n):
    import json

    calls = []
    expected_size = 100 if size is None else size
    rows = [{"id": i} for i in range(n)]

    def response(request):
        params = dict(request.url.params)
        assert params["tenant"] == "test" and params["limit"] == str(expected_size)
        assert request.extensions["timeout"]["read"] == 9
        start = int(params["start"])
        calls.append(start)
        return httpx.Response(200, json={"data": {"rows": rows[start : start + expected_size]}})

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(response))
    )
    cfg = {
        "url": URL,
        "paginate": True,
        "page_param": "start",
        "timeout": 9,
        "params": {"tenant": "test"},
        "response_path": "data.rows",
    }
    if size is not None:
        cfg["page_size"] = size
    offsets = list(range(0, n + 1, expected_size))
    with closing(RestSource(cfg).read()) as it:
        pages = list(islice(it, len(offsets) + 1))
    assert calls == offsets
    assert [m for _, m in pages] == [{"source_url": URL, "page": i} for i in offsets]
    assert [r for b, _ in pages for r in json.loads(b)] == rows


def test_valid_http_error_propagates_without_another_request(monkeypatch):
    calls = []

    def response(request):
        calls.append(request.url.params["offset"])
        return httpx.Response(503)

    monkeypatch.setattr(
        httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(response))
    )
    with pytest.raises(SourceError, match="REST request failed"):
        list(RestSource({"url": URL, "paginate": True, "page_size": 1}).read())
    assert calls == ["0"]
