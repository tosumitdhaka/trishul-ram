"""WebSocket sink — persistent background event loop and pooled connection."""

from __future__ import annotations

import asyncio
import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


@register_sink("websocket")
class WebSocketSink(BaseSink):
    """Send serialized records to a WebSocket endpoint over a persistent connection.

    Config:
        url (str): WebSocket URL (ws:// or wss://).
        extra_headers (dict): Additional HTTP headers for the handshake.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.url: str = config["url"]
        self.extra_headers: dict = config.get("extra_headers", {})
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._ws = None
        self._lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        thread = threading.Thread(target=_runner, name="tram-ws-sink", daemon=True)
        thread.start()
        ready.wait(timeout=5.0)
        self._loop = loop
        self._loop_thread = thread
        return loop

    def test_connection(self) -> dict:
        import socket
        import time
        from urllib.parse import urlparse
        t0 = time.monotonic()
        url = self.config.get("url", "")
        if not url:
            raise RuntimeError("No 'url' in config")
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        if not host:
            raise RuntimeError(f"Cannot parse host from URL: {url}")
        try:
            with socket.create_connection((host, port), timeout=8):
                latency = int((time.monotonic() - t0) * 1000)
                return {"ok": True, "latency_ms": latency, "detail": f"TCP {host}:{port} OK"}
        except Exception as exc:
            raise RuntimeError(f"WebSocket TCP probe failed: {exc}")

    async def _connect(self):
        try:
            import websockets
        except ImportError as exc:
            raise SinkError(
                "WebSocket sink requires websockets — install with: pip install tram[websocket]"
            ) from exc
        self._ws = await websockets.connect(
            self.url,
            additional_headers=self.extra_headers,
        )
        return self._ws

    async def _drop_connection(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def _send(self, data: bytes) -> None:
        if self._ws is None or getattr(self._ws, "closed", False):
            await self._connect()
        try:
            await self._ws.send(data)
        except SinkError:
            raise
        except Exception:
            await self._drop_connection()
            await self._connect()
            await self._ws.send(data)

    def write(self, data: bytes, meta: dict) -> None:
        try:
            with self._lock:
                loop = self._ensure_loop()
                fut = asyncio.run_coroutine_threadsafe(self._send(data), loop)
                fut.result(timeout=30.0)
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(f"WebSocket send error: {exc}") from exc

    def close(self) -> None:
        """Close the persistent WebSocket connection and background event loop (idempotent)."""
        with self._lock:
            loop = self._loop
            thread = self._loop_thread
            self._loop = None
            self._loop_thread = None
            if loop is not None and not loop.is_closed():
                if self._ws is not None:
                    try:
                        fut = asyncio.run_coroutine_threadsafe(self._drop_connection(), loop)
                        fut.result(timeout=5.0)
                    except Exception:
                        self._ws = None
                loop.call_soon_threadsafe(loop.stop)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=5.0)
                try:
                    loop.close()
                except Exception:
                    pass
            else:
                self._ws = None
