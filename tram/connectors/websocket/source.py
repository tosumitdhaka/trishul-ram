"""WebSocket source — consumes messages from a WebSocket server."""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Generator

from tram.connectors.bridge import BoundedBridgeQueue
from tram.core.config import source_bridge_max_bytes, source_bridge_max_count
from tram.core.exceptions import SourceError
from tram.interfaces.base_source import BaseSource
from tram.registry.registry import register_source

logger = logging.getLogger(__name__)

# A private producer outcome, distinct from interruption or failure.
_CLEAN_CLOSE = object()


@register_source("websocket")
class WebSocketSource(BaseSource):
    """Connect to a WebSocket server and yield received messages.

    Config:
        url (str): WebSocket URL (ws:// or wss://).
        extra_headers (dict): Additional HTTP headers for the handshake.
        ping_interval (int): Seconds between keep-alive pings. Default 20.
        reconnect (bool): Auto-reconnect on disconnect. Default True.
        reconnect_delay (int): Seconds to wait before reconnecting. Default 5.

    The internal producer→reader bridge is bounded by count and bytes
    (``TRAM_SOURCE_BRIDGE_MAX_COUNT`` / ``TRAM_SOURCE_BRIDGE_MAX_BYTES``).
    Overflow backpressures the asyncio loop cooperatively (the loop stays
    responsive to stop signals and pings) and never drops a payload
    (V18-01 §9).
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.url: str = config["url"]
        self.extra_headers: dict = config.get("extra_headers", {})
        self.ping_interval: int = config.get("ping_interval", 20)
        self.reconnect: bool = config.get("reconnect", True)
        self.reconnect_delay: int = config.get("reconnect_delay", 5)
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._async_stop: asyncio.Event | None = None
        self._active_ws = None
        self._ws_task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None

    def stop(self) -> None:
        """Signal the WebSocket loop to stop, close active socket, and cancel receive task."""
        self._stop_event.set()
        with self._state_lock:
            loop = self._loop
            async_stop = self._async_stop
            ws = self._active_ws
            task = self._ws_task

        if loop is not None and not loop.is_closed():
            def _abort() -> None:
                if async_stop is not None:
                    async_stop.set()
                if ws is not None:
                    async def _close_ws() -> None:
                        try:
                            await ws.close()
                        except Exception:
                            pass
                    loop.create_task(_close_ws())
                if task is not None and not task.done():
                    task.cancel()

            try:
                loop.call_soon_threadsafe(_abort)
            except RuntimeError:
                pass

    def close(self) -> None:
        """Stop the source and wait (bounded) for the background event loop thread to exit."""
        self.stop()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)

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

    def read(self) -> Generator[tuple[bytes, dict]]:
        try:
            import websockets  # noqa: F401
        except ImportError as exc:
            raise SourceError(
                "WebSocket source requires websockets — install with: pip install tram[websocket]"
            ) from exc

        bridge: BoundedBridgeQueue = BoundedBridgeQueue(
            max_count=source_bridge_max_count(),
            max_bytes=source_bridge_max_bytes(),
        )
        stop_flag = self._stop_event
        clean_finished = threading.Event()

        def _run_loop() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            async_stop = asyncio.Event()
            if stop_flag.is_set():
                async_stop.set()
            task = loop.create_task(self._ws_loop(bridge, stop_flag, async_stop))
            with self._state_lock:
                self._loop = loop
                self._async_stop = async_stop
                self._ws_task = task
            outcome = None
            try:
                outcome = loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass
            finally:
                # Cancel and drain any remaining helper tasks (e.g. ws.close())
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    try:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                    except Exception:
                        outcome = None
                with self._state_lock:
                    if self._loop is loop:
                        self._loop = None
                        self._async_stop = None
                        self._ws_task = None
                        self._active_ws = None
                loop.close()
            # No producer can admit another message after this outcome and
            # teardown. Signal independently of the bounded payload queue.
            if outcome is _CLEAN_CLOSE and not stop_flag.is_set() and not async_stop.is_set():
                clean_finished.set()

        t = threading.Thread(target=_run_loop, name="tram-ws-source", daemon=True)
        with self._state_lock:
            self._thread = t
        t.start()

        try:
            while not stop_flag.is_set() or not bridge.empty():
                try:
                    item = bridge.get(timeout=0.2)
                    if item is None:
                        if not self.reconnect:
                            break
                        continue
                    data, meta = item
                    yield data, meta
                except queue.Empty:
                    # Check emptiness *after* observing producer completion:
                    # a final payload may have arrived since get() timed out.
                    if clean_finished.is_set() and bridge.empty():
                        break
                    if stop_flag.is_set() and not t.is_alive():
                        break
                    continue
        finally:
            self.stop()
            t.join(timeout=5.0)
            with self._state_lock:
                if self._thread is t:
                    self._thread = None

    async def _ws_loop(
        self,
        bridge: BoundedBridgeQueue,
        stop_flag: threading.Event,
        async_stop: asyncio.Event | None = None,
    ):
        import websockets

        if async_stop is None:
            async_stop = asyncio.Event()

        while not stop_flag.is_set() and not async_stop.is_set():
            clean_close = False
            try:
                async with websockets.connect(
                    self.url,
                    additional_headers=self.extra_headers,
                    ping_interval=self.ping_interval,
                ) as ws:
                    with self._state_lock:
                        self._active_ws = ws
                    try:
                        logger.info("WebSocket connected: %s", self.url)
                        async for message in ws:
                            if stop_flag.is_set() or async_stop.is_set():
                                break
                            if isinstance(message, str):
                                data = message.encode("utf-8")
                            else:
                                data = bytes(message)
                            put_ok = await bridge.put_cooperative_async(
                                (data, {"source": "websocket", "url": self.url}),
                                stop_event=stop_flag,
                            )
                            if not put_ok:
                                break
                        else:
                            # Only a naturally exhausted iterator with an
                            # observed normal close qualifies; a premature
                            # break or an exception is not end of input.
                            clean_close = not self.reconnect and ws.close_code == 1000
                    finally:
                        with self._state_lock:
                            if self._active_ws is ws:
                                self._active_ws = None
                if (
                    clean_close
                    and not self.reconnect
                    and not stop_flag.is_set()
                    and not async_stop.is_set()
                ):
                    return _CLEAN_CLOSE
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_flag.is_set() or async_stop.is_set():
                    break
                logger.warning("WebSocket error: %s", exc)
                # Disconnect signal: never block the event loop on the bound —
                # poll put_nowait and honour stop so a closed generator cannot
                # strand the loop thread behind a full bridge.
                while not stop_flag.is_set() and not async_stop.is_set():
                    try:
                        bridge.put_nowait(None)
                        break
                    except queue.Full:
                        await asyncio.sleep(0.05)

            if not self.reconnect or stop_flag.is_set() or async_stop.is_set():
                break

            logger.info("WebSocket reconnecting in %d s", self.reconnect_delay)
            try:
                await asyncio.wait_for(async_stop.wait(), timeout=self.reconnect_delay)
                break
            except TimeoutError:
                pass
