"""Connector connectivity test endpoint."""

from __future__ import annotations

import socket
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from tram.api.routers._net_checks import forbidden_target_reason, resolve_target_ips

router = APIRouter()

_TIMEOUT_S = 10


@router.post("/api/connectors/test")
async def test_connector(request: Request) -> dict:
    """Test connectivity for a single connector type + config.

    Returns HTTP 200 with an ``ok`` field indicating pass/fail.
    Targets that resolve to the daemon's own network position (loopback,
    private, or link-local ranges) are rejected with 400 — the endpoint must
    not act as a local-network port oracle (GH #44).
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    conn_type = body.get("type", "")
    config = body.get("config", {})
    if not isinstance(conn_type, str) or not isinstance(config, dict):
        raise HTTPException(
            status_code=400,
            detail="'type' must be a string and 'config' must be an object",
        )
    _reject_forbidden_target(conn_type, config)
    return await run_in_threadpool(_do_test, conn_type, config)


@router.post("/api/connectors/test-pipeline")
async def test_pipeline_connectors(request: Request) -> dict:
    """Parse pipeline YAML and test all connectors (source + sinks) in parallel.

    Accepts raw YAML text or JSON {yaml_text: ...}.
    """
    content_type = request.headers.get("content-type", "")
    if "yaml" in content_type or "text" in content_type or "plain" in content_type:
        raw_body = await request.body()
        try:
            yaml_text = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="Request body must be valid UTF-8") from exc
    else:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        yaml_text = body.get("yaml_text", "")
        if not isinstance(yaml_text, str):
            raise HTTPException(status_code=400, detail="'yaml_text' must be a string")

    if not yaml_text:
        return {"source": None, "sinks": [], "error": "no YAML provided"}

    try:
        from tram.pipeline.loader import load_pipeline_from_yaml
        config = load_pipeline_from_yaml(yaml_text)
    except Exception as exc:
        return {"source": None, "sinks": [], "error": f"YAML parse error: {exc}"}

    source_type = config.source.type
    source_cfg = config.source.model_dump(exclude_none=True)

    sink_entries = []
    for s in (config.sinks or []):
        sink_cfg = s.model_dump(exclude_none=True)
        sink_entries.append((s.type, sink_cfg))

    return await run_in_threadpool(
        _test_pipeline_sync, source_type, source_cfg, sink_entries
    )


def _test_pipeline_sync(
    source_type: str,
    source_cfg: dict,
    sink_entries: list[tuple[str, dict]],
) -> dict:
    ex = ThreadPoolExecutor(max_workers=max(1, 1 + len(sink_entries)))
    try:
        src_future = ex.submit(_do_test, source_type, source_cfg)
        sink_futures = [ex.submit(_do_test, t, c) for t, c in sink_entries]

        source_result = {"type": source_type, **_safe_get(src_future)}
        sink_results = [
            {"type": sink_entries[i][0], **_safe_get(f)}
            for i, f in enumerate(sink_futures)
        ]
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    return {"source": source_result, "sinks": sink_results}


# ── Internal helpers ──────────────────────────────────────────────────────────


def _reject_forbidden_target(conn_type: str, config: dict) -> None:
    """Raise 400 when the connector config points at a forbidden target.

    Runs before the plugin test or TCP probe so neither can be used as a
    local-network port oracle (GH #44).  Every entry of the multi-host fields
    (``brokers``/``hosts``/``servers``/``targets``) and URL fields is inspected
    — a single private entry in an otherwise-public list still gets rejected (F2).
    """
    for host in _iter_target_hosts(conn_type, config):
        reason = forbidden_target_reason(host)
        if reason:
            raise HTTPException(status_code=400, detail=f"Target host rejected: {reason}")


def _extract_hosts_from_url_or_conn_str(raw: str):
    """Yield hostnames from a URL or semicolon-delimited connection string."""
    if not isinstance(raw, str) or not raw.strip():
        return
    # Handle Azure-style semicolon-delimited connection strings (e.g. BlobEndpoint=https://...)
    parts = raw.split(";") if ";" in raw and "://" in raw else [raw]
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if "=" in part and "://" in part and part.index("=") < part.index("://"):
            part = part.split("=", 1)[1].strip()
        if "://" in part:
            try:
                parsed = urlparse(part)
                if parsed.hostname:
                    yield parsed.hostname
            except Exception:
                pass


def _iter_target_hosts(conn_type: str, config: dict):
    """Yield every candidate host from a connector config.

    Includes the scalar ``host``, EVERY entry of ``brokers``/``hosts``/
    ``servers``/``targets`` (not just the first — F2), and the hostname of
    ``url``/``base_url``/``endpoint_url``/``connection_url``/``connection_string``.
    """
    if not isinstance(config, dict):
        return
    host = config.get("host")
    if isinstance(host, str) and host:
        yield host
    for field, strip_schemes in (
        ("brokers", ()),
        ("hosts", ("https://", "http://")),
        ("servers", ("nats://", "tcp://")),
    ):
        entries = config.get(field) or []
        if not isinstance(entries, list):
            entries = [entries]
        for entry in entries:
            if isinstance(entry, str) and entry:
                yield _entry_host(entry, strip_schemes)
    # Multi-target lists (e.g. snmp_poll targets: list[dict] or list[str])
    targets = config.get("targets") or []
    if not isinstance(targets, list):
        targets = [targets]
    for target in targets:
        if isinstance(target, str) and target:
            if "://" in target:
                yield from _extract_hosts_from_url_or_conn_str(target)
            else:
                yield _entry_host(target, ())
        elif isinstance(target, dict):
            yield from _iter_target_hosts(conn_type, target)
    for url_field in ("url", "base_url", "endpoint_url", "connection_url", "connection_string"):
        val = config.get(url_field)
        if isinstance(val, str) and val:
            yield from _extract_hosts_from_url_or_conn_str(val)


def _entry_host(entry: str, strip_schemes: tuple[str, ...]) -> str:
    """Normalize one list entry into its hostname (F2 helper)."""
    h = entry.strip()
    if "://" in h:
        try:
            parsed = urlparse(h)
            if parsed.hostname:
                return parsed.hostname
        except Exception:
            pass
    for scheme in strip_schemes:
        h = h.replace(scheme, "")
    # Preserve bracketed IPv6 literals like [::1]:9092
    if h.startswith("["):
        end = h.find("]")
        if end != -1:
            return h[1:end]
    return h.split(":")[0].split("/")[0]


def _safe_get(future) -> dict:
    try:
        return future.result(timeout=_TIMEOUT_S + 1)
    except FuturesTimeout:
        return {"ok": False, "latency_ms": None, "error": f"Timeout after {_TIMEOUT_S}s"}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "error": str(exc)}


def _do_test(conn_type: str, config: dict) -> dict:
    """Run the appropriate test for a connector type, with timeout."""
    # Ensure plugins are registered
    try:
        import tram.connectors  # noqa: F401
    except Exception:
        pass

    # The plugin test and the TCP probe below both connect out; refuse targets
    # that resolve to the daemon's own network position (GH #44).  All list
    # entries are checked — a private entry anywhere in the config is refused
    # (F2).
    for host in _iter_target_hosts(conn_type, config):
        reason = forbidden_target_reason(host)
        if reason:
            return {"ok": False, "latency_ms": None, "error": f"Target host rejected: {reason}"}

    from tram.registry.registry import _sinks, _sources

    plugin_cls = _sources.get(conn_type) or _sinks.get(conn_type)

    if plugin_cls and hasattr(plugin_cls, "test_connection"):
        instance = plugin_cls.__new__(plugin_cls)
        instance.config = config
        ex = ThreadPoolExecutor(max_workers=1)
        try:
            future = ex.submit(instance.test_connection)
            try:
                return future.result(timeout=_TIMEOUT_S)
            except FuturesTimeout:
                return {"ok": False, "latency_ms": None, "error": f"Timeout after {_TIMEOUT_S}s"}
            except NotImplementedError:
                pass  # fall through to TCP probe
            except Exception as exc:
                return {"ok": False, "latency_ms": None, "error": str(exc)}
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    # Generic TCP probe
    host = _extract_host(conn_type, config)
    port = _extract_port(conn_type, config)
    if host and port:
        return _tcp_probe(host, port)

    return {"ok": True, "latency_ms": None, "detail": f"No test available for '{conn_type}'"}


def _extract_host(conn_type: str, config: dict) -> str:
    if config.get("host"):
        return config["host"]
    brokers = config.get("brokers") or []
    if brokers:
        return (brokers[0] if isinstance(brokers, list) else brokers).split(":")[0]
    hosts = config.get("hosts") or []
    if hosts:
        h = (hosts[0] if isinstance(hosts, list) else hosts)
        return h.replace("https://", "").replace("http://", "").split(":")[0].split("/")[0]
    servers = config.get("servers") or []
    if servers:
        s = (servers[0] if isinstance(servers, list) else servers)
        return s.replace("nats://", "").replace("tcp://", "").split(":")[0]
    # URL-based connectors (amqp, websocket, ves, rest)
    url = config.get("url") or config.get("base_url") or ""
    if url:
        try:
            parsed = urlparse(url)
            return parsed.hostname or ""
        except Exception:
            pass
    return ""


def _extract_port(conn_type: str, config: dict) -> int:
    if config.get("port"):
        try:
            return int(config["port"])
        except (ValueError, TypeError):
            pass
    brokers = config.get("brokers") or []
    if brokers:
        b = (brokers[0] if isinstance(brokers, list) else brokers)
        parts = b.split(":")
        if len(parts) > 1:
            try:
                return int(parts[-1])
            except ValueError:
                pass
    servers = config.get("servers") or []
    if servers:
        s = (servers[0] if isinstance(servers, list) else servers)
        parts = s.replace("nats://", "").replace("tcp://", "").split(":")
        if len(parts) > 1:
            try:
                return int(parts[-1])
            except ValueError:
                pass
    # URL-based connectors
    url = config.get("url") or config.get("base_url") or ""
    if url:
        try:
            parsed = urlparse(url)
            if parsed.port:
                return parsed.port
        except Exception:
            pass
    defaults = {
        "kafka": 9092, "mqtt": 1883, "nats": 4222, "amqp": 5672,
        "redis": 6379, "influxdb": 8086, "opensearch": 9200,
        "elasticsearch": 9200, "clickhouse": 9000,
        "websocket": 80, "ves": 443, "sftp": 22, "ftp": 21,
        "snmp_poll": 161, "gnmi": 57400,
    }
    return defaults.get(conn_type, 0)


def _tcp_probe(host: str, port: int) -> dict:
    t0 = time.monotonic()
    ips, reason = resolve_target_ips(host)
    if reason:
        return {"ok": False, "latency_ms": None, "error": f"Target host rejected: {reason}"}
    connect_host = ips[0] if ips else host
    try:
        with socket.create_connection((connect_host, port), timeout=_TIMEOUT_S):
            latency = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "latency_ms": latency, "detail": f"TCP {host}:{port} OK"}
    except Exception as exc:
        return {"ok": False, "latency_ms": None, "error": f"TCP {host}:{port} failed: {exc}"}
