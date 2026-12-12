"""FastAPI application factory with lifespan."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from tram import __version__
from tram.api.routers import (
    ai,
    ai_docs,
    audit,
    auth,
    connectors,
    dlq,
    health,
    internal,
    keys,
    metrics_router,
    mibs,
    pipelines,
    runs,
    schemas,
    stats,
    templates,
    webhooks,
)
from tram.core.config import AppConfig
from tram.core.exceptions import StaleLeaderError
from tram.pipeline.controller import PipelineController
from tram.pipeline.loader import scan_pipeline_dir

logger = logging.getLogger(__name__)

_SPA_STATIC_EXTENSIONS: frozenset[str] = frozenset({
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".svg",
    ".png",
    ".jpg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".json",
    ".txt",
    ".wasm",
})


class SPAStaticFiles(StaticFiles):
    """StaticFiles with SPA index.html fallback for non-asset client routes."""

    @staticmethod
    def _is_traversal_or_invalid(path: str) -> bool:
        if not path:
            return False
        if "\x00" in path or path.startswith(("/", "\\")):
            return True
        parts = path.replace("\\", "/").split("/")
        return ".." in parts

    @staticmethod
    def _is_static_asset_path(path: str) -> bool:
        normalized = path.lstrip("/")
        if normalized.startswith("assets/"):
            return True
        _, ext = os.path.splitext(normalized)
        return ext.lower() in _SPA_STATIC_EXTENSIONS

    async def get_response(self, path: str, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            if self._is_traversal_or_invalid(path) or self._is_static_asset_path(path):
                raise
            return await super().get_response("index.html", scope)

        if response.status_code == 404:
            if self._is_traversal_or_invalid(path) or self._is_static_asset_path(path):
                return response
            return await super().get_response("index.html", scope)
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown."""
    config: AppConfig = app.state.config
    controller: PipelineController = app.state.controller
    worker_pool = getattr(app.state, "worker_pool", None)
    reconciler = getattr(app.state, "reconciler", None)
    batch_reconciler = getattr(app.state, "batch_reconciler", None)

    # ── Startup ────────────────────────────────────────────────────────────
    logger.info("TRAM daemon starting",
                extra={"node_id": config.node_id, "mode": config.tram_mode})

    if config.otel_endpoint:
        try:
            from tram.telemetry.tracing import init_tracing
            init_tracing(service_name=config.otel_service, otlp_endpoint=config.otel_endpoint)
            logger.info("OpenTelemetry tracing initialised",
                        extra={"endpoint": config.otel_endpoint})
        except Exception as exc:
            logger.warning("OTel init failed: %s", exc)

    # Import plugins to trigger registration
    import tram.connectors  # noqa: F401
    import tram.serializers  # noqa: F401
    import tram.transforms  # noqa: F401
    from tram.registry.registry import load_entry_point_plugins

    load_entry_point_plugins()

    # Seed disk pipelines into DB (DB is single source of truth).
    # Disk seed skips pipelines already owned by user (source='api').
    if config.reload_on_start:
        db = getattr(app.state, "db", None)
        for pipeline_config, yaml_text in scan_pipeline_dir(config.pipeline_dir):
            if db is not None:
                existing_source = db.get_pipeline_source(pipeline_config.name)
                if existing_source == "api":
                    logger.debug("Disk seed skipped (user-owned pipeline)",
                                 extra={"pipeline": pipeline_config.name})
                    continue
                db.save_pipeline(pipeline_config.name, yaml_text, source="disk")
                logger.info("Seeded pipeline to DB",
                            extra={"pipeline": pipeline_config.name})

    # Start worker pool before controller so workers are ready to receive runs
    if worker_pool is not None:
        worker_pool.start()
        logger.info("Manager mode: WorkerPool started",
                    extra={"workers": len(worker_pool.healthy_workers())})

    # Start controller — loads pipelines from DB, schedules them
    controller.start()

    if reconciler is not None:
        reconciler.start()
    if batch_reconciler is not None:
        batch_reconciler.start()

    watcher = None
    if config.watch_pipelines:
        try:
            from tram.watcher.pipeline_watcher import PipelineWatcher
            watcher = PipelineWatcher(pipeline_dir=config.pipeline_dir,
                                      controller=controller)
            watcher.start()
            logger.info("Pipeline file watcher started", extra={"dir": config.pipeline_dir})
        except ImportError:
            logger.warning("Pipeline watcher requires watchdog — pip install tram[watch]")
        except Exception as exc:
            logger.warning("Pipeline watcher failed to start: %s", exc)

    logger.info("TRAM daemon ready", extra={"port": config.port})

    yield  # application runs here

    # ── Shutdown ───────────────────────────────────────────────────────────
    logger.info("TRAM daemon shutting down")

    if watcher is not None:
        watcher.stop()

    if reconciler is not None:
        reconciler.stop()
    if batch_reconciler is not None:
        batch_reconciler.stop()

    controller.stop(timeout=config.shutdown_timeout)

    if worker_pool is not None:
        worker_pool.stop()

    db = getattr(app.state, "db", None)
    if db is not None:
        db.close()

    if config.otel_endpoint:
        try:
            from tram.telemetry.tracing import shutdown_tracing
            shutdown_tracing()
        except Exception as exc:
            logger.warning("OTel shutdown failed: %s", exc)

    logger.info("TRAM daemon stopped")


