"""Regression tests for Phase 5 Group B: Source shutdown safety & error propagation (Q7, Q8, Q14)."""

from __future__ import annotations

import socket
import sys
import threading
import time
import types

import pytest

from tram.core.exceptions import SourceError


class TestWebSocketShutdownQ7:
    def test_stop_interrupts_reconnect_wait_promptly(self, monkeypatch):
        from tram.connectors.websocket.source import WebSocketSource

        connect_attempts = 0

        class _FailingConnect:
            async def __aenter__(self):
                nonlocal connect_attempts
                connect_attempts += 1
                raise OSError("connection refused")

            async def __aexit__(self, *args):
                return False

        fake_ws = types.ModuleType("websockets")
        fake_ws.connect = lambda *a, **kw: _FailingConnect()
        monkeypatch.setitem(sys.modules, "websockets", fake_ws)

        source = WebSocketSource(
            {
                "url": "ws://127.0.0.1:9999/ws",
                "reconnect": True,
                "reconnect_delay": 30,
            }
        )

        def _stop_soon():
            time.sleep(0.15)
            source.stop()

        stopper = threading.Thread(target=_stop_soon, daemon=True)
        stopper.start()

        start = time.monotonic()
        items = list(source.read())
        elapsed = time.monotonic() - start
        stopper.join(timeout=2.0)

        assert items == []
        assert connect_attempts >= 1
        assert elapsed < 3.0, f"stop() took {elapsed:.2f}s instead of interrupting reconnect_delay"


class TestNatsErrorPropagationQ8:
    def test_connect_failure_raises_source_error_promptly(self, monkeypatch):
        from tram.connectors.nats.source import NatsSource

        async def _boom(*_args, **_kwargs):
            raise RuntimeError("nats broker unreachable")

        fake_nats = types.ModuleType("nats")
        fake_nats.connect = _boom
        monkeypatch.setitem(sys.modules, "nats", fake_nats)

        source = NatsSource({"servers": ["nats://127.0.0.1:4222"], "subject": "demo.>"})

        start = time.monotonic()
        with pytest.raises(SourceError, match="nats broker unreachable"):
            list(source.read())
        elapsed = time.monotonic() - start

        assert elapsed < 3.0, f"NATS connect failure hung for {elapsed:.2f}s"


class TestSyslogTcpShutdownQ14:
    def test_tcp_stop_unblocks_and_drains_queued_records(self):
        from tram.connectors.syslog.source import SyslogSource

        # Pick an ephemeral free port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        source = SyslogSource(
            {
                "host": "127.0.0.1",
                "port": port,
                "protocol": "tcp",
                "max_queue_size": 100,
            }
        )

        received: list[bytes] = []
        reader_error: list[BaseException] = []

        def _reader():
            try:
                for raw, _meta in source.read():
                    received.append(raw)
            except BaseException as exc:  # pragma: no cover
                reader_error.append(exc)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

        # Wait until listener socket is bound
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2) as client:
                    client.sendall(b"<134>1 2026-01-01T00:00:00Z host app - - - hello-1\n")
                    client.sendall(b"<134>1 2026-01-01T00:00:01Z host app - - - hello-2\n")
                    time.sleep(0.1)
                break
            except OSError:
                time.sleep(0.05)

        time.sleep(0.15)
        start = time.monotonic()
        source.stop()
        t.join(timeout=3.0)
        elapsed = time.monotonic() - start

        assert not reader_error
        assert not t.is_alive(), "Syslog TCP reader thread failed to exit on stop()"
        assert elapsed < 3.0
        assert len(received) == 2
        assert b"hello-1" in received[0]
        assert b"hello-2" in received[1]
