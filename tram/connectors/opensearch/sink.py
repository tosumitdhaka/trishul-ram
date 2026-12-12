"""OpenSearch sink connector — bulk-indexes records into OpenSearch/Elasticsearch."""

from __future__ import annotations

import email.utils
import json
import logging
import math
import random
import threading
import time
from datetime import UTC, datetime

try:
    import orjson
except ImportError:  # pragma: no cover
    orjson = None  # type: ignore[assignment]

from tram.core.exceptions import SinkError
from tram.interfaces.base_sink import BaseSink
from tram.registry.registry import register_sink

logger = logging.getLogger(__name__)


def _loads_json(data: bytes):
    if orjson is not None:
        return orjson.loads(data)
    return json.loads(data)


def _dumps_json_bytes(obj: object) -> bytes:
    if orjson is not None:
        try:
            return orjson.dumps(obj, default=str)
        except TypeError:
            pass
    return json.dumps(obj, default=str).encode("utf-8")


def _parse_retry_after(value: object) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date)."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        return max(0.0, val) if math.isfinite(val) else None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return max(0.0, val) if math.isfinite(val) else None
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return max(0.0, (dt - datetime.now(UTC)).total_seconds())


def _extract_status_and_retry_after(exc: Exception) -> tuple[int | None, float | None]:
    """Extract HTTP status code and Retry-After seconds from an OpenSearch/ES exception."""
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    if isinstance(status, str) and status.isdigit():
        status = int(status)

    headers = getattr(exc, "headers", None)
    if headers is None:
        meta = getattr(exc, "meta", None)
        headers = getattr(meta, "headers", None) if meta is not None else None
    if headers is None:
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None

    retry_after: float | None = None
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                retry_after = _parse_retry_after(v)
                break
    elif headers is not None and hasattr(headers, "get"):
        for key in ("Retry-After", "retry-after", "RETRY-AFTER"):
            val = headers.get(key)
            if val is not None:
                retry_after = _parse_retry_after(val)
                break

    if status is None:
        msg = str(exc).lower()
        if "429" in msg or "too_many_requests" in msg or "es_rejected_execution_exception" in msg:
            status = 429

    return (int(status) if isinstance(status, int) else None), retry_after


def _is_429_item_error(action_result: dict) -> bool:
    """Return True if a bulk response item represents a 429 / queue rejection."""
    status = action_result.get("status")
    if status == 429:
        return True
    err = action_result.get("error")
    if isinstance(err, dict):
        err_type = str(err.get("type", "")).lower()
        if err_type in ("es_rejected_execution_exception", "too_many_requests"):
            return True
    return False