def create_app(config: AppConfig | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    import time

    if config is None:
        config = AppConfig.from_env()

    # Initialise persistence — retry up to 30 s so that PostgreSQL has time to
    # become ready in Kubernetes before we give up and fall back to in-memory.
    db = None
    _db_retry_interval = 5
    _db_max_retries = 6   # 6 × 5 s = 30 s
    for _attempt in range(_db_max_retries):
        try:
            from tram.persistence.db import TramDB
            db = TramDB(url=config.db_url, node_id=config.node_id)
            break
        except Exception as exc:
            from tram.persistence.db import redact_db_text
            safe_exc = redact_db_text(str(exc))
            remaining = _db_max_retries - _attempt - 1
            if remaining > 0:
                logger.warning(
                    "TramDB init attempt %d/%d failed, retrying in %ds: %s",
                    _attempt + 1, _db_max_retries, _db_retry_interval, safe_exc,
                )
                time.sleep(_db_retry_interval)
            else:
                logger.warning(
                    "Could not initialise TramDB after %d attempts: %s"
                    " — run history will be in-memory only",
                    _db_max_retries, safe_exc,
                )
                db = None

    # Initialise alert evaluator
    try:
        from tram.alerts.evaluator import AlertEvaluator
        alert_evaluator = AlertEvaluator(db=db)
    except Exception as exc:
        logger.warning("Could not initialise AlertEvaluator: %s", exc)
        alert_evaluator = None

    # Initialise processed-file tracker (requires DB)
    file_tracker = None
    if db is not None:
        from tram.persistence.file_tracker import ProcessedFileTracker
        file_tracker = ProcessedFileTracker(db=db)

    # Build WorkerPool when running as manager (TRAM_MODE=manager)
    from tram.agent.stats_store import StatsStore
    stats_store = StatsStore(interval=config.stats_interval)

    worker_pool = None
    reconciler = None
    batch_reconciler = None
    kubernetes_service_manager = None
    if config.tram_mode == "manager":
        from tram.agent.worker_pool import WorkerPool
        worker_pool = WorkerPool.from_env(
            manager_url=config.manager_url,
            stats_store=stats_store,
            stats_interval=config.stats_interval,
        )
        if worker_pool is None:
            logger.warning(
                "TRAM_MODE=manager but no workers configured — "
                "set TRAM_WORKER_URLS or TRAM_WORKER_REPLICAS"
            )
    if config.tram_mode in {"standalone", "manager"}:
        from tram.pipeline.k8s_service_manager import KubernetesServiceManager

        kubernetes_service_manager = KubernetesServiceManager(
            mode=config.tram_mode,
            node_id=config.node_id,
            standalone_port=config.port,
            worker_ingress_port=config.worker_ingress_port,
        )

    controller = PipelineController(
        db=db,
        file_tracker=file_tracker,
        node_id=config.node_id,
        worker_pool=worker_pool,
        manager_url=config.manager_url,
        stats_store=stats_store,
        kubernetes_service_manager=kubernetes_service_manager,
        single_stream_placements=config.stream_single_placement,
        queue_manual_runs=config.queue_manual_runs,
        queue_ttl_seconds=config.queue_ttl_seconds,
        stateful_transforms=config.stateful_transforms,
        ha_enabled=config.ha_enabled if config.tram_mode == "manager" else False,
        ha_cluster_key=config.ha_cluster_key,
        ha_lease_ttl_seconds=config.ha_lease_ttl_seconds,
        ha_renew_interval_seconds=config.ha_renew_interval_seconds,
    )
    # Keep manager reference on controller's alert evaluator
    controller.manager._alert_evaluator = alert_evaluator
    if config.tram_mode == "manager" and worker_pool is not None and db is not None:
        from tram.agent.reconciler import BatchReconciler, PlacementReconciler
        reconciler = PlacementReconciler(
            controller=controller,
            worker_pool=worker_pool,
            stats_store=stats_store,
            db=db,
            stats_interval=config.stats_interval,
        )
        batch_reconciler = BatchReconciler(
            controller=controller,
            worker_pool=worker_pool,
            interval=min(config.stats_interval, 10),
        )
        # E.2 (§6.5): a worker down→up transition wakes the batch reconciler's
        # drain loop immediately. The nudge never dispatches itself — run_once
        # stays authoritative; absent wiring degrades to pure interval polling.
        worker_pool.on_health_restored = batch_reconciler.nudge
    # Convenience alias — routers that still reference app.state.manager continue to work
    manager = controller.manager

    # GH #44: /docs, /redoc and /openapi.json are gated behind TRAM_DOCS_ENABLED
    # (default on for development; disable in production to avoid handing over
    # the complete API map to unauthenticated callers).
    docs_enabled = config.docs_enabled
    app = FastAPI(
        title="TRAM",
        description="Trishul Real-time Aggregation & Mediation",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    # Store shared state
    app.state.config = config
    app.state.controller = controller
    app.state.manager = manager          # alias: controller.manager (routers use both)
    app.state.scheduler = controller     # alias: routers that use app.state.scheduler still work
    app.state.db = db
    app.state.alert_evaluator = alert_evaluator
    app.state.worker_pool = worker_pool
    app.state.stats_store = stats_store
    app.state.reconciler = reconciler
    app.state.batch_reconciler = batch_reconciler
    app.state.kubernetes_service_manager = kubernetes_service_manager
    from datetime import datetime
    app.state.started_at = datetime.now(UTC)

    # Add security + rate-limit middleware (outermost = last applied)
    from tram.api.middleware import APIKeyMiddleware, RateLimitMiddleware, SecurityHeadersMiddleware
    if config.rate_limit > 0:
        app.add_middleware(
            RateLimitMiddleware,
            rate_limit=config.rate_limit,
            window_seconds=config.rate_limit_window,
        )
    app.add_middleware(APIKeyMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)

    # GH #44: loud startup warnings about the effective auth posture.
    if not config.api_key and not config.auth_users:
        logger.warning(
            "API authentication is fully disabled — neither TRAM_API_KEY nor "
            "TRAM_AUTH_USERS is set; every /api/* endpoint is open to any "
            "network caller. Set a key (helm .Values.apiKey or "
            "envSecret.TRAM_API_KEY) for any shared/production deployment."
        )
    elif not config.api_key and os.environ.get("TRAM_INTERNAL_AUTH_MODE", "warn").lower() == "enforce":
        logger.warning(
            "TRAM_INTERNAL_AUTH_MODE=enforce is set but TRAM_API_KEY is not — "
            "internal surfaces fall back to browser bearer-token auth; set "
            "TRAM_API_KEY for full machine-key enforcement of /api/internal/*."
        )

    # Global HA standby fencing handler (v1.12.0, GH #68)
    @app.exception_handler(StaleLeaderError)
    async def _stale_leader_handler(request: Request, exc: StaleLeaderError):
        ctrl = getattr(request.app.state, "controller", None)
        leader_id = (
            getattr(ctrl, "leader_id", getattr(ctrl, "_leader_id", None))
            if ctrl is not None
            else None
        )
        return JSONResponse(
            status_code=503,
            content={
                "detail": str(exc),
                "role": "standby",
                "leader_id": leader_id,
            },
        )

    # Register routers
    app.include_router(health.router)
    app.include_router(pipelines.router)
    app.include_router(runs.router)
    app.include_router(webhooks.router)
    app.include_router(metrics_router.router)
    app.include_router(mibs.router)
    app.include_router(schemas.router)
    app.include_router(schemas.config_router)
    app.include_router(auth.router)
    app.include_router(templates.router)
    app.include_router(stats.router)
    app.include_router(connectors.router)
    app.include_router(ai_docs.router)
    app.include_router(ai.router)
    app.include_router(internal.router)
    app.include_router(dlq.router)
    app.include_router(keys.router)
    app.include_router(audit.router)

    # Mount web UI static files (v1.0.7 legacy + v1.12.0 dual-UI coexistence)
    ui_dir = config.ui_dir
    ui_next_dir = getattr(config, "ui_next_dir", "")
    ui_default = getattr(config, "ui_default", "next")
    legacy_ui_enabled = os.environ.get("TRAM_ENABLE_LEGACY_UI", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    has_legacy_ui = bool(ui_dir and os.path.isdir(ui_dir))
    has_next_ui = bool(ui_next_dir and os.path.isdir(ui_next_dir))
    app.state.legacy_ui_enabled = bool(has_legacy_ui and legacy_ui_enabled)

    if ui_default == "next" and has_next_ui:
        @app.get("/", include_in_schema=False)
        async def _ui_root():
            return RedirectResponse(url="/ui/")

        app.mount("/ui", SPAStaticFiles(directory=ui_next_dir, html=True), name="ui")
        app.mount("/ui-next", SPAStaticFiles(directory=ui_next_dir, html=True), name="ui-next")
        logger.info("Web UI (next) mounted as default", extra={"path": "/ui", "dir": ui_next_dir})
        if has_legacy_ui and legacy_ui_enabled:
            app.mount("/ui-legacy", StaticFiles(directory=ui_dir, html=True), name="ui-legacy")
            logger.info("Legacy Web UI mounted", extra={"path": "/ui-legacy", "dir": ui_dir})
    else:
        if has_legacy_ui or has_next_ui:
            default_redirect = "/ui/" if has_legacy_ui else "/ui-next/"

            @app.get("/", include_in_schema=False)
            async def _ui_root():
                return RedirectResponse(url=default_redirect)

        if has_legacy_ui:
            app.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")
            if legacy_ui_enabled:
                app.mount("/ui-legacy", StaticFiles(directory=ui_dir, html=True), name="ui-legacy")
            logger.info("Web UI mounted", extra={"path": "/ui", "dir": ui_dir})
        if has_next_ui:
            app.mount("/ui-next", SPAStaticFiles(directory=ui_next_dir, html=True), name="ui-next")
            logger.info("Web UI (next) mounted", extra={"path": "/ui-next", "dir": ui_next_dir})

    return app
