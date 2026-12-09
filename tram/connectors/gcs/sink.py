"""GCS sink connector — writes blobs to a Google Cloud Storage bucket."""
from __future__ import annotations

import logging
import threading

from tram.connectors.file_sink_common import render_filename, utc_now
from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import (
    BaseSink,
    DeliveryTier,
    SinkCapability,
    SinkCommitReceipt,
)
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)

@register_sink("gcs")
class GcsSink(BaseSink):
    """Write data to a Google Cloud Storage bucket.

    Config keys:
        bucket                  (str, required)
        blob_template           (str, default "{pipeline}_{timestamp}.bin")
        service_account_json    (str, optional)
        content_type            (str, default "application/json")
    """
    # V18-01 frozen tier table, section 6 / disposition D1: remote_durable —
    # each write() is a complete blocking server-confirmed upload_from_string;
    # blobs appear atomically and nothing is buffered. Not replay-safe:
    # re-uploading a source unit duplicates blobs.
    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.bucket: str = config["bucket"]
        self.blob_template: str = config.get("blob_template", "{pipeline}_{timestamp}.bin")
        self.service_account_json: str | None = config.get("service_account_json")
        self.content_type: str = config.get("content_type", "application/json")
        self._client = None
        self._client_lock = threading.Lock()

    def test_connection(self) -> dict:
        import time
        t0 = time.monotonic()
        try:
            from google.cloud import storage
        except ImportError:
            raise RuntimeError("google-cloud-storage not installed — pip install tram[gcs]")
        sa = self.config.get("service_account_json")
        try:
            client = storage.Client.from_service_account_json(sa) if sa else storage.Client()
        except Exception as exc:
            raise RuntimeError(f"GCS client creation failed: {exc}")
        bucket = self.config.get("bucket", "")
        client.get_bucket(bucket)
        latency = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "latency_ms": latency, "detail": f"GCS bucket '{bucket}' accessible"}

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                from google.cloud import storage
            except ImportError as exc:
                raise SinkError(
                    "GCS sink requires google-cloud-storage — install with: pip install tram[gcs]"
                ) from exc
            try:
                if self.service_account_json:
                    self._client = storage.Client.from_service_account_json(self.service_account_json)
                else:
                    self._client = storage.Client()
                return self._client
            except Exception as exc:
                raise SinkError(f"GCS client creation failed: {exc}") from exc

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

    def _render_blob_name(self, meta: dict) -> str:
        return render_filename(
            self.blob_template,
            opened_at=utc_now(),
            part_index=1,
            max_index=1,
            meta=meta,
        )

    def write(self, data: bytes, meta: dict) -> None:
        client = self._get_client()
        blob_name = self._render_blob_name(meta)
        try:
            bucket = client.bucket(self.bucket)
            blob = bucket.blob(blob_name)
            blob.upload_from_string(data, content_type=self.content_type)
        except Exception as exc:
            raise SinkError(f"GCS upload failed for gs://{self.bucket}/{blob_name}: {exc}") from exc
        logger.info("Wrote blob to GCS", extra={"bucket": self.bucket, "blob": blob_name, "bytes": len(data)})

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Delivery flush/commit barrier (V18-01 section 6).

        Each ``write()`` is a complete blocking server-confirmed
        ``upload_from_string`` and nothing is buffered, so the barrier trivially
        confirms the per-write confirmed-upload contract at ``remote_durable``.
        """
        return SinkCommitReceipt(
            sink_key="gcs",
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes="per-write upload_from_string server-confirmed; nothing buffered",
        )
