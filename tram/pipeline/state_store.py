"""Transform state stores — durable per-pipeline state blobs for stateful transforms.

State placement decision (design F.1 §3.2): a per-pipeline JSON blob in the
manager's ``transform_state`` table, reached either directly through ``TramDB``
(standalone mode, ``DbTransformStateStore``) or via two internal-API calls per
run (worker mode, ``HttpTransformStateStore``). A worker run cannot exist
without a manager dispatch, so the HTTP GET/PUT rides the same availability
envelope as dispatch itself.

Both implementations are best-effort: a load failure degrades to first-sight
(no state) and a save failure is logged and swallowed — cumulative counters
make a lost state update self-healing (the next delta spans a longer interval
correctly), so no transactional protocol is needed (design §3.2c).
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Protocol

import httpx
import orjson

logger = logging.getLogger(__name__)

_STATE_TIMEOUT = 10.0


def _dumps_json_bytes(obj: object) -> bytes:
    """Serialize *obj* to UTF-8 JSON bytes using orjson with stdlib fallback."""
    try:
        return orjson.dumps(obj)
    except TypeError:
        return json.dumps(obj).encode("utf-8")


@dataclass
class TransformState:
    """A pipeline's persisted transform-state blob plus its config fingerprint.

    ``revision``/``generation`` are the frozen §7 CAS identity of the stored
    row: the checkpoint CAS advances ``revision`` (and fences writers on it),
    so a run hydrating state must adopt the stored revision as its base
    rather than assuming 0. ``generation`` is NULL for M5 legacy rows.
    """

    state: dict
    config_sha256: str = ""
    revision: int = 0
    generation: int | None = None


class TransformStateStore(Protocol):
    """Interface for loading/saving a pipeline's transform-state blob."""

    def get(self, pipeline_name: str) -> TransformState | None:
        """Return the pipeline's saved state, or None when absent/unavailable."""
        ...

    def put(
        self,
        pipeline_name: str,
        state: dict,
        config_sha256: str = "",
        run_id: str = "",
    ) -> None:
        """Persist the pipeline's state blob (best-effort; failures logged)."""
        ...


class DbTransformStateStore:
    """Standalone-mode store backed by the manager's ``TramDB`` handle."""

    def __init__(self, db) -> None:
        self._db = db

    @property
    def supports_structured_windows(self) -> bool:
        # Only the local SQLite, single-writer deployment has qualified this
        # format; remote/HA stores require a separate writer capability gate.
        return self._db._engine.dialect.name == "sqlite"

    def get_strict(self, pipeline_name: str) -> TransformState | None:
        """Unlike get(), return None *only* for a genuinely missing row."""
        from tram.core.exceptions import WindowStateIntegrityError
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL

        try:
            row = self._db.load_transform_state(pipeline_name, strict_json=True)
            if row is not None:
                rev, gen = row["revision"], row["generation"]
                if type(rev) is not int or rev < 0 or (
                    gen is not None and (type(gen) is not int or gen < 0)
                ):
                    raise ValueError("invalid stored state identity")
                state = TransformState(row["state"], row["config_sha256"], rev, gen)
            else:
                state = None
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="error").inc()
            raise WindowStateIntegrityError(
                "window_aggregate: durable state could not be read; original retained"
            ) from exc
        TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="ok").inc()
        return state

    def put_strict(self, pipeline_name: str, state: dict, config_sha256: str, run_id: str) -> None:
        from tram.core.exceptions import WindowStateIntegrityError
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL

        try:
            self._db.save_transform_state(
                pipeline_name, state, config_sha256, updated_by=run_id,
                pre_encoded=_dumps_json_bytes(state),
            )
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="error").inc()
            raise WindowStateIntegrityError(
                "window_aggregate: durable state save failed; reconcile any sink receipts before retry"
            ) from exc
        TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="ok").inc()

    def get(self, pipeline_name: str) -> TransformState | None:
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL
        try:
            row = self._db.load_transform_state(pipeline_name)
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="error").inc()
            logger.warning(
                "Transform state load failed — continuing unhydrated",
                extra={"pipeline": pipeline_name, "error": str(exc)},
            )
            return None
        TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="ok").inc()
        if row is None:
            return None
        return TransformState(
            state=row["state"],
            config_sha256=row["config_sha256"],
            revision=int(row.get("revision") or 0),
            generation=row.get("generation"),
        )

    def put(
        self,
        pipeline_name: str,
        state: dict,
        config_sha256: str = "",
        run_id: str = "",
    ) -> None:
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL
        try:
            raw_bytes = _dumps_json_bytes(state)
            try:
                self._db.save_transform_state(
                    pipeline_name,
                    state,
                    config_sha256,
                    updated_by=run_id,
                    pre_encoded=raw_bytes,
                )
            except TypeError:
                self._db.save_transform_state(
                    pipeline_name, state, config_sha256, updated_by=run_id
                )
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="error").inc()
            logger.warning(
                "Transform state save failed — counters self-heal over the "
                "longer interval",
                extra={"pipeline": pipeline_name, "error": str(exc)},
            )
            return
        TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="ok").inc()


