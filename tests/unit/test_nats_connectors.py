"""Tests for NATS source and sink connectors."""
from __future__ import annotations

import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tram.connectors.nats.sink import NatsSink
from tram.connectors.nats.source import NatsSource
from tram.core.exceptions import SinkError, SourceError


class TestNatsSink:
    def test_import_error_raises_sink_error(self):
        with patch.dict(sys.modules, {"nats": None}):
            sink = NatsSink({"subject": "test.subject"})
            with pytest.raises(SinkError, match="nats-py"):
                sink.write(b"data", {})

    def test_publish_called(self):
        mock_nc = AsyncMock()
        mock_nats = MagicMock()
        mock_nats.connect = AsyncMock(return_value=mock_nc)

        with patch.dict(sys.modules, {"nats": mock_nats}):
            sink = NatsSink({"subject": "test.sub"})
            sink.write(b'{"x":1}', {})
            mock_nc.close.assert_not_called()
            sink.close()

        mock_nc.publish.assert_called_once_with("test.sub", b'{"x":1}')
        mock_nc.flush.assert_called_once()
        mock_nc.close.assert_called_once()

    def test_credentials_file_passed(self):
        mock_nc = AsyncMock()
        mock_nats = MagicMock()
        mock_nats.connect = AsyncMock(return_value=mock_nc)

        with patch.dict(sys.modules, {"nats": mock_nats}):
            sink = NatsSink({"subject": "test.sub", "credentials_file": "/tmp/creds.nk"})
            sink.write(b"data", {})
            sink.close()

        mock_nats.connect.assert_called_once()
        call_kwargs = mock_nats.connect.call_args[1]
        assert call_kwargs["credentials"] == "/tmp/creds.nk"


class TestNatsSourceQueueGroup:
    def test_default_queue_group_uses_pipeline_name(self):
        src = NatsSource({"subject": "events", "_pipeline_name": "pm-ingest"})
        assert src.queue_group == "pm-ingest"

    def test_explicit_empty_string_means_broadcast(self):
        # queue_group="" is an explicit opt-out — should NOT be replaced with pipeline name
        src = NatsSource({"subject": "events", "queue_group": "", "_pipeline_name": "pm-ingest"})
        assert src.queue_group == ""

    def test_explicit_group_name_used_as_is(self):
        src = NatsSource({"subject": "events", "queue_group": "workers", "_pipeline_name": "pm-ingest"})
        assert src.queue_group == "workers"

    def test_none_group_falls_back_to_pipeline_name(self):
        # model_dump() returns None when queue_group not set
        src = NatsSource({"subject": "events", "queue_group": None, "_pipeline_name": "fm-collect"})
        assert src.queue_group == "fm-collect"

    def test_no_pipeline_name_and_no_group_defaults_to_empty(self):
        src = NatsSource({"subject": "events"})
        assert src.queue_group == ""


class TestNatsSource:
    def test_import_error_raises_source_error(self):
        with patch.dict(sys.modules, {"nats": None}):
            source = NatsSource({"subject": "test.sub"})
            with pytest.raises(SourceError, match="nats-py"):
                list(source.read())

    def test_read_yields_messages(self):
        mock_nats = MagicMock()
        source = NatsSource({"subject": "test.sub"})

        # Pre-populate the message queue and set stop event
        source._msg_queue.put((b'{"x":1}', {"nats_subject": "test.sub"}))
        source._stop_event.set()

        # Mock the background thread so it doesn't actually run
        with patch("threading.Thread") as mock_thread:
            mock_thread.return_value = MagicMock()
            with patch.dict(sys.modules, {"nats": mock_nats}):
                results = list(source.read())

        assert len(results) >= 1
        assert results[0][0] == b'{"x":1}'


    def test_stop_unblocks_read(self):
        import threading
        import time

        mock_nats = MagicMock()
        source = NatsSource({"subject": "test.sub"})
        done = threading.Event()

        def reader():
            with patch("threading.Thread") as mock_thread:
                mock_thread.return_value = MagicMock()
                with patch.dict(sys.modules, {"nats": mock_nats}):
                    list(source.read())
            done.set()

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        time.sleep(0.05)
        source.stop()
        assert done.wait(timeout=2.0), "NatsSource.stop() did not unblock read()"
        t.join(timeout=1.0)


    def test_backpressure_put_unblocks_on_stop_and_slow_thread_skips_unsafe_loop_close(self):
        import os

        with patch.dict(os.environ, {"TRAM_SOURCE_BRIDGE_MAX_COUNT": "1"}):
            source = NatsSource({"subject": "test.sub"})

        # 1. Verify put_cooperative_async receives stop_event and unblocks when full
        captured_cb = {}

        async def fake_subscribe(subject, **kwargs):
            captured_cb["cb"] = kwargs["cb"]

        mock_nc = AsyncMock()
        mock_nc.subscribe.side_effect = fake_subscribe
        mock_nats = MagicMock()
        mock_nats.connect = AsyncMock(return_value=mock_nc)

        source._msg_queue.put_nowait((b"full", {}))
        with patch.dict(sys.modules, {"nats": mock_nats}):
            gen = source.read()
            first = next(gen)
            assert first[0] == b"full"
            # Refill queue and invoke stop via generator close
            source._msg_queue.put_nowait((b"full2", {}))
            gen.close()

        # 2. Verify slow/stuck background thread does not crash on loop.close()
        source2 = NatsSource({"subject": "test.sub"})
        source2._stop_event.set()
        stuck_thread = MagicMock()
        stuck_thread.is_alive.return_value = True
        fake_loop = MagicMock()

        with (
            patch("asyncio.new_event_loop", return_value=fake_loop),
            patch("threading.Thread", return_value=stuck_thread),
            patch.dict(sys.modules, {"nats": mock_nats}),
        ):
            list(source2.read())

        fake_loop.call_soon_threadsafe.assert_called_once_with(fake_loop.stop)
        fake_loop.close.assert_not_called()