@register_sink("opensearch")
class OpenSearchSink(BaseSink):
    """Bulk-index a batch of records into OpenSearch (or Elasticsearch).

    Requires ``opensearch-py`` (``pip install opensearch-py``).
    Also compatible with Elasticsearch 7/8 via ``elasticsearch`` client.

    Config keys:
        hosts            (list[str], required)   OpenSearch host URLs.
        index            (str, required)          Target index name. Supports
                                                  strftime tokens: e.g. "pm-%Y.%m.%d"
        id_field         (str, optional)          Record field to use as document _id.
                                                  Auto-generated if omitted.
        pipeline         (str, optional)          Ingest pipeline name.
        username         (str, optional)          HTTP basic auth username.
        password         (str, optional)          HTTP basic auth password.
        verify_ssl       (bool, default True)      Verify SSL certificates.
        use_ssl          (bool, default False)     Use HTTPS.
        timeout          (int, default 30)         Request timeout.
        chunk_size       (int, default 500)        Records per bulk request.
        refresh          (str, default "false")    "true" | "false" | "wait_for"
        max_429_retries  (int, optional)          Max retries on HTTP 429 / bulk 429
                                                  (default: max(retry_count, 3)).
        max_backoff_seconds (float, default 60.0) Upper bound for backoff sleep.
    """

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        hosts = config["hosts"]
        self.hosts: list[str] = hosts if isinstance(hosts, list) else [hosts]
        self.index_template: str = config["index"]
        self.id_field: str | None = config.get("id_field")
        self.pipeline: str | None = config.get("pipeline")
        self.username: str | None = config.get("username")
        self.password: str | None = config.get("password")
        self.verify_ssl: bool = bool(config.get("verify_ssl", True))
        self.use_ssl: bool = bool(config.get("use_ssl", False))
        self.timeout: int = int(config.get("timeout", 30))
        self.chunk_size: int = int(config.get("chunk_size", 500))
        self.refresh: str = config.get("refresh", "false")
        self.retry_count: int = max(0, int(config.get("retry_count", 0)))
        self.retry_delay_seconds: float = max(0.0, float(config.get("retry_delay_seconds", 1.0)))
        raw_429 = config.get("max_429_retries")
        self.max_429_retries: int = (
            max(0, int(raw_429)) if raw_429 is not None else max(self.retry_count, 3)
        )
        self.max_backoff_seconds: float = max(0.0, float(config.get("max_backoff_seconds", 60.0)))
        self._client = None
        self._client_lock = threading.Lock()

    def _compute_backoff(self, attempt: int, retry_after: float | None = None) -> float:
        """Compute jittered exponential backoff bounded by max_backoff_seconds, honoring Retry-After."""
        base = self.retry_delay_seconds * (2 ** attempt)
        jittered = base * random.uniform(0.5, 1.0)
        delay = max(retry_after, jittered) if retry_after is not None else jittered
        delay = min(self.max_backoff_seconds, delay)
        return max(0.0, delay)

    def _get_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is not None:
                return self._client
            try:
                from opensearchpy import OpenSearch
            except ImportError as exc:
                raise SinkError(
                    "OpenSearch sink requires opensearch-py: pip install opensearch-py"
                ) from exc

            kwargs: dict = dict(
                hosts=self.hosts,
                use_ssl=self.use_ssl,
                verify_certs=self.verify_ssl,
                timeout=self.timeout,
            )
            if self.username:
                kwargs["http_auth"] = (self.username, self.password or "")

            self._client = OpenSearch(**kwargs)
            return self._client

    def test_connection(self) -> dict:
        import ssl
        import urllib.request

        class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        t0 = time.monotonic()
        hosts = self.config.get("hosts") or ["http://localhost:9200"]
        host = (hosts[0] if isinstance(hosts, list) else hosts).rstrip("/")
        req = urllib.request.Request(host + "/")
        username = self.config.get("username", "")
        password = self.config.get("password", "")
        if username:
            import base64
            creds = base64.b64encode(f"{username}:{password}".encode()).decode()
            req.add_header("Authorization", f"Basic {creds}")

        verify_ssl = bool(self.config.get("verify_ssl", True))
        handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
        if not verify_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)

        with opener.open(req, timeout=8) as resp:
            info = _loads_json(resp.read())
            latency = int((time.monotonic() - t0) * 1000)
            name = info.get("name", "?")
            version = info.get("version", {}).get("number", "?")
            return {"ok": True, "latency_ms": latency,
                    "detail": f"OpenSearch node={name} version={version}"}

    def _current_index(self) -> str:
        return datetime.now(UTC).strftime(self.index_template)

    def _build_bulk_body(self, records: list[dict], index: str) -> bytes:
        parts: list[bytes] = []
        id_field = self.id_field
        pipeline = self.pipeline
        for record in records:
            meta_entry: dict = {"_index": index}
            if id_field and id_field in record:
                meta_entry["_id"] = str(record[id_field])
            if pipeline:
                meta_entry["pipeline"] = pipeline
            parts.append(_dumps_json_bytes({"index": meta_entry}))
            parts.append(_dumps_json_bytes(record))
        return b"\n".join(parts) + b"\n"

    def _send_bulk_with_429_retry(
        self, client, records: list[dict], index: str
    ) -> tuple[int, int]:
        """Send a chunk with Retry-After / jittered exponential backoff on 429s."""
        pending = records
        total_ok = 0
        total_err = 0

        for attempt in range(self.max_429_retries + 1):
            bulk_body = self._build_bulk_body(pending, index)
            try:
                resp = client.bulk(body=bulk_body, refresh=self.refresh)
            except Exception as exc:
                status, retry_after = _extract_status_and_retry_after(exc)
                if status == 429 and attempt < self.max_429_retries:
                    delay = self._compute_backoff(attempt, retry_after)
                    logger.warning(
                        "OpenSearch 429 Too Many Requests — backing off",
                        extra={
                            "index": index,
                            "attempt": attempt + 1,
                            "max_retries": self.max_429_retries,
                            "delay_seconds": round(delay, 3),
                            "retry_after": retry_after,
                        },
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise SinkError(f"OpenSearch bulk request failed: {exc}") from exc

            if not resp.get("errors"):
                total_ok += len(pending)
                return total_ok, total_err

            retry_429: list[dict] = []
            items = resp.get("items", [])
            for idx, item in enumerate(items):
                action_result = (
                    item.get("index")
                    or item.get("create")
                    or item.get("update")
                    or item.get("delete")
                    or {}
                )
                if action_result.get("error"):
                    if _is_429_item_error(action_result) and idx < len(pending):
                        retry_429.append(pending[idx])
                    else:
                        total_err += 1
                        logger.warning(
                            "OpenSearch index error",
                            extra={
                                "index": index,
                                "error": action_result["error"],
                            },
                        )
                else:
                    total_ok += 1

            if not retry_429:
                return total_ok, total_err

            if attempt >= self.max_429_retries:
                total_err += len(retry_429)
                logger.warning(
                    "OpenSearch bulk 429 retries exhausted",
                    extra={"index": index, "rejected": len(retry_429)},
                )
                return total_ok, total_err

            delay = self._compute_backoff(attempt)
            logger.warning(
                "OpenSearch bulk partial 429 rejection — backing off",
                extra={
                    "index": index,
                    "rejected": len(retry_429),
                    "attempt": attempt + 1,
                    "delay_seconds": round(delay, 3),
                },
            )
            if delay > 0:
                time.sleep(delay)
            pending = retry_429

        return total_ok, total_err

    def write(self, data: bytes, meta: dict) -> None:
        try:
            records: list[dict] = _loads_json(data)
        except Exception as exc:
            raise SinkError(f"OpenSearch sink: failed to parse input as JSON: {exc}") from exc

        if not records:
            return

        client = self._get_client()
        index = self._current_index()
        total_ok = 0
        total_err = 0

        for i in range(0, len(records), self.chunk_size):
            chunk = records[i : i + self.chunk_size]
            ok_count, err_count = self._send_bulk_with_429_retry(client, chunk, index)
            total_ok += ok_count
            total_err += err_count

        logger.info(
            "OpenSearch bulk write complete",
            extra={
                "index": index,
                "ok": total_ok,
                "errors": total_err,
                "total": len(records),
            },
        )

        if total_err > 0:
            raise SinkError(
                f"OpenSearch: {total_err} of {len(records)} documents failed to index ({total_ok} ok)"
            )

    def close(self) -> None:
        """Close the cached OpenSearch client cleanly. Idempotent."""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
