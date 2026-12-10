"""S3/MinIO sink connector — writes objects to an S3-compatible bucket."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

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


@register_sink("s3")
class S3Sink(BaseSink):
    """Write data to an S3-compatible bucket (AWS S3 or MinIO).

    The object key is generated from a template supporting tokens:
    - ``{pipeline}``        — pipeline name (from meta or config)
    - ``{timestamp}``       — UTC file-open timestamp
    - ``{epoch}`` / ``{epoch_m}`` / ``{epoch_ms}`` — UTC file-open epoch seconds / millis
    - ``{part}`` / ``{index}`` — file part number
    - ``{source_filename}`` — original source filename
    - ``{source_stem}`` / ``{source_suffix}`` — derived from source filename
    - ``{source_path}``     — original source path when available

    Requires the ``boto3`` optional dependency (``pip install tram[s3]``).

    Config keys:
        bucket              (str, required)       S3 bucket name.
        key_template        (str, required)       Object key template.
        endpoint_url        (str, optional)       Override endpoint (for MinIO).
        region_name         (str, default "us-east-1")
        aws_access_key_id   (str, optional)
        aws_secret_access_key (str, optional)
        content_type        (str, default "application/json")
        multipart_threshold_bytes (int, default 104857600)  100 MiB threshold for multipart upload
        multipart_chunksize_bytes (int, default 16777216)   16 MiB part size
        multipart_max_concurrency (int, default 4)          Max concurrent part uploads
    """

    # V18-01 frozen tier table, section 6 / disposition D1: remote_durable —
    # each write() is a complete blocking server-confirmed put_object; objects
    # appear atomically and nothing is buffered. Not replay-safe: re-uploading
    # a source unit duplicates objects.
    delivery_capability = SinkCapability(
        tier=DeliveryTier.REMOTE_DURABLE,
        replay_safe=False,
    )

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self.bucket: str = config["bucket"]
        self.key_template: str = config.get("key_template", "{pipeline}_{timestamp}.bin")
        self.endpoint_url: str | None = config.get("endpoint_url")
        self.region_name: str = config.get("region_name", "us-east-1")
        self.aws_access_key_id: str = config.get("aws_access_key_id", "")
        self.aws_secret_access_key: str = config.get("aws_secret_access_key", "")
        self.content_type: str = config.get("content_type", "application/json")
        self.connect_timeout: float = float(config.get("connect_timeout", 10.0))
        self.read_timeout: float = float(config.get("read_timeout", 60.0))
        self.multipart_threshold_bytes: int = int(
            config.get("multipart_threshold_bytes", 100 * 1024 * 1024)
        )
        self.multipart_chunksize_bytes: int = int(
            config.get("multipart_chunksize_bytes", 16 * 1024 * 1024)
        )
        self.multipart_max_concurrency: int = max(
            1, int(config.get("multipart_max_concurrency", 4))
        )
        if self.multipart_threshold_bytes < 1 or self.multipart_chunksize_bytes < 1:
            raise SinkError(
                "S3 multipart_threshold_bytes and multipart_chunksize_bytes must be >= 1"
            )
        self._client = None
        self._client_lock = threading.Lock()

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                import boto3
            except ImportError as exc:
                raise SinkError(
                    "S3 sink requires boto3 — install with: pip install tram[s3]"
                ) from exc
            kwargs: dict = {
                "region_name": self.region_name,
            }
            if self.endpoint_url:
                kwargs["endpoint_url"] = self.endpoint_url
            if self.aws_access_key_id:
                kwargs["aws_access_key_id"] = self.aws_access_key_id
            if self.aws_secret_access_key:
                kwargs["aws_secret_access_key"] = self.aws_secret_access_key
            try:
                from botocore.config import Config as BotoConfig
                kwargs["config"] = BotoConfig(
                    connect_timeout=self.connect_timeout,
                    read_timeout=self.read_timeout,
                )
            except ImportError:
                pass
            try:
                self._client = boto3.client("s3", **kwargs)
                return self._client
            except Exception as exc:
                raise SinkError(f"S3 client creation failed: {exc}") from exc

    def close(self) -> None:
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()

    def test_connection(self) -> dict:
        import time
        t0 = time.monotonic()
        try:
            import boto3
        except ImportError:
            raise RuntimeError("boto3 not installed — pip install tram[s3]")
        kwargs: dict = {"region_name": self.config.get("region_name", "us-east-1")}
        if self.config.get("endpoint_url"):
            kwargs["endpoint_url"] = self.config["endpoint_url"]
        if self.config.get("aws_access_key_id"):
            kwargs["aws_access_key_id"] = self.config["aws_access_key_id"]
        if self.config.get("aws_secret_access_key"):
            kwargs["aws_secret_access_key"] = self.config["aws_secret_access_key"]
        client = boto3.client("s3", **kwargs)
        bucket = self.config.get("bucket", "")
        if bucket:
            client.head_bucket(Bucket=bucket)
            latency = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "latency_ms": latency, "detail": f"S3 bucket '{bucket}' accessible"}
        client.list_buckets()
        latency = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "latency_ms": latency, "detail": "S3 endpoint reachable"}

    def _render_key(self, meta: dict) -> str:
        return render_filename(
            self.key_template,
            opened_at=utc_now(),
            part_index=1,
            max_index=1,
            meta=meta,
        )

    def _write_multipart(self, client, key: str, data: bytes) -> None:
        """Upload *data* using S3 multipart upload with abort cleanup on failure."""
        try:
            resp = client.create_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                ContentType=self.content_type,
            )
            upload_id = resp["UploadId"]
        except Exception as exc:
            raise SinkError(
                f"S3 multipart upload failed for s3://{self.bucket}/{key}: {exc}"
            ) from exc
        chunk_size = self.multipart_chunksize_bytes
        view = memoryview(data)
        part_ranges = [
            (part_num, start, min(start + chunk_size, len(data)))
            for part_num, start in enumerate(range(0, len(data), chunk_size), start=1)
        ]

        def _upload_one(part_spec: tuple[int, int, int]) -> dict:
            part_num, start, end = part_spec
            part_resp = client.upload_part(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                PartNumber=part_num,
                Body=bytes(view[start:end]),
            )
            return {"PartNumber": part_num, "ETag": part_resp["ETag"]}

        try:
            if self.multipart_max_concurrency > 1 and len(part_ranges) > 1:
                workers = min(self.multipart_max_concurrency, len(part_ranges))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    parts = list(pool.map(_upload_one, part_ranges))
            else:
                parts = [_upload_one(spec) for spec in part_ranges]
            parts.sort(key=lambda p: p["PartNumber"])
            client.complete_multipart_upload(
                Bucket=self.bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
        except Exception as exc:
            try:
                client.abort_multipart_upload(
                    Bucket=self.bucket,
                    Key=key,
                    UploadId=upload_id,
                )
            except Exception as abort_exc:
                logger.warning(
                    "S3 abort_multipart_upload failed",
                    extra={"bucket": self.bucket, "key": key, "upload_id": upload_id, "error": str(abort_exc)},
                )
            raise SinkError(
                f"S3 multipart upload failed for s3://{self.bucket}/{key}: {exc}"
            ) from exc

    def write(self, data: bytes, meta: dict) -> None:
        client = self._get_client()
        key = self._render_key(meta)

        if len(data) > self.multipart_threshold_bytes:
            self._write_multipart(client, key, data)
        else:
            try:
                client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=data,
                    ContentType=self.content_type,
                )
            except Exception as exc:
                raise SinkError(f"S3 put_object failed for s3://{self.bucket}/{key}: {exc}") from exc

        logger.info(
            "Wrote object to S3",
            extra={
                "bucket": self.bucket,
                "key": key,
                "bytes": len(data),
            },
        )

    def commit(self, *, deadline: float | None = None) -> SinkCommitReceipt:
        """Delivery flush/commit barrier (V18-01 section 6).

        Each ``write()`` is a complete blocking server-confirmed
        ``put_object`` and nothing is buffered, so the barrier trivially
        confirms the per-write confirmed-PUT contract at ``remote_durable``.
        """
        return SinkCommitReceipt(
            sink_key="s3",
            tier=DeliveryTier.REMOTE_DURABLE,
            confirmed=True,
            notes="per-write put_object server-confirmed; nothing buffered",
        )
