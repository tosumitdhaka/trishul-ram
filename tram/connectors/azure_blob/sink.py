"""Azure Blob Storage sink connector."""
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

@register_sink("azure_blob")
class AzureBlobSink(BaseSink):
    """Write data to an Azure Blob Storage container.

    Config keys:
        connection_string   (str, optional)
        account_name        (str, optional)
        account_key         (str, optional)
        container           (str, required)
        blob_template       (str, default "{pipeline}_{timestamp}.bin")
        content_type        (str, default "application/json")
        overwrite           (bool, default True)
    """
    # V18-01 frozen tier table, section 6 / disposition D1: remote_durable —
    # each write() is a complete blocking server-confirmed upload_blob whose
    # block-list commit completes server-side; blobs appear atomically and
    # nothing is buffered. Not replay-safe: re-uploading a source unit
    # duplicates blobs (or overwrites them when overwrite=True).
    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.connection_string: str | None = config.get("connection_string")
        self.account_name: str | None = config.get("account_name")
        self.account_key: str | None = config.get("account_key")
        self.container: str = config["container"]
        self.blob_template: str = config.get("blob_template", "{pipeline}_{timestamp}.bin")
        self.content_type: str = config.get("content_type", "application/json")
        self.overwrite: bool = bool(config.get("overwrite", True))
        self._service_client = None
        self._client_lock = threading.Lock()

    def test_connection(self) -> dict:
        import time
        t0 = time.monotonic()
        try:
            from azure.storage.blob import BlobServiceClient
        except ImportError:
            raise RuntimeError("azure-storage-blob not installed — pip install tram[azure]")
        conn_str = self.config.get("connection_string")
        account_name = self.config.get("account_name")
        account_key = self.config.get("account_key")
        if conn_str:
            client = BlobServiceClient.from_connection_string(conn_str)
        elif account_name and account_key:
            account_url = f"https://{account_name}.blob.core.windows.net"
            client = BlobServiceClient(account_url=account_url, credential=account_key)
        else:
            raise RuntimeError("Requires connection_string or account_name+account_key")
        client.get_account_information()
        latency = int((time.monotonic() - t0) * 1000)
        container = self.config.get("container", "")
        return {"ok": True, "latency_ms": latency, "detail": f"Azure Blob account reachable, container '{container}'"}

    def _get_service_client(self):
        if self._service_client is not None:
            return self._service_client
        with self._client_lock:
            if self._service_client is not None:
                return self._service_client
            try:
                from azure.storage.blob import BlobServiceClient
            except ImportError as exc:
                raise SinkError(
                    "Azure Blob sink requires azure-storage-blob — install with: pip install tram[azure]"
                ) from exc
            try:
                if self.connection_string:
                    self._service_client = BlobServiceClient.from_connection_string(self.connection_string)
                elif self.account_name and self.account_key:
                    account_url = f"https://{self.account_name}.blob.core.windows.net"
                    self._service_client = BlobServiceClient(
                        account_url=account_url, credential=self.account_key
                    )
                else:
                    raise SinkError(
                        "Azure Blob sink requires connection_string or account_name+account_key"
                    )
                return self._service_client
            except SinkError:
                raise
            except Exception as exc:
                raise SinkError(f"Azure Blob service client creation failed: {exc}") from exc

    def close(self) -> None:
        with self._client_lock:
            client = self._service_client
            self._service_client = None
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
        service_client = self._get_service_client()
        blob_name = self._render_blob_name(meta)
        try:
            blob_client = service_client.get_blob_client(container=self.container, blob=blob_name)
            blob_client.upload_blob(data, overwrite=self.overwrite, content_settings=None)
        except Exception as exc:
            raise SinkError(f"Azure Blob upload failed for {self.container}/{blob_name}: {exc}") from exc
        logger.info("Wrote blob to Azure", extra={"container": self.container, "blob": blob_name, "bytes": len(data)})

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Delivery flush/commit barrier (V18-01 section 6).

        Each ``write()`` is a complete blocking server-confirmed
        ``upload_blob`` whose block-list commit completes before the call
        returns, and nothing is buffered, so the barrier trivially confirms
        the per-write confirmed-upload contract at ``remote_durable``.
        """
        return SinkCommitReceipt(
            sink_key="azure_blob",
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes="per-write upload_blob block-list commit; nothing buffered",
        )