class HttpTransformStateStore:
    """Worker-mode store backed by the manager's internal API.

    GET/PUT ``/api/internal/transform-state/{pipeline}`` authenticated with the
    shared internal API key (the same auth mode ``run-complete`` and
    ``pipeline-stats`` use). ``transport`` is a test seam (``httpx.MockTransport``).
    """

    def __init__(
        self,
        manager_url: str,
        api_key: str = "",
        transport: httpx.BaseTransport | None = None,
        generation: int | None = None,
    ) -> None:
        self.manager_url = manager_url.rstrip("/")
        self.api_key = api_key
        self._transport = transport
        self.generation = generation
        self._client_lock = threading.Lock()
        self._http_client: httpx.Client | None = None

    def _client(self) -> httpx.Client:
        if self._http_client is None:
            with self._client_lock:
                if self._http_client is None:
                    self._http_client = httpx.Client(
                        timeout=_STATE_TIMEOUT,
                        transport=self._transport,
                        limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                    )
        return self._http_client

    def close(self) -> None:
        """Close the pooled HTTP client (idempotent)."""
        with self._client_lock:
            client = self._http_client
            self._http_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _headers(self, *, content_type: str | None = None) -> dict[str, str] | None:
        headers: dict[str, str] = {}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if content_type:
            headers["Content-Type"] = content_type
        return headers or None

    def get(self, pipeline_name: str) -> TransformState | None:
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL
        url = f"{self.manager_url}/api/internal/transform-state/{pipeline_name}"
        try:
            resp = self._client().get(url, headers=self._headers())
            if resp.status_code == 404:
                # No row (or flag-off) — a normal "no state" outcome.
                TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="ok").inc()
                return None
            resp.raise_for_status()
            try:
                data = orjson.loads(resp.content)
            except Exception:
                data = resp.json()
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="error").inc()
            logger.warning(
                "Transform state GET failed — continuing unhydrated",
                extra={"pipeline": pipeline_name, "url": url, "error": str(exc)},
            )
            return None
        TRANSFORM_STATE_IO_TOTAL.labels(op="get", result="ok").inc()
        return TransformState(
            state=data.get("state", {}),
            config_sha256=data.get("config_sha256", ""),
            # The manager's GET exposes the frozen §7 CAS identity additively;
            # a pre-wiring manager (or a legacy blob) simply omits them.
            revision=int(data.get("revision") or 0),
            generation=data.get("generation"),
        )

    def put(
        self,
        pipeline_name: str,
        state: dict,
        config_sha256: str = "",
        run_id: str = "",
    ) -> None:
        from tram.metrics.registry import TRANSFORM_STATE_IO_TOTAL
        url = f"{self.manager_url}/api/internal/transform-state/{pipeline_name}"
        try:
            state_bytes = _dumps_json_bytes(state)
            # Assemble the JSON payload in a single pass without re-encoding state
            # (keeps wire format 100% compatible with FastAPI's JSON body parser).
            generation_fragment = (
                b',"generation":' + _dumps_json_bytes(self.generation)
                if self.generation is not None
                else b""
            )
            body = (
                b'{"state":'
                + state_bytes
                + b',"config_sha256":'
                + _dumps_json_bytes(config_sha256)
                + b',"run_id":'
                + _dumps_json_bytes(run_id)
                + generation_fragment
                + b"}"
            )
            resp = self._client().put(
                url,
                content=body,
                headers=self._headers(content_type="application/json"),
            )
            resp.raise_for_status()
        except Exception as exc:
            TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="error").inc()
            logger.warning(
                "Transform state PUT failed — counters self-heal over the "
                "longer interval",
                extra={"pipeline": pipeline_name, "url": url, "error": str(exc)},
            )
            return
        TRANSFORM_STATE_IO_TOTAL.labels(op="put", result="ok").inc()
