"""Regression coverage for read-scoped ES scroll cleanup (no live cluster)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, call

import pytest

from tram.connectors.elasticsearch.source import ElasticsearchSource
from tram.core.exceptions import SourceError

_MISSING = object()
_NON_INDIVIDUAL_IDS = [
    "_all", "_ALL", "first,second", " first", "first second", "*", ["first", "second"],
]


def _page(token, *ids):
    response = {"hits": {"hits": [{"_source": {"id": i}} for i in ids]}}
    if token is not _MISSING:
        response["_scroll_id"] = token
    return response


def _source():
    return ElasticsearchSource({"hosts": ["http://127.0.0.1:1"], "index": "fixture"})


def _client(first, *subsequent):
    client = MagicMock()
    client.search.return_value = first
    client.scroll.side_effect = list(subsequent)
    client.options.return_value.clear_scroll.return_value = {
        "succeeded": True,
        "num_freed": 1,
    }
    return client


def _assert_cleanup(client, token):
    client.close.assert_called_once_with()
    client.clear_scroll.assert_not_called()
    if token is None:
        client.options.assert_not_called()
        assert client.mock_calls[-1] == call.close()
    else:
        client.options.assert_called_once_with(
            max_retries=0, request_timeout=2.0, retry_on_timeout=False,
        )
        client.options.return_value.clear_scroll.assert_called_once_with(scroll_id=token)
        assert client.mock_calls[-1] == call.close()
        assert client.mock_calls.index(call.options().clear_scroll(scroll_id=token)) < (
            client.mock_calls.index(call.close())
        )


def test_no_start_does_not_open_a_client(monkeypatch):
    source = _source()
    build = MagicMock()
    monkeypatch.setattr(source, "_build_client", build)
    gen = source.read()
    gen.close()
    gen.close()
    source.close()
    build.assert_not_called()


@pytest.mark.parametrize("stop", [None, 1, 2])
def test_exhaust_or_cancel_uses_latest_id_and_preserves_pages(monkeypatch, stop):
    client = _client(_page("first", 1, 2), _page("second", 3), _page("terminal"))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)

    gen = source.read()
    if stop is None:
        result = list(gen)
    else:
        result = [next(gen) for _ in range(stop)]
    gen.close()
    gen.close()
    source.close()

    assert result == [(b'[{"id": 1}, {"id": 2}]', {"index": "fixture"})] + (
        [(b'[{"id": 3}]', {"index": "fixture"})] if stop != 1 else []
    )
    assert client.scroll.call_args_list == (
        [] if stop == 1 else [call(scroll_id="first", scroll="2m")]
        if stop == 2 else [
            call(scroll_id="first", scroll="2m"),
            call(scroll_id="second", scroll="2m"),
        ]
    )
    _assert_cleanup(client, {None: "terminal", 1: "first", 2: "second"}[stop])


def test_empty_first_page_cleared(monkeypatch):
    client = _client(_page("empty"))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == []
    client.scroll.assert_not_called()
    _assert_cleanup(client, "empty")


def test_initial_search_error_still_closes_without_clear(monkeypatch):
    client = _client(None)
    original = ValueError("original search failure")
    client.search.side_effect = original
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    with pytest.raises(SourceError, match="original search failure") as error:
        list(source.read())
    assert error.value.__cause__ is original
    _assert_cleanup(client, None)


@pytest.mark.parametrize(
    ("reply", "cause", "target"),
    [
        (ValueError("page rejected"), ValueError, "known"),
        ({"_scroll_id": "rotated", "hits": {}}, KeyError, "rotated"),
        ({"_scroll_id": "rotated", "hits": {"hits": [{}]}}, KeyError, "rotated"),
        (_page(_MISSING, 2), KeyError, "known"),
    ],
)
def test_late_error_and_failing_cleanup_keep_primary_error(
    monkeypatch, caplog, reply, cause, target,
):
    client = _client(_page("known", 1), reply)
    client.options.return_value.clear_scroll.side_effect = RuntimeError("cleanup detail")
    client.close.side_effect = RuntimeError("close detail")
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    gen = source.read()
    assert next(gen) == (b'[{"id": 1}]', {"index": "fixture"})
    with pytest.raises(SourceError) as error:
        next(gen)
    assert isinstance(error.value.__cause__, cause)
    if isinstance(reply, Exception):
        assert error.value.__cause__ is reply
    gen.close()
    _assert_cleanup(client, target)
    assert "Elasticsearch scroll cleanup failed" in caplog.text
    assert "Elasticsearch client close failed" in caplog.text
    assert "cleanup detail" not in caplog.text and "close detail" not in caplog.text


def test_generator_cancel_does_not_raise_cleanup_failures(monkeypatch, caplog):
    client = _client(_page("known", 1))
    client.options.return_value.clear_scroll.side_effect = RuntimeError("clear detail")
    client.close.side_effect = RuntimeError("close detail")
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    gen = source.read()
    assert next(gen) == (b'[{"id": 1}]', {"index": "fixture"})
    gen.close()
    gen.close()
    with pytest.raises(StopIteration):
        next(gen)
    client.scroll.assert_not_called()
    _assert_cleanup(client, "known")
    assert "scroll cleanup failed" in caplog.text
    assert "client close failed" in caplog.text


@pytest.mark.parametrize("invalid", [None, "", ["known", "other"], 10, {"token": "known"}])
def test_invalid_terminal_id_never_becomes_cleanup_target(monkeypatch, invalid):
    client = _client(_page("known", 42), _page(invalid))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == [(b'[{"id": 42}]', {"index": "fixture"})]
    _assert_cleanup(client, "known")


@pytest.mark.parametrize("invalid", [None, "", ["unknown"], "_all", "first,second"])
def test_invalid_initial_empty_page_has_no_cleanup_target(monkeypatch, invalid):
    client = _client(_page(invalid))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == []
    _assert_cleanup(client, None)


@pytest.mark.parametrize("invalid", _NON_INDIVIDUAL_IDS)
def test_non_individual_initial_id_never_reaches_cleanup(monkeypatch, invalid):
    client = _client(_page(invalid, 17))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    gen = source.read()
    assert next(gen) == (b'[{"id": 17}]', {"index": "fixture"})
    gen.close()
    gen.close()
    client.scroll.assert_not_called()
    _assert_cleanup(client, None)


@pytest.mark.parametrize("invalid", _NON_INDIVIDUAL_IDS)
def test_non_individual_late_id_retains_only_prior_observed_token(monkeypatch, invalid):
    client = _client(_page("known-token_+/=", 18), _page(invalid))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == [(b'[{"id": 18}]', {"index": "fixture"})]
    client.scroll.assert_called_once_with(scroll_id="known-token_+/=", scroll="2m")
    _assert_cleanup(client, "known-token_+/=")


def test_non_individual_late_id_before_parse_failure_keeps_primary_error(monkeypatch):
    client = _client(_page("known", 19), {"_scroll_id": "_all", "hits": {}})
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    gen = source.read()
    assert next(gen) == (b'[{"id": 19}]', {"index": "fixture"})
    with pytest.raises(SourceError) as error:
        next(gen)
    assert isinstance(error.value.__cause__, KeyError)
    _assert_cleanup(client, "known")


def test_missing_initial_id_closes_without_guessing(monkeypatch):
    client = _client(_page(_MISSING, 1))
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    with pytest.raises(SourceError) as error:
        list(source.read())
    assert isinstance(error.value.__cause__, KeyError)
    _assert_cleanup(client, None)


def test_clear_uncertain_receipt_and_close_failure_not_read_failure(monkeypatch, caplog):
    client = _client(_page("known", 1), _page("terminal"))
    client.options.return_value.clear_scroll.return_value = {"succeeded": True, "num_freed": 0}
    client.close.side_effect = RuntimeError("close detail")
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == [(b'[{"id": 1}]', {"index": "fixture"})]
    _assert_cleanup(client, "terminal")
    assert "did not confirm a release" in caplog.text
    assert "Elasticsearch client close failed" in caplog.text
    assert "close detail" not in caplog.text


def test_clear_setup_failure_still_closes_client(monkeypatch, caplog):
    client = _client(_page("known"))
    client.options.side_effect = RuntimeError("options detail")
    source = _source()
    monkeypatch.setattr(source, "_build_client", lambda: client)
    assert list(source.read()) == []
    client.close.assert_called_once_with()
    assert "scroll cleanup failed" in caplog.text
    assert "options detail" not in caplog.text


def test_same_source_interleaved_iterators_and_reuse(monkeypatch):
    clients = [
        _client(_page("a", 1)),
        _client(_page("b", 2), _page("b-last")),
        _client(_page("c")),
    ]
    source = _source()
    monkeypatch.setattr(source, "_build_client", MagicMock(side_effect=clients))
    a, b = source.read(), source.read()
    assert next(a)[0] == b'[{"id": 1}]'
    assert next(b)[0] == b'[{"id": 2}]'
    a.close()
    a.close()
    _assert_cleanup(clients[0], "a")
    clients[1].close.assert_not_called()
    assert list(b) == []
    _assert_cleanup(clients[1], "b-last")
    assert list(source.read()) == []
    _assert_cleanup(clients[2], "c")


def test_real_sdk_does_not_retry_cleanup_503(monkeypatch, caplog):
    elasticsearch = pytest.importorskip("elasticsearch")
    from elastic_transport import ApiResponseMeta, BaseNode, HttpHeaders
    from elastic_transport._node._base import NodeApiResponse

    events = []

    class OfflineNode(BaseNode):
        def perform_request(self, method, target, body=None, headers=None, request_timeout=None):
            if method == "POST":
                assert target == "/fixture/_search?scroll=2m"
                assert json.loads(body) == {"query": {"match_all": {}}, "size": 500}
                response = _page("single-observed", 1)
                status = 200
            else:
                assert (method, target) == ("DELETE", "/_search/scroll")
                assert json.loads(body) == {"scroll_id": "single-observed"}
                assert request_timeout == 2.0
                response = {"error": {"type": "fixture_error", "reason": "refused"}, "status": 503}
                status = 503
            events.append(method)
            return NodeApiResponse(
                ApiResponseMeta(
                    status,
                    "1.1",
                    HttpHeaders({"content-type": "application/json", "x-elastic-product": "Elasticsearch"}),
                    0.0,
                    self.config,
                ),
                json.dumps(response).encode(),
            )

        def close(self):
            events.append("close")

    build = elasticsearch.Elasticsearch
    monkeypatch.setattr(
        elasticsearch, "Elasticsearch", lambda **kwargs: build(node_class=OfflineNode, **kwargs),
    )
    gen = _source().read()
    assert next(gen) == (b'[{"id": 1}]', {"index": "fixture"})
    gen.close()
    gen.close()
    assert events == ["POST", "DELETE", "close"]
    assert "scroll cleanup failed" in caplog.text
