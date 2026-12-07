"""NATS sink connector — persistent background event loop and pooled connection."""
from __future__ import annotations

import asyncio
import logging
import threading

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


@register_sink("nats")
class NatsSink(BaseSink):
    """Publish data to a NATS subject using a persistent connection.

    Config keys:
        servers             (list[str], default ["nats://localhost:4222"])
        subject             (str, required)
        credentials_file    (str, optional)
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.servers: list[str] = config.get("servers", ["nats://localhost:4222"])
        self.subject: str = config["subject"]
        self.credentials_file: str | None = config.get("credentials_file")
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._nc = None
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

        thread = threading.Thread(target=_runner, name="tram-nats-sink", daemon=True)
        thread.start()
        ready.wait(timeout=5.0)
        self._loop = loop
        self._loop_thread = thread
        return loop

    async def _connect(self):
        try:
            import nats
        except ImportError as exc:
            raise SinkError(
                "NATS sink requires nats-py — install with: pip install tram[nats]"
            ) from exc
        kwargs: dict = {"servers": self.servers}
        if self.credentials_file:
            kwargs["credentials"] = self.credentials_file
        self._nc = await nats.connect(**kwargs)
        return self._nc

    async def _drop_connection(self) -> None:
        nc = self._nc
        self._nc = None
        if nc is not None:
            try:
                await nc.close()
            except Exception:
                pass

    async def _async_publish(self, data: bytes) -> None:
        if self._nc is None or getattr(self._nc, "is_closed", False):
            await self._connect()
        try:
            await self._nc.publish(self.subject, data)
            await self._nc.flush()
        except SinkError:
            raise
        except Exception:
            await self._drop_connection()
            await self._connect()
            await self._nc.publish(self.subject, data)
            await self._nc.flush()
        logger.info("Published to NATS", extra={"subject": self.subject, "bytes": len(data)})

    def write(self, data: bytes, meta: dict) -> None:
        try:
            with self._lock:
                loop = self._ensure_loop()
                fut = asyncio.run_coroutine_threadsafe(self._async_publish(data), loop)
                fut.result(timeout=30.0)
        except SinkError:
            raise
        except Exception as exc:
            raise SinkError(f"NATS publish failed: {exc}") from exc

    def close(self) -> None:
        """Close the persistent NATS connection and background event loop (idempotent)."""
        with self._lock:
            loop = self._loop
            thread = self._loop_thread
            self._loop = None
            self._loop_thread = None
            if loop is not None and not loop.is_closed():
                if self._nc is not None:
                    try:
                        fut = asyncio.run_coroutine_threadsafe(self._drop_connection(), loop)
                        fut.result(timeout=5.0)
                    except Exception:
                        self._nc = None
                loop.call_soon_threadsafe(loop.stop)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=5.0)
                try:
                    loop.close()
                except Exception:
                    pass
            else:
                self._nc = None
