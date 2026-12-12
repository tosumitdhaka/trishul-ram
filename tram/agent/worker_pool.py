"""WorkerPool — manager-side tracker for tram-worker agents.

Responsibilities:
  - Maintain a health map for all configured worker URLs
  - Poll /agent/health every poll_interval seconds
  - Dispatch runs to the least-loaded healthy worker
  - Route /agent/stop calls to the worker that owns a run
  - Decrement active-run counters when the manager receives a run-complete callback

Worker discovery modes (evaluated in order):
  1. Explicit list:   TRAM_WORKERS=http://w0:8766,http://w1:8766
  2. K8s headless DNS: TRAM_WORKER_REPLICAS=3
                       TRAM_WORKER_SERVICE=tram-worker   (default)
                       TRAM_WORKER_NAMESPACE=default     (default)
                       TRAM_WORKER_PORT=8766             (default)
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from tram.models.pipeline import WorkersConfig


@dataclass
class BroadcastResult:
    placement_group_id: str
    accepted: list[str]
    run_ids: list[str]
    rejected: list[str]
    status: str
    slots: list[dict]


# Dispatch outcome labels — ``dispatch()`` historically collapsed every failure
# into ``None``, conflating "no healthy workers" (a capacity condition) with
# "a healthy worker was selected but the dispatch attempt failed" (an error).
# ``dispatch_with_result()`` labels the real cause so it can reach run history.
DISPATCH_ACCEPTED = "accepted"
DISPATCH_NO_CAPACITY = "no_capacity"
DISPATCH_FAILED = "dispatch_failed"

# V18-01 §5: the manager-side protocol version and capability set reported at
# /agent/handshake. The capability list is the frozen protocol set the manager
# offers; a v1.7 worker without the endpoint simply never replies.
_PROTOCOL_VERSION = "1.8"
_MANAGER_CAPABILITIES = [
    "fencing",
    "commit_receipts",
    "admission_limits",
    "durable_completion",
    "query_replay",
    "drain",
    "status_snapshot",
]
_HANDSHAKE_TIMEOUT_S = 5

# V18-08 (plan F): fair-placement anti-starvation threshold. A healthy worker
# skipped by this many consecutive single-slot selection decisions is
# *starved* and is promoted ahead of less-starved peers for the next
# selection (still ordered by load within the starved tier), so a cold
# worker/pipeline is never perpetually deprioritized by a slightly-less-loaded
# sibling. Not a frozen V18-01 §9 name — exposed as the constructor kwarg
# ``fair_placement_threshold``.
_FAIR_PLACEMENT_STARVATION_DEFAULT = 2

# Captured at import time so unit tests that monkeypatch ``httpx.Client`` keep
# hitting the patched factory instead of a cached real client.
_REAL_HTTPX_CLIENT = httpx.Client


class _PooledClientLease:
    """Non-closing context-manager lease over a pooled ``httpx.Client``."""

    def __init__(self, client: httpx.Client, timeout: httpx.Timeout) -> None:
        self._client = client
        self._timeout = timeout

    def __enter__(self) -> _PooledClientLease:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def get(self, url: str, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.get(url, **kwargs)

    def post(self, url: str, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return self._client.post(url, **kwargs)


@dataclass
class DispatchOutcome:
    """Labeled result of a single-run dispatch attempt.

    ``worker_url`` is the accepting worker URL when ``outcome`` is
    ``DISPATCH_ACCEPTED``, otherwise ``None``. ``error`` carries the failure
    detail for ``DISPATCH_FAILED`` outcomes.
    """

    worker_url: str | None
    outcome: str
    error: str | None = None


class WorkerPool:
    """Manager-side registry for tram-worker agents."""

    def __init__(
        self,
        workers: list[str],
        manager_url: str = "",
        poll_interval: int = 10,
        stats_store=None,
        stats_interval: int = 30,
        health_failures_to_down: int = 2,
        on_health_restored: Callable[[], None] | None = None,
        fair_placement_threshold: int = _FAIR_PLACEMENT_STARVATION_DEFAULT,
    ) -> None:
        self._workers = list(workers)
        self._manager_url = manager_url
        self._poll_interval = poll_interval
        self._stats_store = stats_store
        self._stats_interval = stats_interval
        # Number of consecutive failed health probes before a worker is marked
        # down (health debounce / hysteresis).
        self._health_failures_to_down = max(1, health_failures_to_down)
        # V18-08 (plan F): consecutive selection decisions a healthy worker may
        # be skipped before it is promoted for the next single-slot placement.
        self._fair_placement_threshold = max(1, fair_placement_threshold)
        # E.2 (§6.5): optional hook fired when a worker transitions down→up in
        # the poll loop. The app wires it to the BatchReconciler's drain nudge
        # event so a restored worker wakes the drain immediately. Public
        # attribute so the app can wire it after construction; absent wiring
        # degrades to pure interval polling (correct, just slower).
        self.on_health_restored = on_health_restored

        # {url: {"ok": bool, "active_runs": int, "running_pipelines": list[str],
        #        "failures": int}}  # "failures" = consecutive failed probes
        self._health: dict[str, dict] = {
            url: {"ok": True, "active_runs": 0, "running_pipelines": [], "failures": 0}
            for url in workers
        }
        # {run_id: worker_url}
        self._assignments: dict[str, str] = {}
        # {run_id: pipeline_name} — lets on_run_complete prune _pipeline_workers
        # once a pipeline's last active run completes (D8: bounded map growth).
        self._run_pipelines: dict[str, str] = {}
        # {pipeline_name: [worker_url, ...]} — most recent dispatch per pipeline
        self._pipeline_workers: dict[str, list[str]] = {}
        # {worker_id: worker_url}
        self._worker_ids: dict[str, str] = {}
        # {worker_url: worker_id}
        self._url_to_worker_id: dict[str, str] = {}
        # V18-04 §2: {run_id: {"attempt_id", "generation", "slot_id"}} — the
        # ledger claim identity the controller registers so dispatches that
        # carry only a run_id (the E.2 queued drain path) still attach the
        # attempt fields to /agent/run. Popped by on_run_complete (D8 bound).
        self._attempts_by_run: dict[str, dict] = {}
        # V18-04 §2: {worker_url: {"session_id", "secret"}} — manager↔worker
        # session secrets established at /agent/handshake. Empty until the
        # handshake lane lands, so dispatches stay legacy-shaped with no
        # authorization field.
        self._worker_sessions: dict[str, dict] = {}
        self._session_refresh_pending: dict[str, str] = {}
        # Round-robin counter for tie-breaking equally-loaded workers
        self._rr_counter: int = 0
        # V18-08 (plan F): consecutive selection decisions each healthy worker
        # has been skipped (anti-starvation). Advanced on every selection
        # decision; a selected worker resets to 0.
        self._starvation: dict[str, int] = {url: 0 for url in workers}
        self._last_healthy_count: int = -1
        self._lock = threading.Lock()

        # Shared machine key for manager→worker agent calls. Sent as
        # X-API-Key when configured; no header when unset — mirrors the agent
        # server's callback pattern (`server.py`).
        self._api_key = os.environ.get("TRAM_API_KEY", "")

        self._http_client_lock = threading.Lock()
        self._http_client: httpx.Client | None = None
        self._rpc_executor_lock = threading.Lock()
        self._rpc_executor: ThreadPoolExecutor | None = None

        self._poll_stop = threading.Event()
        self._poll_thread: threading.Thread | None = None

    # ── Manager→worker HTTP ────────────────────────────────────────────────

    def _agent_client(self, timeout: float) -> httpx.Client:
        """Return an httpx client preconfigured for agent endpoints.

        Every manager→worker HTTP call (health probes, dispatch, stop, status)
        goes through this helper so the shared machine key is attached as
        ``X-API-Key`` whenever ``TRAM_API_KEY`` is set. Without a key the
        client carries no header, matching the agent server's behavior.

        V18-08 (plan F): the read/total deadline is the caller's ``timeout``
        argument (the frozen §9 read timeout for dispatch/query/status calls),
        and the TCP/TLS connect deadline is the frozen §9 connect timeout
        (``TRAM_RPC_CONNECT_TIMEOUT_S``, default 5) — a separate bound so a
        hung connect cannot consume the whole read budget.
        """
        from tram.core.config import rpc_connect_timeout_s

        headers = {"X-API-Key": self._api_key} if self._api_key else None
        req_timeout = httpx.Timeout(timeout, connect=rpc_connect_timeout_s())
        if httpx.Client is not _REAL_HTTPX_CLIENT:
            return httpx.Client(timeout=req_timeout, headers=headers)
        if self._http_client is None:
            with self._http_client_lock:
                if self._http_client is None:
                    max_conns = max(32, len(self._workers) * 2)
                    max_keepalive = max(16, len(self._workers))
                    self._http_client = httpx.Client(
                        timeout=req_timeout,
                        headers=headers,
                        limits=httpx.Limits(
                            max_connections=max_conns,
                            max_keepalive_connections=max_keepalive,
                        ),
                    )
        return _PooledClientLease(self._http_client, req_timeout)

    def _get_rpc_executor(self) -> ThreadPoolExecutor:
        """Return the bounded, reusable RPC ThreadPoolExecutor."""
        if self._rpc_executor is None:
            with self._rpc_executor_lock:
                if self._rpc_executor is None:
                    from tram.core.config import rpc_max_concurrency
                    fan_out = max(1, min(len(self._workers) or 1, rpc_max_concurrency()))
                    self._rpc_executor = ThreadPoolExecutor(
                        max_workers=fan_out,
                        thread_name_prefix="tram-worker-rpc",
                    )
        return self._rpc_executor

    # ── Discovery ──────────────────────────────────────────────────────────

    @classmethod
    def from_env(
        cls,
        manager_url: str = "",
        stats_store=None,
        stats_interval: int = 30,
        on_health_restored: Callable[[], None] | None = None,
    ) -> WorkerPool | None:
        """Build a WorkerPool from environment variables.

        Returns None when no workers are configured (standalone / worker mode).
        """
        explicit = os.environ.get("TRAM_WORKER_URLS", "").strip()
        if explicit:
            urls = [u.strip() for u in explicit.split(",") if u.strip()]
            if urls:
                logger.info("WorkerPool: explicit worker list", extra={"workers": urls})
                return cls(
                    workers=urls,
                    manager_url=manager_url,
                    stats_store=stats_store,
                    stats_interval=stats_interval,
                    on_health_restored=on_health_restored,
                )

        replicas = int(os.environ.get("TRAM_WORKER_REPLICAS", "0"))
        if replicas > 0:
            service = os.environ.get("TRAM_WORKER_SERVICE", "tram-worker")
            namespace = os.environ.get("TRAM_WORKER_NAMESPACE", "default")
            port = int(os.environ.get("TRAM_WORKER_PORT", "8766"))
            urls = [
                f"http://{service}-{i}.{service}.{namespace}.svc.cluster.local:{port}"
                for i in range(replicas)
            ]
            logger.info(
                "WorkerPool: K8s headless DNS workers",
                extra={"service": service, "replicas": replicas, "namespace": namespace},
            )
            return cls(
                workers=urls,
                manager_url=manager_url,
                stats_store=stats_store,
                stats_interval=stats_interval,
                on_health_restored=on_health_restored,
            )

        return None

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        """Probe all workers once, then launch background health-poll thread."""
        self._poll_stop.clear()
        self._poll_all(initial_scan=True)  # boot scan: first-probe failures mark workers down
        # V18-01 §5: establish manager↔worker session secrets at worker
        # registration (POST /agent/handshake). Workers without the endpoint
        # (v1.7) or a failing handshake record no session — dispatches to them
        # stay legacy-shaped with no authorization field (frozen compatibility
        # bridge). Recovered workers are re-handshaken by the poll loop.
        self._handshake_healthy_workers()
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="tram-worker-health",
            daemon=True,
        )
        self._poll_thread.start()
        logger.info(
            "WorkerPool started",
            extra={"workers": len(self._workers), "poll_interval": self._poll_interval},
        )

    def stop(self) -> None:
        """Stop the background health-poll thread and release pooled RPC resources."""
        self._poll_stop.set()
        if self._poll_thread and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=self._poll_interval + 2)
        with self._rpc_executor_lock:
            executor = self._rpc_executor
            self._rpc_executor = None
        if executor is not None:
            executor.shutdown(wait=True)
        with self._http_client_lock:
            client = self._http_client
            self._http_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        logger.info("WorkerPool stopped")

    # ── Health polling ─────────────────────────────────────────────────────

    def _poll_loop(self) -> None:
        while not self._poll_stop.wait(self._poll_interval):
            self._poll_all()

    def _probe_health(self, url: str) -> dict:
        """Probe one worker's /agent/health (and /agent/ready when needed).

        Runs inside a probe thread during :meth:`_poll_all`. Returns the parsed
        probe payload including readiness, drain state, and journal health (M4)
        and raises on transport/HTTP errors so the caller records the failure
        under its lock.
        """
        with self._agent_client(5) as client:
            resp = client.get(f"{url}/agent/health")
            data = resp.json() if resp.status_code == 200 else {}
            ok = resp.status_code == 200 and bool(data.get("ok"))

            readiness_keys = (
                "ready", "draining", "admission_state",
                "journal_state", "journal_healthy", "clock_admitting",
            )
            ready_data: dict = {}
            if ok and not any(k in data for k in readiness_keys):
                # Older or minimal /agent/health payload: probe /agent/ready
                # best-effort (404 / transport errors fail open for legacy
                # workers and legacy unit-test mocks).
                try:
                    r_resp = client.get(f"{url}/agent/ready")
                    if r_resp.status_code in (200, 503):
                        parsed = r_resp.json()
                        if isinstance(parsed, dict):
                            ready_data = parsed
                        if r_resp.status_code == 503 and "ready" not in ready_data:
                            ready_data["ready"] = False
                except Exception:
                    pass

            merged = {**ready_data, **data}
            admission_state = str(merged.get("admission_state", "admitting") or "admitting")
            draining = bool(merged.get("draining", False)) or admission_state == "draining"
            journal_state = str(merged.get("journal_state", "ok") or "ok")
            journal_healthy = (
                bool(merged["journal_healthy"])
                if "journal_healthy" in merged
                else journal_state == "ok"
            )
            clock_admitting = bool(merged.get("clock_admitting", True))
            if "ready" in merged:
                ready = bool(merged["ready"])
            else:
                ready = ok and not draining and journal_healthy and clock_admitting

            return {
                "ok": ok,
                "ready": ready,
                "draining": draining,
                "admission_state": admission_state,
                "journal_state": journal_state,
                "journal_healthy": journal_healthy,
                "clock_admitting": clock_admitting,
                "active_runs": int(data.get("active_runs", 0)),
                "running_pipelines": list(data.get("running_pipelines", [])),
                "worker_id": str(data.get("worker_id", "")).strip(),
                "session_id": str(data.get("session_id", "")).strip(),
            }

    def _poll_all(self, initial_scan: bool = False) -> None:
        """Probe /agent/health on every configured worker."""
        probes: dict[str, dict] = {}
        executor = self._get_rpc_executor()
        futures = {executor.submit(self._probe_health, url): url for url in self._workers}
        for future in as_completed(futures):
            url = futures[future]
            try:
                probes[url] = future.result()
            except Exception as exc:
                probes[url] = {"ok": False, "worker_id": "", "error": str(exc)}

        for url in self._workers:
            probe = probes[url]
            probe_error = probe.get("error")
            ok = bool(probe["ok"])
            active = int(probe.get("active_runs", 0))
            pipelines = list(probe.get("running_pipelines", []))
            worker_id = str(probe.get("worker_id", "")).strip()
            session_id = str(probe.get("session_id", "")).strip()

            with self._lock:
                health = self._health[url]
                prev_ok = health["ok"]
                registered = self._worker_sessions.get(url)
                session_changed = bool(
                    ok and session_id and registered
                    and session_id != registered["session_id"]
                )
                if session_changed or (session_id and url in self._session_refresh_pending):
                    self._session_refresh_pending[url] = session_id
                refresh_session = self._session_refresh_pending.get(url)
                if ok:
                    health.update({
                        "ok": not refresh_session,
                        "ready": bool(probe.get("ready", True)),
                        "draining": bool(probe.get("draining", False)),
                        "admission_state": str(probe.get("admission_state", "admitting")),
                        "journal_state": str(probe.get("journal_state", "ok")),
                        "journal_healthy": bool(probe.get("journal_healthy", True)),
                        "clock_admitting": bool(probe.get("clock_admitting", True)),
                        "failures": 0,
                        "active_runs": active,
                        "running_pipelines": pipelines,
                    })
                else:
                    if initial_scan:
                        health["failures"] = self._health_failures_to_down
                    else:
                        health["failures"] = health.get("failures", 0) + 1
                    if health["failures"] >= self._health_failures_to_down:
                        health["ok"] = False
                    health["running_pipelines"] = []
                if prev_ok and not health["ok"]:
                    self._reap_assignments_for_down_worker(url)
                consecutive_failures = health["failures"]
                if worker_id:
                    prev_worker_id = self._url_to_worker_id.get(url)
                    if prev_worker_id and prev_worker_id != worker_id:
                        self._worker_ids.pop(prev_worker_id, None)
                    self._worker_ids[worker_id] = url
                    self._url_to_worker_id[url] = worker_id

            if ok and (not prev_ok or refresh_session):
                logger.info("Worker session or health recovered", extra={"worker": url})
                refreshed = self._handshake_worker(url)
                if refresh_session:
                    with self._lock:
                        current = self._worker_sessions.get(url)
                        refreshed = bool(
                            refreshed and current and current["session_id"] == refresh_session
                        )
                        self._health[url]["ok"] = refreshed
                        if refreshed:
                            self._session_refresh_pending.pop(url, None)
                if (not refresh_session or refreshed) and self.on_health_restored is not None:
                    try:
                        self.on_health_restored()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "on_health_restored hook failed",
                            extra={"worker": url, "error": str(exc)},
                        )
            elif not ok and prev_ok:
                logger.warning(
                    "Worker health probe failed",
                    extra={
                        "worker": url,
                        "error": probe_error,
                        "consecutive_failures": consecutive_failures,
                    },
                )

        with self._lock:
            healthy = sum(1 for h in self._health.values() if h["ok"])
        total = len(self._workers)
        from tram.metrics.registry import MGR_WORKER_HEALTHY, MGR_WORKER_TOTAL
        MGR_WORKER_HEALTHY.set(healthy)
        MGR_WORKER_TOTAL.set(total)
        if healthy != self._last_healthy_count:
            self._last_healthy_count = healthy
            level = logging.INFO if healthy == total else logging.WARNING
            logger.log(
                level,
                "Worker pool: %d/%d healthy",
                healthy,
                total,
                extra={"healthy": healthy, "total": total},
            )

    # ── Manager↔worker handshake (V18-01 §5) ───────────────────────────────

    def _handshake_worker(self, worker_url: str) -> bool:
        """POST /agent/handshake and register the manager↔worker session secret."""
        try:
            with self._agent_client(_HANDSHAKE_TIMEOUT_S) as client:
                resp = client.post(
                    f"{worker_url}/agent/handshake",
                    json={
                        "protocol_version": _PROTOCOL_VERSION,
                        "capabilities": _MANAGER_CAPABILITIES,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning(
                "Worker handshake failed",
                extra={"worker": worker_url, "error": str(exc)},
            )
            return False
        data = data or {}
        session_id = str(data.get("session_id", "")).strip()
        if not session_id:
            logger.warning(
                "Worker handshake reply missing session_id",
                extra={"worker": worker_url},
            )
            return False
        session_secret = str(data.get("session_secret", "")).strip()
        if not session_secret:
            logger.warning(
                "Worker handshake reply missing session_secret",
                extra={"worker": worker_url},
            )
            return False
        self.register_worker_session(
            worker_url, session_id=session_id, secret=session_secret,
        )
        logger.info(
            "Worker handshake established",
            extra={"worker": worker_url, "session_id": session_id},
        )
        return True

    def _handshake_healthy_workers(self) -> None:
        """Establish sessions for every currently-healthy worker (boot path)."""
        for worker_url in self.healthy_workers():
            self._handshake_worker(worker_url)

    # ── Queries ────────────────────────────────────────────────────────────

    @staticmethod
    def _is_dispatch_eligible(h: dict) -> bool:
        """True when a worker is healthy AND ready to admit new dispatches (M4)."""
        if not h.get("ok"):
            return False
        if h.get("ready") is False:
            return False
        if h.get("draining") is True or h.get("admission_state") == "draining":
            return False
        if h.get("journal_healthy") is False:
            return False
        journal_state = h.get("journal_state")
        if journal_state is not None and journal_state != "ok":
            return False
        if h.get("clock_admitting") is False:
            return False
        return True

    def healthy_workers(self) -> list[str]:
        """Return URLs of currently-healthy, dispatch-eligible workers."""
        with self._lock:
            return [url for url, h in self._health.items() if self._is_dispatch_eligible(h)]

    def _select_placements(self, healthy_urls: list[str], count: int) -> list[str]:
        if not healthy_urls:
            return []
        candidates = [(url, self.load_score(url)) for url in healthy_urls]
        with self._lock:
            scores = {url: score for url, score in candidates}
            selected: list[str]
            if count == 1:
                if any(
                    self._starvation.get(url, 0) >= self._fair_placement_threshold
                    for url, _ in candidates
                ):
                    pool = [
                        url
                        for url, _ in candidates
                        if self._starvation.get(url, 0) >= self._fair_placement_threshold
                    ]
                else:
                    pool = [url for url, _ in candidates]
                min_score = min(scores[url] for url in pool)
                tied = sorted(url for url in pool if scores[url] == min_score)
                idx = self._rr_counter % len(tied)
                self._rr_counter += 1
                selected = [tied[idx]]
            else:
                starved = sorted(
                    (
                        url
                        for url, _ in candidates
                        if self._starvation.get(url, 0) >= self._fair_placement_threshold
                    ),
                    key=lambda url: scores[url],
                )
                rest = sorted(
                    (url for url, _ in candidates if url not in starved),
                    key=lambda url: scores[url],
                )
                ordered = starved + rest
                selected = ordered[:count] if count < len(ordered) else ordered
            for url, _ in candidates:
                self._starvation[url] = 0 if url in selected else self._starvation.get(url, 0) + 1
            return list(selected)

    def least_loaded(self) -> str | None:
        with self._lock:
            healthy_urls = [url for url, h in self._health.items() if self._is_dispatch_eligible(h)]
        if not healthy_urls:
            return None
        selected = self._select_placements(healthy_urls, 1)
        return selected[0] if selected else None

    def load_score(self, worker_url: str) -> float:
        if self._stats_store is not None:
            with self._lock:
                worker_id = self._url_to_worker_id.get(worker_url)
            if worker_id is not None:
                try:
                    stats = self._stats_store.for_worker(worker_id)
                except Exception:
                    stats = []
                if stats:
                    return float(sum(
                        (getattr(s, "bytes_in", 0) + getattr(s, "bytes_out", 0))
                        / max(getattr(s, "uptime_seconds", 0) or self._stats_interval, self._stats_interval)
                        for s in stats
                    ))
        with self._lock:
            return float(self._health.get(worker_url, {}).get("active_runs", 0)) * 1_000_000.0

    def resolve(self, workers_cfg: WorkersConfig) -> list[str]:
        if workers_cfg.worker_ids is not None:
            resolved: list[str] = []
            with self._lock:
                worker_urls = {wid: self._worker_ids.get(wid) for wid in workers_cfg.worker_ids}
                health = dict(self._health)
            for worker_id in workers_cfg.worker_ids:
                worker_url = worker_urls.get(worker_id)
                if worker_url is not None and self._is_dispatch_eligible(health.get(worker_url, {})):
                    resolved.append(worker_url)
            return resolved
        with self._lock:
            healthy_urls = [url for url, h in self._health.items() if self._is_dispatch_eligible(h)]
        if not healthy_urls:
            return []
        if isinstance(workers_cfg.count, int) and workers_cfg.count > 1:
            return self._select_placements(healthy_urls, workers_cfg.count)
        if workers_cfg.count == "all":
            return self._select_placements(healthy_urls, len(healthy_urls))
        return self._select_placements(healthy_urls, 1)

    def workers_for_pipeline(self, pipeline_name: str) -> list[str]:
        with self._lock:
            return list(self._pipeline_workers.get(pipeline_name, []))

    def worker_id_for_url(self, worker_url: str) -> str | None:
        with self._lock:
            return self._url_to_worker_id.get(worker_url)

    def url_for_worker_id(self, worker_id: str) -> str | None:
        with self._lock:
            return self._worker_ids.get(worker_id)

    def is_worker_healthy(self, worker_url: str) -> bool:
        with self._lock:
            return self._is_dispatch_eligible(self._health.get(worker_url, {}))

    def status(self) -> list[dict]:
        """Snapshot of all worker health states (for /api/cluster/nodes)."""
        with self._lock:
            worker_pipelines: dict[str, list[str]] = {url: [] for url in self._health}
            for pipeline_name, worker_urls in self._pipeline_workers.items():
                for worker_url in worker_urls:
                    if worker_url in worker_pipelines:
                        worker_pipelines[worker_url].append(pipeline_name)
            health = {
                url: {
                    "ok": h["ok"],
                    "active_runs": h.get("active_runs", 0),
                    "running_pipelines": list(h.get("running_pipelines", [])),
                    **{k: h[k] for k in ("ready", "draining", "admission_state", "journal_healthy") if k in h},
                }
                for url, h in self._health.items()
            }
            worker_ids = dict(self._url_to_worker_id)

        rows: list[dict] = []
        probe_urls = [url for url, h in health.items() if h["ok"]]
        live_statuses = self._worker_statuses(probe_urls) if probe_urls else {}
        for url, h in health.items():
            live_status = live_statuses.get(url)
            running_items = []
            stream_items = []
            worker_id = worker_ids.get(url)
            active_runs = int(h.get("active_runs", 0) or 0)
            running_pipelines = sorted(set(h.get("running_pipelines", [])))
            if live_status is not None:
                running_items = list(live_status.get("running", []))
                stream_items = list(live_status.get("streams", []))
                if live_status.get("worker_id"):
                    worker_id = str(live_status["worker_id"])
                active_runs = int(
                    live_status.get("active_runs", len(running_items) + len(stream_items)) or 0
                )
                running_pipelines = sorted({
                    str(item.get("pipeline", ""))
                    for item in running_items + stream_items
                    if item.get("pipeline")
                })
            row = {
                "url": url,
                "worker_id": worker_id,
                "ok": h["ok"],
                "active_runs": active_runs,
                "active_streams": len(stream_items),
                "running_pipelines": running_pipelines,
                "running": running_items,
                "streams": stream_items,
                "assigned_pipelines": sorted(worker_pipelines.get(url, [])),
            }
            for _hkey in ("ready", "draining", "journal_healthy"):
                if _hkey in h:
                    row[_hkey] = bool(h[_hkey])
            if live_status is not None:
                if live_status.get("admission_state"):
                    row["admission_state"] = live_status["admission_state"]
                if live_status.get("drain"):
                    row["drain"] = live_status["drain"]
            rows.append(row)
        return rows

    def assignment_for_run(self, run_id: str) -> str | None:
        with self._lock:
            return self._assignments.get(run_id)

    def worker_status(self, worker_url: str) -> dict | None:
        try:
            with self._agent_client(5) as client:
                resp = client.get(f"{worker_url}/agent/status")
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning(
                "worker_status probe failed",
                extra={"worker": worker_url, "error": str(exc)},
            )
            return None

        status = {
            "worker_id": data.get("worker_id"),
            "active_runs": int(
                data.get("active_runs", len(data.get("running", [])) + len(data.get("streams", []))) or 0
            ),
            "running_pipelines": list(data.get("running_pipelines", [])),
            "running": list(data.get("running", [])),
            "streams": list(data.get("streams", [])),
        }
        if data.get("admission_state"):
            status["admission_state"] = data["admission_state"]
        if data.get("drain"):
            status["drain"] = data["drain"]
        return status

    def _worker_statuses(self, worker_urls: list[str]) -> dict[str, dict | None]:
        results: dict[str, dict | None] = {}
        executor = self._get_rpc_executor()
        futures = {executor.submit(self.worker_status, url): url for url in worker_urls}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
        return results

    def live_streams(self) -> list[dict]:
        with self._lock:
            worker_urls = list(self._workers)

        live: list[dict] = []
        statuses = self._worker_statuses(worker_urls)
        for worker_url in worker_urls:
            status = statuses.get(worker_url)
            if status is None:
                continue
            worker_id = status.get("worker_id") or self.worker_id_for_url(worker_url)
            for item in status.get("streams", []):
                entry = {
                    "worker_url": worker_url,
                    "worker_id": worker_id,
                    "pipeline_name": item.get("pipeline"),
                    "run_id": item.get("run_id"),
                    "started_at": item.get("started_at"),
                    "schedule_type": item.get("schedule_type", "stream"),
                    "uptime_seconds": item.get("uptime_seconds", 0.0),
                    "stats": dict(item.get("stats", {})),
                }
                if "config_sha256" in item:
                    entry["config_sha256"] = item["config_sha256"]
                live.append(entry)
        return live

    def is_run_active(self, run_id: str, worker_url: str | None = None) -> bool:
        target_worker = worker_url or self.assignment_for_run(run_id)
        if not target_worker:
            return False
        status = self.worker_status(target_worker)
        if status is None:
            return False
        active = list(status.get("running", [])) + list(status.get("streams", []))
        return any(item.get("run_id") == run_id for item in active)

    def find_pipeline_runs(self, pipeline_name: str, *, schedule_type: str = "batch") -> list[dict]:
        matches: list[dict] = []
        with self._lock:
            worker_urls = list(self._workers)

        key = "streams" if schedule_type == "stream" else "running"
        for worker_url in worker_urls:
            status = self.worker_status(worker_url)
            if status is None:
                continue
            for item in status.get(key, []):
                if item.get("pipeline") != pipeline_name or not item.get("run_id"):
                    continue
                entry = {
                    "worker_url": worker_url,
                    "run_id": str(item["run_id"]),
                    "pipeline_name": str(item.get("pipeline", pipeline_name)),
                    "started_at": item.get("started_at"),
                    "schedule_type": schedule_type,
                }
                if "config_sha256" in item:
                    entry["config_sha256"] = item["config_sha256"]
                matches.append(entry)
        return matches

    def adopt_stream_assignment(self, pipeline_name: str, run_id: str, worker_url: str) -> None:
        with self._lock:
            self._assignments[run_id] = worker_url
            self._run_pipelines[run_id] = pipeline_name
            self._pipeline_workers.setdefault(pipeline_name, [])
            if worker_url not in self._pipeline_workers[pipeline_name]:
                self._pipeline_workers[pipeline_name].append(worker_url)
            if worker_url in self._health:
                self._health[worker_url]["active_runs"] += 1

    # ── Dispatch ───────────────────────────────────────────────────────────

    def register_attempt(self, run_id: str, attempt_id: str, generation: int, slot_id: str = "") -> None:
        with self._lock:
            self._attempts_by_run[run_id] = {
                "attempt_id": attempt_id,
                "generation": generation,
                "slot_id": slot_id,
            }

    def register_worker_session(self, worker_url: str, *, session_id: str, secret: str) -> None:
        with self._lock:
            existing = self._worker_sessions.get(worker_url)
            now = time.time()
            previous_secret: str | None = None
            previous_secret_until: float | None = None
            if existing is not None and existing.get("secret") != secret:
                from tram.core.config import auth_clock_skew_s, auth_max_ttl_s
                overlap = auth_max_ttl_s() + auth_clock_skew_s()
                previous_secret = existing["secret"]
                previous_secret_until = now + overlap
                older = existing.get("previous_secret")
                if older and (existing.get("previous_secret_until") or 0) > now:
                    previous_secret = older
                    previous_secret_until = existing["previous_secret_until"]
            self._worker_sessions[worker_url] = {
                "session_id": session_id,
                "secret": secret,
                "previous_secret": previous_secret,
                "previous_secret_until": previous_secret_until,
            }

    def query_attempt(self, worker_url: str, attempt_id: str) -> dict | None:
        try:
            with self._agent_client(10) as client:
                resp = client.get(f"{worker_url}/agent/attempts/{attempt_id}")
                if resp.status_code != 200:
                    return None
                return resp.json()
        except Exception as exc:
            logger.warning(
                "Attempt query failed",
                extra={"worker": worker_url, "attempt_id": attempt_id, "error": str(exc)},
            )
            return None

    def worker_urls(self) -> list[str]:
        with self._lock:
            return list(self._workers)

    def _mint_authorization(
        self,
        worker_url: str,
        *,
        attempt_id: str,
        run_id: str,
        generation: int,
        slot_id: str,
    ) -> str | None:
        session = self._worker_sessions.get(worker_url)
        if session is None:
            return None
        from tram.agent.auth_tokens import mint_start_authorization
        from tram.core.config import auth_token_ttl_s
        return mint_start_authorization(
            attempt_id=attempt_id,
            run_id=run_id,
            generation=generation,
            slot_id=slot_id,
            worker_session=session["session_id"],
            ttl_s=auth_token_ttl_s(),
            secret=session["secret"],
            issued_at_unix=int(time.time()),
        )

    def _dispatch_to_worker(
        self,
        worker_url: str,
        run_id: str,
        pipeline_name: str,
        yaml_text: str,
        schedule_type: str,
        callback_url: str = "",
        flush: bool = False,
        attempt_id: str | None = None,
        generation: int | None = None,
        slot_id: str = "",
    ) -> str | None:
        if not callback_url and self._manager_url:
            callback_url = f"{self._manager_url}/api/internal/run-complete"

        if attempt_id is None:
            registered = self._attempts_by_run.get(run_id)
            if registered is not None:
                attempt_id = registered["attempt_id"]
                generation = registered["generation"]
                slot_id = registered.get("slot_id", "")

        payload = {
            "pipeline_name": pipeline_name,
            "yaml_text": yaml_text,
            "run_id": run_id,
            "schedule_type": schedule_type,
            "callback_url": callback_url,
            "flush": flush,
        }
        if attempt_id is not None:
            payload["attempt_id"] = attempt_id
            if generation is not None:
                payload["generation"] = generation
            if slot_id:
                payload["slot_id"] = slot_id
        try:
            with self._agent_client(10) as client:
                with self._lock:
                    if worker_url in self._session_refresh_pending:
                        return "Worker authorization session refresh pending"
                    if attempt_id is not None:
                        authorization = self._mint_authorization(
                            worker_url, attempt_id=attempt_id, run_id=run_id,
                            generation=generation if generation is not None else 1,
                            slot_id=slot_id,
                        )
                        if authorization is not None:
                            payload["authorization"] = authorization
                resp = client.post(f"{worker_url}/agent/run", json=payload)
                resp.raise_for_status()
        except Exception as exc:
            logger.error(
                "Worker dispatch failed",
                extra={"worker": worker_url, "pipeline": pipeline_name, "error": str(exc)},
            )
            return str(exc)

        with self._lock:
            self._assignments[run_id] = worker_url
            self._run_pipelines[run_id] = pipeline_name
            self._pipeline_workers.setdefault(pipeline_name, [])
            if worker_url not in self._pipeline_workers[pipeline_name]:
                self._pipeline_workers[pipeline_name].append(worker_url)
            if worker_url in self._health:
                self._health[worker_url]["active_runs"] += 1

        logger.info(
            "Dispatched run to worker",
            extra={
                "pipeline": pipeline_name,
                "run_id": run_id,
                "worker": worker_url,
                "schedule_type": schedule_type,
            },
        )
        return None

    def multi_dispatch(
        self,
        placement_group_id: str,
        pipeline_name: str,
        yaml_text: str,
        workers_cfg: WorkersConfig,
        schedule_type: str,
        callback_url: str = "",
        flush: bool = False,
        attempt_id: str | None = None,
        generation: int | None = None,
        slot_id: str = "",
    ) -> BroadcastResult:
        worker_urls = self.resolve(workers_cfg)
        target_slots = (
            len(workers_cfg.worker_ids)
            if workers_cfg.worker_ids is not None
            else (len(worker_urls) if workers_cfg.count == "all" else int(workers_cfg.count or 1))
        )
        if not worker_urls and workers_cfg.worker_ids is None:
            logger.error(
                "No healthy workers available for dispatch",
                extra={"pipeline": pipeline_name, "placement_group_id": placement_group_id},
            )
            return BroadcastResult(
                placement_group_id=placement_group_id,
                accepted=[],
                run_ids=[],
                rejected=[],
                status="error",
                slots=[],
            )

        if not callback_url and self._manager_url:
            callback_url = f"{self._manager_url}/api/internal/run-complete"

        accepted: list[str] = []
        run_ids: list[str] = []
        rejected: list[str] = []
        slots: list[dict] = []
        for index in range(target_slots):
            pinned_worker_id = None
            if workers_cfg.worker_ids is not None:
                pinned_worker_id = workers_cfg.worker_ids[index]
                worker_url = self.url_for_worker_id(pinned_worker_id)
                if worker_url is not None and not self.is_worker_healthy(worker_url):
                    worker_url = None
            else:
                worker_url = worker_urls[index] if index < len(worker_urls) else None
            slot_run_id = placement_group_id if target_slots == 1 else f"{placement_group_id}-w{index}"
            current_run_id = None
            slot_status = "stale"
            dispatch_error: str | None = None
            if worker_url is not None:
                dispatch_error = self._dispatch_to_worker(
                    worker_url=worker_url,
                    run_id=slot_run_id,
                    pipeline_name=pipeline_name,
                    yaml_text=yaml_text,
                    schedule_type=schedule_type,
                    callback_url=callback_url,
                    flush=flush,
                    attempt_id=attempt_id,
                    generation=generation,
                    slot_id=slot_id,
                )
                if dispatch_error is None:
                    accepted.append(worker_url)
                    run_ids.append(slot_run_id)
                    current_run_id = slot_run_id
                    slot_status = "running"
                else:
                    rejected.append(worker_url)

            slot = {
                "worker_index": index,
                "worker_url": worker_url,
                "worker_id": pinned_worker_id or (self.worker_id_for_url(worker_url) if worker_url else None),
                "pinned_worker_id": pinned_worker_id,
                "run_id_prefix": slot_run_id,
                "current_run_id": current_run_id,
                "status": slot_status,
                "restart_count": 0,
            }
            if dispatch_error is not None:
                slot["error"] = dispatch_error
            slots.append(slot)

        status = "error"
        if accepted:
            status = "running" if len(accepted) == target_slots and not rejected else "degraded"
        return BroadcastResult(
            placement_group_id=placement_group_id,
            accepted=accepted,
            run_ids=run_ids,
            rejected=rejected,
            status=status,
            slots=slots,
        )

    def dispatch(
        self,
        run_id: str,
        pipeline_name: str,
        yaml_text: str,
        schedule_type: str,
        callback_url: str = "",
        attempt_id: str | None = None,
        generation: int | None = None,
        slot_id: str = "",
    ) -> str | None:
        return self.dispatch_with_result(
            run_id=run_id,
            pipeline_name=pipeline_name,
            yaml_text=yaml_text,
            schedule_type=schedule_type,
            callback_url=callback_url,
            attempt_id=attempt_id,
            generation=generation,
            slot_id=slot_id,
        ).worker_url

    def dispatch_with_result(
        self,
        run_id: str,
        pipeline_name: str,
        yaml_text: str,
        schedule_type: str,
        callback_url: str = "",
        flush: bool = False,
        attempt_id: str | None = None,
        generation: int | None = None,
        slot_id: str = "",
        workers_cfg: WorkersConfig | None = None,
    ) -> DispatchOutcome:
        from tram.models.pipeline import WorkersConfig

        result = self.multi_dispatch(
            placement_group_id=run_id,
            pipeline_name=pipeline_name,
            yaml_text=yaml_text,
            workers_cfg=workers_cfg or WorkersConfig(count=1),
            schedule_type=schedule_type,
            callback_url=callback_url,
            flush=flush,
            attempt_id=attempt_id,
            generation=generation,
            slot_id=slot_id,
        )
        if result.accepted:
            return DispatchOutcome(worker_url=result.accepted[0], outcome=DISPATCH_ACCEPTED)
        if result.rejected:
            return DispatchOutcome(
                worker_url=None,
                outcome=DISPATCH_FAILED,
                error=result.slots[0].get("error") if result.slots else None,
            )
        return DispatchOutcome(
            worker_url=None,
            outcome=DISPATCH_NO_CAPACITY,
            error="No healthy workers available for dispatch",
        )

    def dispatch_to_worker(
        self,
        worker_url: str,
        run_id: str,
        pipeline_name: str,
        yaml_text: str,
        schedule_type: str,
        callback_url: str = "",
        attempt_id: str | None = None,
        generation: int | None = None,
        slot_id: str = "",
    ) -> bool:
        if not self.is_worker_healthy(worker_url):
            return False
        return self._dispatch_to_worker(
            worker_url=worker_url,
            run_id=run_id,
            pipeline_name=pipeline_name,
            yaml_text=yaml_text,
            schedule_type=schedule_type,
            callback_url=callback_url,
            attempt_id=attempt_id,
            generation=generation,
            slot_id=slot_id,
        ) is None

    def stop_run(
        self,
        run_id: str,
        pipeline_name: str,
        *,
        worker_url: str | None = None,
    ) -> bool:
        target_url = worker_url
        if not target_url:
            with self._lock:
                target_url = self._assignments.get(run_id)
        if not target_url:
            logger.debug(
                "stop_run: no worker assignment found",
                extra={"run_id": run_id, "pipeline": pipeline_name},
            )
            return False

        return self._stop_run_on_worker(target_url, run_id, pipeline_name)

    def _stop_run_on_worker(self, worker_url: str, run_id: str, pipeline_name: str) -> bool:
        try:
            with self._agent_client(5) as client:
                resp = client.post(
                    f"{worker_url}/agent/stop",
                    json={"pipeline_name": pipeline_name, "run_id": run_id},
                )
                resp.raise_for_status()
            return True
        except Exception as exc:
            logger.warning(
                "stop_run failed",
                extra={"worker": worker_url, "run_id": run_id, "error": str(exc)},
            )
            return False

    def stop_pipeline_runs(self, pipeline_name: str) -> list[str]:
        stopped: list[str] = []
        with self._lock:
            worker_urls = list(self._workers)

        with self._agent_client(5) as client:
            for worker_url in worker_urls:
                try:
                    resp = client.get(f"{worker_url}/agent/status")
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as exc:
                    logger.warning(
                        "stop_pipeline_runs: status probe failed",
                        extra={"worker": worker_url, "pipeline": pipeline_name, "error": str(exc)},
                    )
                    continue

                active = list(data.get("running", [])) + list(data.get("streams", []))
                run_ids = [
                    str(item.get("run_id", ""))
                    for item in active
                    if item.get("pipeline") == pipeline_name and item.get("run_id")
                ]
                for run_id in run_ids:
                    try:
                        resp = client.post(
                            f"{worker_url}/agent/stop",
                            json={"pipeline_name": pipeline_name, "run_id": run_id},
                        )
                        resp.raise_for_status()
                        stopped.append(run_id)
                    except Exception as exc:
                        logger.warning(
                            "stop_pipeline_runs: stop failed",
                            extra={
                                "worker": worker_url,
                                "pipeline": pipeline_name,
                                "run_id": run_id,
                                "error": str(exc),
                            },
                        )
        return stopped

    def on_run_complete(self, run_id: str) -> None:
        with self._lock:
            worker_url = self._assignments.pop(run_id, None)
            pipeline_name = self._run_pipelines.pop(run_id, None)
            self._attempts_by_run.pop(run_id, None)
            if worker_url and worker_url in self._health:
                self._health[worker_url]["active_runs"] = max(
                    0, self._health[worker_url]["active_runs"] - 1
                )
            if pipeline_name is not None and pipeline_name not in self._run_pipelines.values():
                self._pipeline_workers.pop(pipeline_name, None)

    def _reap_assignments_for_down_worker(self, worker_url: str) -> None:
        reaped: list[str] = [
            run_id
            for run_id, url in self._assignments.items()
            if url == worker_url
        ]
        for run_id in reaped:
            self._assignments.pop(run_id, None)
            self._attempts_by_run.pop(run_id, None)
            pipeline_name = self._run_pipelines.pop(run_id, None)
            if pipeline_name is None:
                continue
            workers = self._pipeline_workers.get(pipeline_name)
            if workers is not None and worker_url in workers:
                workers.remove(worker_url)
            if pipeline_name not in self._run_pipelines.values():
                self._pipeline_workers.pop(pipeline_name, None)
        if reaped:
            health = self._health.get(worker_url)
            if health is not None:
                health["active_runs"] = max(0, health["active_runs"] - len(reaped))
            logger.warning(
                "Reaped run bookkeeping for down worker",
                extra={"worker": worker_url, "run_ids": reaped},
            )


    def drain_worker(self, worker_url: str) -> dict:
        """Send POST /agent/drain to a registered worker URL."""
        target = worker_url.rstrip("/")
        with self._lock:
            known = {u.rstrip("/") for u in self._health}
        if target not in known:
            raise KeyError(f"Unknown worker URL: {worker_url}")
        with self._agent_client(10) as client:
            resp = client.post(f"{target}/agent/drain")
            resp.raise_for_status()
            return resp.json() if resp.content else {"draining": True}

    def resume_worker(self, worker_url: str) -> dict:
        """Send POST /agent/resume to a registered worker URL."""
        target = worker_url.rstrip("/")
        with self._lock:
            known = {u.rstrip("/") for u in self._health}
        if target not in known:
            raise KeyError(f"Unknown worker URL: {worker_url}")
        with self._agent_client(10) as client:
            resp = client.post(f"{target}/agent/resume")
            resp.raise_for_status()
            return resp.json() if resp.content else {"resumed": True}
