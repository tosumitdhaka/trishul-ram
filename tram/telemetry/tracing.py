"""OpenTelemetry tracing initialisation and helpers for TRAM.

No-op if ``opentelemetry-sdk`` is not installed.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

_tracer = None
_provider = None


def init_tracing(service_name: str, otlp_endpoint: str) -> None:
    """Configure the OTel SDK with an OTLP gRPC exporter.

    Args:
        service_name: Service name reported to the collector (e.g. "tram").
        otlp_endpoint: OTLP gRPC endpoint, e.g. "http://jaeger:4317".
    """
    global _tracer, _provider
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({"service.name": service_name})
        provider = TracerProvider(resource=resource)
        kwargs: dict[str, Any] = {"endpoint": otlp_endpoint}
        if otlp_endpoint.startswith("http://"):
            try:
                sig = inspect.signature(OTLPSpanExporter)
                if "insecure" in sig.parameters:
                    kwargs["insecure"] = True
            except (TypeError, ValueError):
                pass
        exporter = OTLPSpanExporter(**kwargs)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _provider = provider
        _tracer = trace.get_tracer(service_name)
        logger.info(
            "OTel tracing initialised",
            extra={"service": service_name, "endpoint": otlp_endpoint},
        )
    except ImportError:
        logger.warning(
            "opentelemetry-sdk not installed — tracing disabled. "
            "Install with: pip install tram[otel]"
        )
        _provider = None
        _tracer = _NoOpTracer()
    except Exception as exc:
        logger.warning("OTel init failed: %s — tracing disabled", exc)
        _provider = None
        _tracer = _NoOpTracer()


def get_tracer():
    """Return the configured tracer (or a no-op tracer if OTel not available)."""
    global _tracer
    if _tracer is None:
        try:
            from opentelemetry import trace

            _tracer = trace.get_tracer("tram")
        except ImportError:
            _tracer = _NoOpTracer()
    return _tracer


def force_flush(timeout_millis: int = 5000) -> bool:
    """Flush pending spans on the active TracerProvider, if any."""
    if _provider is None:
        return True
    fn = getattr(_provider, "force_flush", None)
    if callable(fn):
        try:
            return bool(fn(timeout_millis=timeout_millis))
        except TypeError:
            return bool(fn())
        except Exception as exc:
            logger.warning("OTel force_flush failed: %s", exc)
            return False
    return True


def shutdown_tracing(timeout_millis: int = 5000) -> None:
    """Flush and shut down the active TracerProvider."""
    global _tracer, _provider
    if _provider is not None:
        force_flush(timeout_millis=timeout_millis)
        fn = getattr(_provider, "shutdown", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:
                logger.warning("OTel shutdown failed: %s", exc)
    _provider = None
    _tracer = None


def inject_traceparent(carrier: dict[str, str] | None = None) -> dict[str, str]:
    """Inject W3C traceparent/tracestate headers from the active context into *carrier*."""
    target: dict[str, str] = {} if carrier is None else carrier
    try:
        from opentelemetry.propagate import inject

        inject(target)
    except ImportError:
        pass
    except Exception as exc:
        logger.debug("OTel traceparent inject skipped: %s", exc)
    return target


def extract_traceparent(carrier: dict[str, str]) -> Any:
    """Extract W3C traceparent/tracestate context from *carrier* (None if unavailable)."""
    try:
        from opentelemetry.propagate import extract

        return extract(carrier)
    except ImportError:
        return None
    except Exception as exc:
        logger.debug("OTel traceparent extract skipped: %s", exc)
        return None


class _NoOpSpan:
    """Minimal no-op span context manager."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def set_attribute(self, key: str, value) -> None:
        pass

    def set_status(self, status) -> None:
        pass

    def record_exception(self, exc) -> None:
        pass


class _NoOpTracer:
    """Minimal no-op tracer returned when OTel is unavailable."""

    def start_as_current_span(self, name: str, **kwargs):
        return _NoOpSpan()

    def start_span(self, name: str, **kwargs):
        return _NoOpSpan()
