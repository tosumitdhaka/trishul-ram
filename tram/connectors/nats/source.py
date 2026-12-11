"""NATS source connector — subscribes and streams messages via asyncio bridge."""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
from collections.abc import Iterator

from tram.connectors.bridge import BoundedBridgeQueue
from tram.core.config import source_bridge_max_bytes, source_bridge_max_count
from tram.core.exceptions import SourceError
from tram.interfaces.base_source import BaseSource
from tram.registry.registry import register_source

logger = logging.getLogger(__name__)

_SENTINEL = object()


@register_source("nats")
class NatsSource(BaseSource):
    """Subscribe to a NATS subject and yield messages as a stream.

    Uses a background daemon thread with its own asyncio event loop to avoid
    nesting issues with the sync TRAM executor.

    Config keys:
        servers             (list[str], default ["nats://localhost:4222"])
        subject             (str, required)
        queue_group         (str, default pipeline name)  Set to "" to broadcast to all consumers.
        credentials_file    (str, optional)

    The internal producer→reader bridge is bounded by count and bytes
    (``TRAM_SOURCE_BRIDGE_MAX_COUNT`` / ``TRAM_SOURCE_BRIDGE_MAX_BYTES``).
    Overflow backpressures the NATS event loop cooperatively (the loop stays
    responsive to heartbeats) and never drops a payload (V18-01 §9).
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.servers: list[str] = config.get("servers", ["nats://localhost:4222"])
        self.subject: str = config["subject"]
        _raw_qg = config.get("queue_group")
        # None  → use pipeline name (competing consumers, correct for cluster mode)
        # ""    → broadcast (explicit opt-out of queue group)
        # "foo" → use explicit group name
        self.queue_group: str = _raw_qg if _raw_qg is not None else config.get("_pipeline_name", "")
        self.credentials_file: str | None = config.get("credentials_file")
        self.max_reconnect_attempts: int = int(config.get("max_reconnect_attempts", -1))
        self.reconnect_time_wait: float = float(config.get("reconnect_time_wait", 2.0))
        self._stop_event = threading.Event()
        self._msg_queue: BoundedBridgeQueue = BoundedBridgeQueue(
            max_count=source_bridge_max_count(),
            max_bytes=source_bridge_max_bytes(),
        )

    def stop(self) -> None:
        """Unblock read() and signal the background NATS loop to close."""
        self._stop_event.set()

    def read(self) -> Iterator[tuple[bytes, dict]]:
        try:
            import nats
        except ImportError as exc:
            raise SourceError(
                "NATS source requires nats-py — install with: pip install tram[nats]"
            ) from exc

        loop = asyncio.new_event_loop()
        stop_event = self._stop_event
        msg_queue = self._msg_queue
        servers = self.servers
        subject = self.subject
        queue_group = self.queue_group
        credentials_file = self.credentials_file

        max_reconnect_attempts = self.max_reconnect_attempts
        reconnect_time_wait = self.reconnect_time_wait

        run_error: list[Exception] = []
        done_event = threading.Event()

        async def _run() -> None:
            nc = None
            try:
                kwargs = {"servers": servers}
                if credentials_file:
                    kwargs["credentials"] = credentials_file
                kwargs["max_reconnect_attempts"] = max_reconnect_attempts
                kwargs["reconnect_time_wait"] = reconnect_time_wait
                nc = await nats.connect(**kwargs)

                async def message_handler(msg):
                    await msg_queue.put_cooperative_async(
                        (msg.data, {"nats_subject": msg.subject}),
                        stop_event=stop_event,
                    )

                if queue_group:
                    await nc.subscribe(subject, queue=queue_group, cb=message_handler)
                else:
                    await nc.subscribe(subject, cb=message_handler)
                logger.info("NATS source subscribed", extra={"subject": subject})

                while not stop_event.is_set():
                    await asyncio.sleep(0.1)
            except Exception as exc:
                run_error.append(exc)
            finally:
                if nc is not None:
                    try:
                        await nc.close()
                    except Exception:
                        pass
                done_event.set()
                try:
                    msg_queue.put_nowait(_SENTINEL)
                except queue.Full:
                    pass

        def thread_fn() -> None:
            try:
                loop.run_until_complete(_run())
            except Exception as exc:
                if not run_error:
                    run_error.append(exc)
                done_event.set()
                try:
                    msg_queue.put_nowait(_SENTINEL)
                except queue.Full:
                    pass

        t = threading.Thread(target=thread_fn, name="tram-nats-source", daemon=True)
        t.start()

        try:
            while True:
                try:
                    item = self._msg_queue.get(timeout=0.2)
                except queue.Empty:
                    if done_event.is_set() or self._stop_event.is_set():
                        break
                    continue
                if item is _SENTINEL:
                    break
                payload, meta = item
                yield payload, meta

            if run_error:
                exc = run_error[0]
                if isinstance(exc, SourceError):
                    raise exc
                raise SourceError(f"NATS source error: {exc}") from exc
        finally:
            self._stop_event.set()
            t.join(timeout=5.0)
            if t.is_alive():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except Exception:
                    pass
                t.join(timeout=1.0)
            if not t.is_alive():
                loop.close()
