# TRAM Deployment Guide

## Quick Start

```bash
pip install -e ".[dev]"
tram daemon &
tram pipeline list
curl http://localhost:8765/api/health
```

## Environment Variables

All configuration is via environment variables (12-factor).

| Variable | Default | Description |
|----------|---------|-------------|
| `TRAM_HOST` | `0.0.0.0` | API server bind address |
| `TRAM_PORT` | `8765` | API server port |
| `TRAM_PIPELINE_DIR` | `./pipelines` | Directory scanned for pipeline YAMLs at startup |
| `TRAM_STATE_DIR` | _(empty)_ | Optional shared runtime state root (advanced); most features still use their own explicit directories such as DB, schemas, and MIB stores |
| `TRAM_DB_URL` | _(empty)_ | SQLAlchemy database URL (see below); if empty, uses `TRAM_DB_PATH` |
| `TRAM_DB_PATH` | `~/.tram/tram.db` | SQLite file path (used when `TRAM_DB_URL` is unset) |
| `TRAM_NODE_ID` | hostname | Node identifier stored in run_history for multi-node tracing |
| `TRAM_WORKER_ID` | hostname | Worker agent identifier reported to the manager and `/agent/*` APIs (worker mode only) |
| `TRAM_POD_NAMESPACE` | _(auto-detected)_ | Advanced Kubernetes namespace override used by per-pipeline Service management when service-account/downward-API detection is unavailable |
| `TRAM_SHUTDOWN_TIMEOUT_SECONDS` | `30` | Seconds to drain in-flight runs before forced stop |
| `TRAM_API_URL` | `http://localhost:8765` | Daemon URL used by CLI proxy commands |
| `TRAM_LOG_LEVEL` | `INFO` | Log level: DEBUG, INFO, WARNING, ERROR |
| `TRAM_LOG_FORMAT` | `json` | Log format: `json` or `text` |
| `TRAM_WORKERS` | `1` | Uvicorn worker count |
| `TRAM_HTTP_ACCELERATED` | `0` | Accelerated HTTP runtime (v1.7.0 Pilot A). `1` selects the uvloop event loop + httptools HTTP parser for every in-process server (daemon API, worker agent, webhook ingress); `0` (default) keeps the standard asyncio/h11 runtime, byte-for-byte today's behavior. Requires the optional extra `pip install tram[http_accel]`; if either package is missing the flag is ignored with a WARNING and the default runtime is used (never crashes). The startup line `HTTP runtime: loop=... http=...` reports the runtime that actually engaged — installed dependencies are not assumed active. uvloop is Linux-only; keep `0` on other platforms |
| `TRAM_RELOAD_ON_START` | `true` | Auto-load pipelines from TRAM_PIPELINE_DIR at startup |
| `TRAM_SMTP_HOST` | `localhost` | SMTP host for email alert actions |
| `TRAM_SMTP_PORT` | `587` | SMTP port |
| `TRAM_SMTP_USER` | _(none)_ | SMTP username (optional) |
| `TRAM_SMTP_PASS` | _(none)_ | SMTP password (optional) |
| `TRAM_SMTP_TLS` | `true` | Use STARTTLS (`false` for plain SMTP) |
| `TRAM_SMTP_FROM` | `tram@localhost` | Sender address for alert emails |
| `TRAM_API_KEY` | _(empty)_ | API key for request authentication via the `X-API-Key` header (empty = auth disabled; the legacy `?api_key=` query param was removed) |
| `TRAM_INTERNAL_AUTH_MODE` | `warn` | How internal machine-to-machine surfaces (`/api/internal/*` on the manager, `/agent/*` on workers) treat requests with a missing/invalid key: `off` (pass through, no log), `warn` (log at WARNING, still serve), `enforce` (reject with 401). Default `warn` — flipping to `enforce` in a later phase requires no code changes |
| `TRAM_WEBHOOK_MAX_BODY_BYTES` | `10485760` | Maximum accepted webhook request body size in bytes; oversized payloads are rejected with 413 (v1.4.0) |
| `TRAM_WEBHOOK_PLACEMENT_WINDOW_SECONDS` | `10` | Bounded hold for unmatched webhook paths (v1.6.0, GH #82). After a webhook stream is registered there is a ~5–11 s window where traffic routed to a worker whose placement has not propagated yet would 404; the ingress instead polls for up to this many seconds before 404ing as before. `0` restores the pre-v1.6.0 immediate-404 behavior. Every request is bounded by this window (small poll sleeps, no unbounded blocking), but the ingress is unauthenticated: a path-spray can pin ~10 s of connection residency per request (FD/memory amplification). Front the ingress with a rate limiter — or set the window to `0` — when exposed to untrusted clients |
| `TRAM_AUTH_USERS` | _(empty)_ | Comma-separated `user:password` pairs for browser UI login (v1.0.8); issues 8-hour HMAC session tokens; coexists with `TRAM_API_KEY` |
| `TRAM_AUTH_SECRET` | _(random)_ | Shared HMAC signing secret for session tokens (v1.0.8); **required in cluster mode** — without a shared secret each pod signs tokens independently and cross-pod requests return 401 |
| `TRAM_RATE_LIMIT` | `50` | Max requests per sliding window per IP for `/api/*` (excluding `/api/internal/*`) and `/webhooks/*`; `0` = disabled. Default `50` since v1.4.6 (previously `0` = disabled) — lower it for sensitive surfaces or raise it for high-traffic webhook ingress / multi-tab NOC usage |
| `TRAM_RATE_LIMIT_WINDOW` | `60` | Sliding window in seconds for rate limiting |
| `TRAM_DOCS_ENABLED` | `true` | Serve interactive API docs (`/docs`, `/redoc`, `/openapi.json`). Default `true` for development; **set to `false` in production** so the complete API map is not exposed to unauthenticated callers (v1.4.6, GH #44) |
| `TRAM_TLS_CERTFILE` | _(empty)_ | Path to TLS certificate file for HTTPS |
| `TRAM_TLS_KEYFILE` | _(empty)_ | Path to TLS key file for HTTPS |
| `TRAM_OTEL_ENDPOINT` | _(empty)_ | OTLP gRPC endpoint (e.g. `http://jaeger:4317`) for OpenTelemetry traces |
| `TRAM_OTEL_SERVICE` | `tram` | Service name reported to OTel collector |
| `TRAM_WATCH_PIPELINES` | `false` | Watch `TRAM_PIPELINE_DIR` for YAML changes and auto-reload pipelines |
| `TRAM_MIB_DIR` | `/mibs` | Directory containing the compiled MIB corpus — dual-format since v1.5.0 (pysmi `.py` + tsmi JSON bundles with `manifest.json`/`oid_index.json` sidecars); the `trishul` stack (default since v1.8.0) compiles JSON, the `legacy` escape hatch compiles `.py`. Standard MIBs baked into the Docker image at build time (v1.0.3) |
| `TRAM_MIB_SOURCE_DIR` | sibling `mib-sources` beside `TRAM_MIB_DIR` | Directory containing persisted raw ASN.1 MIB source files uploaded/downloaded at runtime; used for local dependency resolution during later compiles |
| `TRAM_MIB_BUNDLED_SOURCE_DIR` | `/mib-sources` | Read-only bundled ASN.1 MIB source directories consulted during compile/dependency resolution; separate multiple paths with the OS path separator |
| `TRAM_SNMP_STACK` | `trishul` | SNMP library stack (v1.5.0, GH #72; **default flipped to `trishul` in v1.8.0** — byte-identical outputs, 31× GET / 1.26× walk-1000): `trishul` (trishul-smi / trishul-snmp, default) \| `legacy` (pysnmp — the explicit escape hatch, available through the v1.8.x releases; removed in v1.9.0). During the escape-hatch period **both stacks must be installed** (`tram[snmp]` ships both). Manager and every worker must set the same value; an invalid value is a startup error (no silent fallback) |
| `TRAM_SNMP_METRIC_PATTERNS` | _(empty)_ | Comma-separated, case-sensitive globs (v1.4.5, GH #35) that force `snmp_poll` INTEGER fields to classify as metrics when `classify: true` — the exception layer, winning over label patterns and MIB enums. Pipeline-level `metric_patterns` and the env var EXTEND — never replace — the code defaults (there are none for metrics). Unlisted INTEGER fields default to metrics |
| `TRAM_SNMP_LABEL_PATTERNS` | _(empty)_ | Comma-separated, case-sensitive globs (v1.4.5, GH #35) that force `snmp_poll` INTEGER fields to classify as labels when `classify: true`. Pipeline-level `label_patterns` and this env var EXTEND — never replace — the code defaults (`*Id`, `*ID`, `*Index`, `*Port`). `*Vdom` was removed from the defaults (deployment-specific Fortigate vocabulary) — Fortigate pipelines relying on the old default must add it explicitly here or via `label_patterns` |
| `TRAM_SCHEMA_DIR` | `/schemas` | Directory containing serialization schema files (`.proto`, `.avsc`, `.asn`, etc.); managed via `POST /api/schemas/upload` (v1.0.3) |
| `TRAM_SCHEMA_REGISTRY_URL` | _(empty)_ | Base URL of an external Confluent-compatible schema registry; enables `/api/schemas/registry/*` proxy and serves as the default `schema_registry_url` for Avro/Protobuf serializers (v1.0.4) |
| `TRAM_SCHEMA_REGISTRY_USERNAME` | _(empty)_ | Basic-auth username for the external schema registry; used as default when not set in pipeline YAML (v1.0.4) |
| `TRAM_SCHEMA_REGISTRY_PASSWORD` | _(empty)_ | Basic-auth password for the external schema registry; used as default when not set in pipeline YAML (v1.0.4) |
| `TRAM_UI_DIR` | `/ui` | Directory containing built legacy `tram-ui` static assets; set to empty string (alongside `TRAM_UI_NEXT_DIR`) to disable static UI serving without rebuilding the image (v1.0.8) |
| `TRAM_UI_NEXT_DIR` | `/ui-next` | Directory containing built `tram-ui-next` React/TypeScript static assets; set to empty string to disable the new UI mount (v1.12.0) |
| `TRAM_UI_DEFAULT` | `next` | Default web UI served at `/ui/`: `next` (serves `ui-next` at `/ui/` and `/ui-next/`) \| `legacy` (instant zero-rebuild rollback serving legacy at `/ui/` and `ui-next` at `/ui-next/`) (v1.12.0). As of v1.14.0, the `/ui-legacy/` mount is opt-in via `TRAM_ENABLE_LEGACY_UI=true` |
| `TRAM_ENABLE_LEGACY_UI` | `false` | Mount the deprecated legacy Vue/vanilla UI at `/ui-legacy/` and surface the admin-only Classic UI link (v1.14.0). Default `false`; set to `true` only when rollback/classic UI access is needed |
| `TRAM_TEMPLATES_DIR` | `/tram-templates` | Directory containing bundled pipeline templates served by `/api/templates` (v1.1.0) |
| `TRAM_AI_PROVIDER` | `anthropic` | AI assist provider: `anthropic` \| `openai` \| `bedrock` |
| `TRAM_AI_API_KEY` | _(empty)_ | API key/token for AI assist; empty disables AI endpoints in practice |
| `TRAM_AI_MODEL` | provider default | Optional AI model override; defaults to `claude-haiku-4-5-20251001`, `gpt-4o-mini`, or `us.anthropic.claude-sonnet-4-6` depending on provider |
| `TRAM_AI_BASE_URL` | _(empty)_ | Optional base URL override for the selected provider endpoint (for example an OpenAI-compatible gateway, Anthropic-compatible endpoint, or Bedrock proxy) |
| `TRAM_AI_ALLOWED_BASE_URLS` | _(empty)_ | Optional comma-separated allowlist of base URL prefixes accepted by `POST /api/ai/config` (v1.4.1). Entries and submitted URLs are normalized (scheme + host lowercased, trailing slashes stripped) and matched by origin + directory boundary; when unset, no allowlist restriction applies. When set, the **effective** endpoint must be allowlisted at call time too: `base_url` if configured, else the provider's fixed default endpoint (`https://api.anthropic.com` / `https://api.openai.com/v1`; bedrock has no fixed default and requires an allowlisted `base_url`). Scheme enforcement is always on: `base_url` must be `https`, except `http` for loopback/private-range hosts (local Ollama/LiteLLM) — rejected at config save and at call time |
| `TRAM_AI_AUDIT` | `1` | AI usage audit (v1.4.1). Per-call `tram.ai` log lines (mode, client host, provider, model, tokens in/out when reported, duration, outcome) are always emitted; `1` (default) also appends one row per AI call to the `ai_usage` table (`id`, `ts`, `mode`, `client`, `provider`, `model`, `tokens_in`, `tokens_out`, `ok`). `0` disables only the DB rows. An unrecognized value is logged at WARNING and fails open (feature ON) |
| `TRAM_MODE` | `standalone` | Deployment mode: `standalone` \| `manager` \| `worker` (v1.2.0) |
| `TRAM_WORKER_URLS` | _(empty)_ | Explicit comma-separated worker agent URLs; when set, manager uses this list instead of replica-based headless DNS discovery (v1.2.0) |
| `TRAM_WORKER_REPLICAS` | `0` | Number of worker StatefulSet replicas used for headless-DNS discovery; `0` disables replica-based discovery (set on manager pod, v1.2.0) |
| `TRAM_WORKER_SERVICE` | `tram-worker` | Headless Service name used to build worker DNS addresses (v1.2.0) |
| `TRAM_WORKER_NAMESPACE` | `default` | Kubernetes namespace where worker pods run (v1.2.0) |
| `TRAM_WORKER_PORT` | `8766` | Port that worker pods listen on (v1.2.0) |
| `TRAM_WORKER_INGRESS_PORT` | `8767` | Public ingress port on worker pods for `/webhooks/*` push traffic (v1.3.0) |
| `TRAM_MANAGER_URL` | `http://localhost:8765` (standalone) / _(empty)_ (manager, worker) | Manager base URL used for run-complete callbacks (v1.2.0). Since v1.6.0 (GH #81) standalone mode defaults to `http://localhost:8765` when unset, so run-history rows are never silently dropped (an explicit value — including a remote manager in a hybrid setup — always wins). Manager and worker modes are never defaulted: their manager is remote, and a worker defaulting to localhost would post its own callbacks to itself |
| `TRAM_DATA_DIR` | `/data` | Base directory for worker-synced schemas and custom MIBs in worker mode; if overridden, keep `TRAM_SCHEMA_DIR` and `TRAM_MIB_DIR` under the same root |
| `TRAM_STATS_INTERVAL` | `30` | Seconds between worker periodic stats reports; also controls `PlacementReconciler` tick interval (`min(TRAM_STATS_INTERVAL, 10)s`) and stale-slot threshold (`3 × interval`) (v1.3.0) |
| `TRAM_STREAM_SINGLE_PLACEMENT` | `1` | Durable placement for count=1 streams (v1.4.0, GH #17). `1` (default) routes count=1 stream dispatch through the broadcast-placement machinery: every dispatch produces a persisted 1-slot placement row, so manager-restart adoption, worker-death recovery, and stale-config detection are reconciler-driven. `0` keeps the legacy count=1 single-dispatch path (stream tracked in manager memory only). Rollback is `0` + manager restart; placement rows already created keep working under either value because the placement machinery is flag-independent |
| `TRAM_STREAM_FLUSH_RECORDS` | `500` | Record threshold for the stream micro-batch sink flush (v1.6.0, GH #78). Stream pipelines buffer records and flush to sinks per batch (mirroring kafka `max_poll_records`) instead of one serialized sink write per message — the per-message write was the dominant stream cost (~0.5–1 ms/record vs 5–12 µs/record on the batch path). `1` restores the pre-v1.6.0 per-message flush. Per-pipeline `stream_flush_records` overrides this |
| `TRAM_STREAM_FLUSH_INTERVAL_SECONDS` | `1.0` | Flush interval for the stream micro-batch sink flush (v1.6.0, GH #78) — the bounded end-to-end latency budget. Buffered records are flushed when the oldest record has waited this long, even if `TRAM_STREAM_FLUSH_RECORDS` has not been reached. Lower it to shrink crash/latency windows, raise it for fewer, larger sink writes. `0` disables the interval trigger. Per-pipeline `stream_flush_interval_s` overrides this |
| `TRAM_QUEUE_MANUAL_RUNS` | `1` | Queue manual runs on no-capacity (v1.4.0, GH #21). `1` (default): a manual run triggered when no healthy worker exists is durably queued (survives manager restarts) and dispatched automatically when capacity returns; `POST /api/pipelines/{name}/run` returns **202** `{"status":"queued","run_id","expires_at"}` and the pipeline shows status `queued`. `0` keeps the legacy fail-fast (`No healthy workers available for dispatch` → `error`). An unrecognized value is logged at WARNING and fails open (feature ON). Rollback is `0` + manager restart; residual `queued_runs` rows are inert while the flag is off |
| `TRAM_QUEUE_TTL_SECONDS` | `900` | How long a queued manual run waits for capacity before it expires to a `FAILED` run-history row (`no worker capacity within N minutes — queued run expired`) and the pipeline flips to `error` (v1.4.0, GH #21). The absolute `expires_at` clock keeps running across manager restarts, so a request queued before a long manager downtime expires truthfully at the first drain pass instead of silently running stale YAML |
| `TRAM_STATEFUL_TRANSFORMS` | `1` | Stateful transforms (v1.4.0, F.1 — `counter_delta` and `window_aggregate`). `1` (default) enables the `counter_delta` and `window_aggregate` transforms, their durable per-pipeline state blob (the `transform_state` table in standalone mode, the internal `/api/internal/transform-state/{pipeline}` endpoints in worker mode), and the `state_persist_interval_s` stream persistence knob. `0` disables stateful transforms: pipelines using them fail validation with "stateful transforms disabled", the internal endpoints 404, and the manager-side dispatch guard is inert. An unrecognized value is logged at WARNING and fails open (feature ON). Rollback is `0` (immediate — no worker restart needed; the endpoints and guard vanish and offending pipelines go to `error` with a truthful message); `DROP TABLE transform_state` is optional cleanup. The SNMP source's `_snmp_widths` record field is additive and ignored by older stacks |
| `TRAM_STATE_MAX_BYTES` | `20971520` | Maximum accepted transform-state blob size in bytes for the internal `PUT /api/internal/transform-state/{pipeline}` (F.1 §3.2b); oversized blobs are rejected with 413. Default 20 MiB ≈ 8× the design's ~2.5 MB / 50k-key `counter_delta` bound, leaving headroom for `window_aggregate` group/window state without letting a runaway blob inflate the `transform_state` DB row unbounded |
| `TRAM_DLQ_SPOOL_DIR` | `~/.tram/dlq-spool` (worker mode: `<TRAM_DATA_DIR>/dlq-spool`, i.e. `/data/dlq-spool` in the Helm chart) | Local directory where DLQ envelopes are spooled when the DLQ sink write itself fails (v1.4.7, GH #55). Spooled JSON envelopes can be re-fed to the DLQ manually; a failure to even spool is counted in metrics and logged as ERROR — DLQ records are never silently dropped. In worker mode the default resolves under `TRAM_DATA_DIR` so envelopes land on the mounted data volume (`/data` in the chart) instead of the container overlay; the Helm chart value `worker.dlqSpoolDir` sets it explicitly |
| `TRAM_WORKER_JOURNAL_PATH` | `/var/lib/tram/worker/journal.db` | Worker journal file (v1.8.0, V18-01 §4) — one stdlib-`sqlite3` journal per worker at this frozen path, WAL, `synchronous=FULL`, mode 0600, bounded by quota with admission headroom. Dedicated PVC mount (`worker.journal.persistence.enabled` in the chart), separate from the `/data` asset volume |
| `TRAM_WORKER_JOURNAL_QUOTA_MB` | `512` | Worker journal quota (v1.8.0 §9, frozen). Admission fails closed when the journal is within headroom of the quota (`journal unavailable/full` → 503 admission closed) |
| `TRAM_WORKER_JOURNAL_HEADROOM_MB` | `64` | Worker journal admission headroom (v1.8.0 §9, frozen) — the free-space margin that triggers closed admission before the quota is actually hit |
| `TRAM_WORKER_JOURNAL_AUDIT_RETENTION_S` | `604800` | Worker journal audit retention (v1.8.0 §9, frozen) — bounds acked completion/outbox history; **unacked** completions are never swept. Authorization validity (max TTL + skew, ~10 min) always outruns both retention windows |
| `TRAM_WORKER_JOURNAL_REPLAY_RETENTION_S` | `86400` | Worker journal replay retention (v1.8.0 §9, frozen) — bounds resolved revocation tombstones; **unresolved** tombstones are never swept |
| `TRAM_JOURNAL_GC_INTERVAL_SECONDS` | `300` | Interval in seconds between periodic worker journal terminal-attempt garbage-collection sweeps (v1.14.0) |
| `TRAM_ALLOW_PRIVATE_TARGETS` | `false` | Opt-in to allow outbound webhook, AI provider, and connector URL validation to target private/loopback/link-local IP ranges (default `false`: `PinnedIPTransport` and SSRF checks fail closed against private/metadata IPs and DNS rebinding) |
| `TRAM_AUTH_TOKEN_TTL_S` | `300` | Start-authorization token TTL (v1.8.0 §4, frozen). The manager mints HMAC tokens carried on `/agent/run` dispatches; the worker validates signature, `worker_session`, clock skew, expiry, and the TTL cap |
| `TRAM_AUTH_MAX_TTL_S` | `600` | Maximum start-authorization TTL (v1.8.0 §4, frozen). Key-rotation overlap = max TTL + clock skew (605 s at defaults) |
| `TRAM_AUTH_CLOCK_SKEW_S` | `5` | Start-authorization clock-skew tolerance (v1.8.0 §4, frozen) — a token whose `issued_at` is in the future beyond this window is rejected |
| `TRAM_AUTH_SESSION_SECRET` | _(empty)_ | Manager↔worker session secret for start-authorization tokens (v1.8.0 §4). Bootstrap/fallback **only**: the `/agent/handshake` exchange mints a fresh secret at runtime and rotates it (previous secret stays valid for max-TTL + skew). Pre-share it so dispatches work before the first handshake; empty ⇒ no manager can mint a valid token until a handshake occurs. Generate with `openssl rand -base64 32` |
| `TRAM_WORKER_LEGACY_ADMIT` | `auto` | Legacy-admit rollback bridge (v1.8.0 §5, frozen). `auto` (default): a dispatch carrying no `authorization` field is accepted exactly as today with an explicit `legacy` marker and **no fencing claimed** — keeps v1.7 managers dispatching during rollout. `off`: such dispatches are rejected with 400 (authorized dispatches are unaffected). Never force v1.8 guarantees for legacy dispatches |
| `TRAM_SOURCE_BRIDGE_MAX_BYTES` | `16777216` | Internal source→executor bridge queue budget, payload bytes (v1.8.0 §9, frozen) — bounds mqtt / websocket / nats / prometheus_rw / syslog-TCP and AMQP bridges. Overflow pauses cooperative intake or is rejected explicitly (webhook router 503). AMQP overflow fails its consumer without blocking the I/O thread; manual-ack deliveries requeue, while auto-acked overflow is reported as unreplayable loss. AMQP also requires positive broker prefetch |
| `TRAM_SOURCE_BRIDGE_MAX_COUNT` | `10000` | Internal source→executor bridge queue budget, item count (v1.8.0 §9, frozen) |
| `TRAM_TRANSFORM_MAX_STATE_BYTES` | `67108864` | Transform-state storage budget, serialized bytes (v1.8.0 §9, frozen) — a state write over the budget is REJECTED at the write with the reason (never silently truncated or evicted). Complements the PUT body cap `TRAM_STATE_MAX_BYTES` (20 MiB): that caps the HTTP body, this caps what may actually be stored. `0` disables |
| `TRAM_TRANSFORM_MAX_CARDINALITY` | `1000000` | Transform-state storage budget, top-level state keys (v1.8.0 §9, frozen) — counter/window identities; a write over the budget is REJECTED with the reason (never silently evicted). `0` disables |
| `TRAM_RPC_CONNECT_TIMEOUT_S` | `5` | Manager→worker RPC TCP/TLS connect deadline (v1.8.0 §9, frozen) — a hung connect cannot consume the whole read budget |
| `TRAM_RPC_READ_TIMEOUT_S` | `10` | Manager→worker RPC read deadline (v1.8.0 §9, frozen) — matches the dispatch client timeout; applied to dispatch/status/query agent calls |
| `TRAM_RPC_MAX_CONCURRENCY` | `32` | Ceiling on concurrent manager→worker RPC calls (v1.8.0 §9, frozen) — health-probe and status fan-out probe in bounded waves on fleets larger than the cap |
| `TRAM_QUEUE_MAX_COUNT` | `1000` | Queued-run admission budget, active rows (V18-08, plan F invariant 7) — a manual run whose enqueue would exceed the ceiling is rejected with an explicit reason (never silently dropped). `0` disables |
| `TRAM_QUEUE_MAX_BYTES` | `67108864` | Queued-run admission budget, total queued YAML bytes (V18-08, plan F invariant 7) — the incoming snapshot counts toward the total; exceedance rejects the enqueue with an explicit reason. `0` disables |
| `TRAM_AUDIT_RETENTION_DAYS` | `30` | Run/audit history retention (v1.8.0 §9, frozen) — `run_id` values stay resolvable against run history until audit retention expires |
| `TRAM_DRAIN_TIMEOUT_S` | `30` | Cooperative drain timeout (v1.8.0 §9, frozen) — the single source for the one monotonic deadline of the drain state machine (matches the 30 s cooperative drain / 45 s pod grace gate); no independent second timeout |

### SNMP library stack (v1.5.0, GH #72)

`TRAM_SNMP_STACK` defaults to `trishul` as of v1.8.0 (the flip — all upstream
blockers closed at the shipped pins, outputs byte-identical, 31× GET / 1.26×
walk-1000; evidence: `docs/snmp-polling-performance.md`). Deployments that
never set the flag switch stacks on the v1.8.0 upgrade; to stay on pysnmp, set
`legacy` explicitly — the escape hatch is available through the v1.8.x
releases, and the legacy stack is removed in v1.9.0. During the
escape-hatch period **both**
stacks must be installed on every plane (`tram[snmp]` pins pysnmp/pyasn1
**and** `trishul-smi==0.5.3` / `trishul-snmp[v3]==0.6.2`), because the flag
is read at startup and rollback is a redeploy with the other value.
Manager/worker mismatch handling: a mismatched rolling upgrade does **not**
fail at startup — the manager logs a WARNING (once per worker) when a
worker's reported stack differs from its own, and a mixed fleet can serve one
stack's MIB artifacts (`.py` vs `.json`) to the other's consumers, so align
the value across every plane. An invalid value is still a startup error
(no silent fallback).

### Database backends (v0.7.0)

```bash
# SQLite (default — zero config)
# TRAM_DB_URL not set; uses ~/.tram/tram.db

# SQLite at a custom path
TRAM_DB_URL=sqlite:////data/tram.db

# PostgreSQL (requires pip install tram[postgresql])
TRAM_DB_URL=postgresql+psycopg2://tram:secret@postgres:5432/tramdb

# MySQL / MariaDB — v1.7 legacy URL, UNSUPPORTED in v1.8.0 (see below)
# TRAM_DB_URL=mysql+pymysql://tram:secret@mysql:3306/tramdb
```

**MySQL disposition (v1.8.0, frozen).** v1.7 documented a MySQL deployment
option, but **v1.8.0 supports SQLite and PostgreSQL only**. A v1.8 manager
started with a MySQL `TRAM_DB_URL` fails closed at startup with an explicit
unsupported-dialect message (the frozen v1.8.0 DDL is not valid on MySQL: no
`TEXT PRIMARY KEY` without key length, no `INSERT … ON CONFLICT DO NOTHING`),
and no third-dialect branch is added. **Migrate to PostgreSQL before upgrading
to v1.8.0** — dump and reload the run history / pipeline tables (or point the
chart's `postgresql.enabled` subchart at the migrated data) as part of the
upgrade runbook.

Schema migrations run automatically at startup: `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE ADD COLUMN` guards handle upgrades from v0.6.0 databases.

**Production recommendation (GH #51):** SQLite is for development and small-scale,
single-writer deployments. At production scale use **PostgreSQL** — the Helm chart ships a
Bitnami PostgreSQL subchart (`postgresql.enabled=true`, see the [PostgreSQL subchart
section](#postgresql-subchart-v108)) or point `TRAM_DB_URL` at a managed database via
`envSecret`. Concurrency caveat: the SQLite connection is opened with
`check_same_thread=False`; since v1.4.8 every SQLite connection gets a 30s busy timeout
(`PRAGMA busy_timeout`), so transient `database is locked` contention retries for up to
30s instead of failing fast. Treat SQLite as a single-writer store and move to PostgreSQL
when multiple writers or sustained throughput are expected.

### Standalone stream observability (v1.6.0, GH #81)

Single-topology stream runs are visible in run history with in/out/error
counts: each stats tick that closes a segment with activity records one
`SUCCESS` row carrying that segment's DELTA counts (`<run_id>-seg<N>`), and
the stream's stop (or crash) always records a final lifecycle row under the
stream's own `run_id` — `SUCCESS` on a clean stop, `FAILED` with the crash
text on an exception. Quiet segments produce no row, and a single lifecycle
stops producing periodic rows after 500 rollups, so a long-lived stream cannot
spam run history (live dashboard stats continue regardless). The sum of all
rows equals the lifecycle totals, keeping `/api/stats` aggregations correct.
Segment cadence follows `TRAM_STATS_INTERVAL`.

## Manager + Worker Mode (v1.2.0)

TRAM supports a split deployment where a single **manager** pod owns all scheduling, the database, and the UI, while one or more **worker** pods execute pipelines and return results.

| Mode | `TRAM_MODE` | Role |
|------|-------------|------|
| Standalone | `standalone` (default) | All-in-one: scheduler + DB + executor + UI on one pod |
| Manager | `manager` | Owns scheduling, DB writes, UI; dispatches run requests to workers |
| Worker | `worker` | Stateless executor; no DB, no scheduler, no UI; listens on `:8766` for `/agent/*` and `:8767` for `/webhooks/*` |

### Manager pod

```bash
TRAM_MODE=manager
TRAM_WORKER_REPLICAS=3
TRAM_WORKER_SERVICE=tram-worker        # headless Service name
TRAM_WORKER_NAMESPACE=default
TRAM_WORKER_PORT=8766
TRAM_DB_URL=postgresql+psycopg2://tram:secret@postgres:5432/tramdb
```

The manager dispatches `POST /agent/run` to each worker using Kubernetes headless DNS:
`<service>-N.<service>.<namespace>.svc.cluster.local:<port>`

Alternatively, set `TRAM_WORKER_URLS` to an explicit comma-separated list of worker agent URLs and the manager will use that list instead of headless-DNS discovery.

### Worker pod

```bash
TRAM_MODE=worker
TRAM_MANAGER_URL=http://tram:8765      # manager Service DNS or ClusterIP
TRAM_WORKER_PORT=8766                  # internal agent API
TRAM_WORKER_INGRESS_PORT=8767          # public webhook ingress
```

Workers only need `tram[worker,kafka,snmp,...]` — the `manager` extra (apscheduler, sqlalchemy) is not installed. Since v1.6.0 (GH #79) the worker image bakes in the **full serializer set** (`avro`, `protobuf`, `protobuf_ser`/grpcio-tools, `asn1`, `msgpack_ser`, `parquet`), so every serializer the `/api/plugins` registry advertises works in-cluster with no `pip install` staging.

### Helm: manager.enabled=true

```yaml
manager:
  enabled: true
  persistence:
    enabled: true
    existingClaim: ""

worker:
  replicas: 3
  ingressPort: 8767
  ingressService:
    enabled: true
    type: NodePort
    nodePort: 30002
  resources:
    requests: {cpu: 200m, memory: 256Mi}
    limits:   {cpu: 1000m, memory: 1Gi}
```

This creates:
- `manager-statefulset.yaml` — single-replica StatefulSet for the manager pod
- `manager-headless-service.yaml` — headless Service for stable manager DNS / StatefulSet identity
- `worker-statefulset.yaml` — StatefulSet for worker pods
- `worker-headless-service.yaml` — headless Service for stable DNS
- `worker-ingress-service.yaml` — published Service for worker `/webhooks/*` ingress on `:8767`
- `service-ui.yaml` — optional separate Service for the web UI

If you are upgrading from the older manager `Deployment`, set `manager.persistence.existingClaim` to reuse the current manager PVC instead of provisioning a new one.

**Upgrading from standalone (`--reuse-values`):** topology wiring is authoritative
in manager/worker pods. `TRAM_NODE_ID`, `TRAM_MODE`, `TRAM_MANAGER_URL`,
`TRAM_WORKER_*`, and the `/data` directory vars (`TRAM_SCHEMA_DIR`,
`TRAM_MIB_DIR`, `TRAM_DATA_DIR`, `TRAM_DLQ_SPOOL_DIR`) are always computed by the
chart, and a `values.env` entry with one of those names is **dropped** for
manager/worker pods instead of being merged (the same drop applies to
`envSecret` entries with those names, which render after the topology wiring).
In particular a
`TRAM_MANAGER_URL=http://localhost:8765` set via `values.env` for the standalone
topology no longer leaks into worker pods after
`helm upgrade --reuse-values --set manager.enabled=true` (previously the duplicate
env name let the stale value win and workers posted run-complete/pipeline-stats
callbacks to themselves). Remove any such stale `env.TRAM_MANAGER_URL` override
from your values — the chart now derives the callback URL from the manager
Service. Standalone mode is unchanged: there `values.env` is the only source for
`TRAM_MANAGER_URL` (the v1.6.0 GH #81 code default applies when unset).

### Worker image

```dockerfile
# Build with Dockerfile.worker (no UI assets, no manager deps)
docker build -f Dockerfile.worker -t trishul-ram-worker:latest .
```

The worker image exposes port `8766` for the internal agent API and port `8767` for ingress-only webhook traffic. Kubernetes liveness/readiness probes stay on `/agent/health` over port `8766`.

**Serializer coverage (GH #79):** the worker image installs every serializer extra — `avro` (fastavro), `protobuf` + `protobuf_ser` (grpcio-tools — the serializer compiles `.proto` files at runtime on the worker), `asn1`, `msgpack_ser`, and `parquet` (pyarrow). Pipelines using msgpack (fastest measured format), Parquet, Avro, ASN.1, or protobuf run with zero staging. The pyarrow addition costs roughly **+100 MB** on the worker and standalone images.

### Worker agent endpoints

| Method | Port | Path | Description |
|--------|------|------|-------------|
| `GET` | `8766` | `/agent/health` | Composite liveness & readiness snapshot — returns `200` (or `503` if ingress is dead) with `ok`, `ready`, `worker_id`, `active_runs`, `session_id`, `running_pipelines`, `ingress_up`, `admission_state`, `journal_state`, `draining`, and `clock_admitting` |
| `GET` | `8766` | `/agent/ready` | Readiness probe — returns `200` when admitting and healthy, `503` otherwise (`ready`, `admission_state`, `draining`, `ingress_up`, `journal_state`, `journal_healthy`, `clock_admitting`, `clock_skew_detected`) |
| `POST` | `8766` | `/agent/journal/recover-clock` | Machine-authenticated recovery from a worker journal clock-lowering wedge (v1.14.0); advances `session_epoch` and returns updated `watermark` status |
| `GET` | `8766` | `/agent/status` | Lists active batch and stream runs |
| `POST` | `8766` | `/agent/run` | Start a pipeline run (batch or stream) |
| `POST` | `8766` | `/agent/stop` | Signal a stream run to stop |
| `POST` | `8767` | `/webhooks/{path}` | Ingress-only webhook receiver for push-HTTP sources |
| `POST` | `8765` | `/api/internal/run-complete` | _(manager)_ Receive run result callback from worker |
| `POST` | `8765` | `/api/internal/pipeline-stats` | _(manager)_ Receive periodic stats from worker; batch completion sends one final report with `is_final: true` before run-complete |

## API Key Authentication (v1.0.0)

Set `TRAM_API_KEY` to a secret string to require authentication on all `/api/*` endpoints.
Clients must pass the key via the `X-API-Key` header:

```bash
curl -H "X-API-Key: $TRAM_API_KEY" http://localhost:8765/api/pipelines
```

Exempt paths (no key needed): `/api/health`, `/api/ready`, `/agent/health`, `/metrics`, `/webhooks/*`, `/ui/*`, `/`

When `TRAM_API_KEY` is empty (default), all requests pass through without authentication.

> Rate limiting is **not** an auth mechanism: `TRAM_RATE_LIMIT` (default 50 per window)
> applies to `/api/*` and `/webhooks/*` for every client IP regardless of the auth
> posture above. `/api/internal/*` is exempt — worker callbacks carry the machine key
> and a 429 has no retry, so throttling that surface would reintroduce lost-run
> failures (GH #47).
>
> **Multi-tab / NOC usage:** the web UI polls roughly once per open tab (~18 requests/min
> per tab), so several operators with multiple tabs can exceed the default 50/window from
> one egress IP. Raise `TRAM_RATE_LIMIT` (or set it to `0` for trusted networks) when the
> UI reports "Too Many Requests" for NOC/multi-tab usage.
>
> **SSRF, secret masking & HA fencing (v1.14.0):** Outbound alert webhooks and AI
> provider HTTP calls use fail-closed DNS/IP pinning (`PinnedIPTransport`), resolving
> hostnames and connecting directly to the validated IP so DNS rebinding cannot reach
> private, loopback, link-local, or cloud-metadata ranges unless `TRAM_ALLOW_PRIVATE_TARGETS=true`.
> Pipeline YAML read endpoints apply fail-closed secret masking by default, and
> `?reveal_secrets=true` requires the `admin` role (`403` for non-admins). Bedrock AI
> configuration validates model IDs before persistence and invocation. Under Manager HA,
> leader leases use DB-server clocks rather than local wall clocks, and standby managers
> reject mutating and `/api/internal/*` requests with HTTP `503` (`Retry-After: 2`,
> `X-Tram-Standby: true`).

### Internal machine-to-machine surfaces (`/api/internal/*`, `/agent/*`)

The manager's `/api/internal/*` endpoints (worker run-complete/stats callbacks) and the
worker agent `/agent/*` endpoints are authenticated with the **same** `TRAM_API_KEY`.
K8s probe paths (`/api/health`, `/api/ready`, `/agent/health`) are always exempt and never
need a key, regardless of the mode below.

`TRAM_INTERNAL_AUTH_MODE` controls how those internal surfaces treat a missing/invalid key:

| Mode | Behavior |
|------|----------|
| `off` | Pass through with no check and no log |
| `warn` (default) | Log a WARNING (path + client) and still serve the request |
| `enforce` | Reject with 401 — requires `TRAM_API_KEY` to be set on the server |

**Rollout order (non-breaking):** deploy workers first (workers now send `X-API-Key` on
every run-complete/stats callback automatically when `TRAM_API_KEY` is set on the worker),
then set `TRAM_INTERNAL_AUTH_MODE=warn` and watch the WARNING logs for clients that still
miss the key, then flip to `enforce`. The default is `warn`, so nothing 401s a working
deployment at any point in this sequence.

**Observe before enforce (v1.8.1):** scrape `/metrics` on the manager and every
worker process. `tram_internal_auth_total{mode,verdict,action}` counts exactly one
authentication decision per non-exempt internal request when authentication is
configured and mode is `warn` or `enforce`:

| Verdict | Warn action | Enforce action |
|---------|-------------|----------------|
| `valid` | `allowed` | `allowed` |
| `missing` | `warned` | `rejected` |
| `invalid` | `warned` | `rejected` |

These are bounded labels; credentials, paths and worker IDs are never labels.
`missing` means an absent/empty machine-key header, or absent/empty Authorization
header in bearer-only deployments. A nonempty malformed Authorization header is
`invalid`. When a machine key is configured, internal requests use that key;
a bearer token does not substitute for it. Counts describe the authentication
decision, not the downstream HTTP result. Probes, `/metrics`, non-internal paths,
`off` and completely disabled authentication produce no increments. Counters are
process-local, reset on restart, and require `prometheus_client`; scrape every pod
and use `increase`, accounting for restarts and gaps. Absent series or zero misses
alone do not prove callers are exercising the channel; check allowed traffic too.

Record a representative observation window including scheduled/manual runs,
worker restart, drain and recovery. For example, inspect
`sum by (verdict) (increase(tram_internal_auth_total{mode="warn",action="warned"}[1h]))`
and the corresponding `action="allowed"` traffic across manager and workers.
Correlate unexplained misses with WARNING logs (path/client), repair callers, and
require zero unexplained misses before changing mode. Record duration, scrape
coverage, exclusions and result. Flip the target deployment to `enforce`, restart
processes to reload configuration, verify probe health and normal runs, and watch
`sum by (verdict) (increase(tram_internal_auth_total{mode="enforce",action="rejected"}[1h]))`
for unexpected rejections. Enforce rejection does not emit the warn-mode log.

**Rollback:** restore `TRAM_INTERNAL_AUTH_MODE=warn` in the deployment configuration
and restart affected manager/worker processes; verify successful callbacks and
worker operations, then investigate new `warned` increments. Keep keys and network
restrictions in place. Rollback permits invalid callers again, so record the reason
and exposure window. This software release does not change the default or supply
production observation evidence.

**Without a machine key (`auth_users`-only deployments):** internal surfaces fall back to
the browser Bearer-token check with the same mode knob — `enforce` closes `/api/internal/*`
to callers without a valid session token even though `TRAM_API_KEY` is unset (v1.4.6, GH #44).
`warn` still logs-and-serves so the rollout sequence above remains non-breaking. Setting
`enforce` without a `TRAM_API_KEY` logs a loud startup warning.

**Fail-closed guidance:** if `TRAM_API_KEY` is unset and `TRAM_AUTH_USERS` is also unset,
authentication is entirely disabled (the daemon logs a loud startup warning) — anyone with
network reach can call `/api/*`, `/api/internal/*`, and `/agent/*`. Production
deployments must set a real secret (not the old committed `tram-internal-2026` default) via
the `apiKey` Helm value or `envSecret.TRAM_API_KEY`, and set `TRAM_INTERNAL_AUTH_MODE=enforce`
after the rollout window. Workers automatically receive the same key from the chart
(`worker-statefulset.yaml` injects `.Values.apiKey` as `TRAM_API_KEY`).

Worker health replies include a nonsecret `session_id` identifying the current process.
The manager refreshes authorization when that identity changes, including restarts that
remain healthy between polls. A changed worker session stays unavailable for dispatch
until its handshake succeeds; older workers without this health field retain the
existing compatibility behavior.
If the worker restarts after the manager's local token mint, dispatch can still
fail cleanly; this refresh does not automatically replay that dispatch or downgrade
it to legacy admission.

**Production posture (v1.8.0 — expanded internal surface):** v1.8 adds state-changing
internal endpoints (the checkpoint endpoint writes `delivery_checkpoints` + `transform_state`;
the identity-checked run-complete terminalizes ledger attempts), and the worker
`/agent/handshake` returns the live session secret used to mint start-authorization
tokens. Under the default `warn` mode, any caller with pod-network reach can use all of
it — including running arbitrary pipeline YAML via the worker legacy-admit bridge
(`TRAM_WORKER_LEGACY_ADMIT=auto` default). The internal channel is plain HTTP, so the API
key and the handshake secret both travel unencrypted. For any deployment that is not a
sealed dev cluster: set `TRAM_INTERNAL_AUTH_MODE=enforce` with a real `TRAM_API_KEY`, and
restrict pod-level reach with a NetworkPolicy (the chart ships an optional template —
`networkPolicy.enabled=true` limits worker ingress to manager pods and manager ingress to
worker + NodePort traffic). Restricting the Kubernetes NodePort to trusted networks remains
the outer boundary for the browser-facing API.

## TLS / HTTPS (v1.0.0)

```bash
TRAM_TLS_CERTFILE=/certs/tls.crt
TRAM_TLS_KEYFILE=/certs/tls.key
tram daemon  # now serves HTTPS
```

**Helm** — use cert-manager or pre-existing TLS secret:
```yaml
tls:
  enabled: true
  secretName: tram-tls        # Kubernetes secret with tls.crt / tls.key
  certManagerIssuer: letsencrypt-prod  # optional: cert-manager ClusterIssuer
```

## Pipeline File Watcher (v1.0.0)

Enable auto-reload when pipeline YAML files change:

```bash
TRAM_WATCH_PIPELINES=true tram daemon
```

- New/modified YAML files in `TRAM_PIPELINE_DIR` trigger reload
- Deleted YAML files deregister the pipeline
- Requires: `pip install tram[watch]` (watchdog)

## OpenTelemetry Tracing (v1.0.0)

```bash
pip install tram[otel]
TRAM_OTEL_ENDPOINT=http://jaeger:4317 tram daemon
```

Traces are emitted for each `batch_run()` execution with `pipeline`, `run_id`, `records_in`, `records_out` attributes.
Compatible with Jaeger, Grafana Tempo, and any OTLP-compatible backend.

## v1.0.0 Pipeline Config Fields

These fields are set per-pipeline in the pipeline YAML (not environment variables):

| Field | Default | Description |
|-------|---------|-------------|
| `thread_workers` | `1` | Worker threads for parallel chunk processing (batch + stream) |
| `batch_size` | _(none)_ | Stop after N records per run; useful for controlled catch-up |
| `record_chunk_size` | _(none)_ | Serial batch mode only: process decoded records in bounded windows instead of one large list; useful for large ASN.1/file inputs |
| `on_error` | `continue` | Error policy: `continue` \| `abort` \| `retry` \| `dlq` |
| `skip_processed` | `false` | On file/object sources: skip files already processed |
| `parallel_sinks` | `false` | Fan out to all sinks concurrently via thread pool |
| `post_batch_cleanup` | `true` | After batch completion, run `gc.collect()` plus best-effort heap trim; releases transient batch heap on shared workers. Defaults to **on** since the GH #16 allocator fix — set `post_batch_cleanup: false` to opt out |

### Allocator mitigation (GH #16)

The worker image sets `MALLOC_ARENA_MAX=2` (`Dockerfile.worker`), capping the number of glibc per-thread malloc arenas. C-extension-heavy batches (ASN.1, Kafka, SNMP) allocate across many arenas under worker threads, and each arena retains freed pages — a ~560 MiB transient peak can leave fragmented arenas pinned in the worker's RSS long after the run. With the arena cap, thread allocations fall back to the shared main heap, where the executor's post-batch `malloc_trim` can actually return pages to the OS. This is an image-level setting, so rollback means rolling back the worker image; it is not a `TRAM_*` runtime knob and does not appear in `.env.example`.

**Behavioral change:** `post_batch_cleanup` now defaults to `true` (previously `false`). Existing pipelines that do not set the field will now run `gc.collect()` plus a best-effort heap trim after every batch run — a small per-batch latency cost in exchange for lower retained RSS on shared workers. Pipelines that explicitly set `post_batch_cleanup: true` or `false` are unaffected.

### Per-sink reliability fields (v1.0.0)

Add to any `sink:` block:

```yaml
sink:
  type: kafka
  # ... existing fields ...
  retry_count: 3              # retry up to 3 times on failure
  retry_delay_seconds: 1.0   # base delay; doubles each attempt (exponential back-off)
  circuit_breaker_threshold: 5  # skip sink for 60s after 5 consecutive failures
```

### Delivery contract (v1.8.0, V18-01 §6/§7/§9)

```yaml
delivery:
  contract: legacy        # legacy (default) | strict
```

`delivery.contract` is the pipeline YAML field that opts a pipeline into the
v1.8.0 delivery guarantees (frozen V18-01 §9):

- **`legacy` (default)** — exactly today's behavior. No additional checks, no
  new guarantees; existing pipelines are unaffected.
- **`strict`** — enforced **at validation time** (`tram validate` and API
  registration share `PipelineConfig.model_validate`, so a non-compliant
  pipeline is rejected before it can run). `strict` requires:
  - **Tier-declared sinks** — every configured sink must declare a
    `delivery_capability`. An undeclared built-in or custom sink (including an
    unknown custom plugin whose `delivery_capability = None`) is rejected with
    a capability error — a capability is never guessed.
  - **Durable source replay identity** — Kafka units carry the epoch-fenced
    `{cluster}/{topic}/{partition}` frontier; AMQP requires
    `require_message_id: true` (identity is `{queue}/{producer message ID}`);
    every other source must implement `source_unit_id()` itself. Sources where
    identity is demonstrably absent are rejected (identity-less
    sources cannot provide replay without duplicate risk).
  - **Batch schedules only** — `delivery.contract: strict` requires
    `schedule.type` to be one of `interval`/`cron`/`manual`. Stream dispatch
    carries no attempt/run identity yet, so a strict stream run could never
    checkpoint or acknowledge (every unit would stay checkpoint-pending and
    the run would never complete without duplicates on restart). Rejected at
    validation with that exact reason; stream strict support arrives when
    stream dispatch carries attempt identity.
  - **Threaded Kafka** — `thread_workers > 1` Kafka sources run under strict
    delivery contracts on batch schedules: the gap-aware per-partition
    frontiers (tombstone bridging, reader-thread-owned commit serialization)
    are broker-proven by the env-gated live suite
    (tests/unit/test_kafka_live_broker.py, V18-10).
  - Every unmet condition is listed in the validation error.

**Confirmation tiers (frozen V18-01 §6).** Each built-in sink declares the
durability tier its `commit()` barrier confirms:

| Tier | Meaning | Built-ins at this tier |
|---|---|---|
| `fsynced_local` | File published (atomic rename); local fsync confirmed where the transport expresses it — per-sink notes bound any limitation | local file sink (publication manifest + fsync); sftp file sink (atomic `posix_rename`; server-side fsync not expressible in SFTP — durability limited to rename atomicity); DLQ fallback spool |
| `remote_durable` | Service-confirmed durable write | ClickHouse (confirmed insert, retained buffer); Kafka sink (`acks=all`); AMQP sink (mandatory routed persistent messages with publisher confirms; requires durable broker queues/exchanges for restart durability); s3 / gcs / azure_blob (per-write server-confirmed PUT/upload; objects appear atomically) |
| `remote_accepted` | Synchronous service acceptance, durability not asserted | REST sink; ftp sink (STOR completion reply; no client-observable fsync; publication not atomic — a failed mid-transfer STOR can leave a partial file at the final path) |
| `none` | Memory/undefined | stdio / debug sinks |

**PARTIAL outcome semantics (v1.8.0 §8).** A run that delivered part of its
records and lost the rest (e.g. `on_error: continue` with failed records, or
an unconfirmed commit barrier) reports `partial` — never clean success for
failed records, and never folded into `error`. Filtering stays `success`.
`partial` is a first-class run status: it appears as its own status in
`GET /api/runs` and `GET /api/runs/{run_id}` (plus the `outcome` field read
from the run-history outcome column), and it can be filtered with
`?status=partial`. Note: the **pipeline-level** status still transitions to
`error` after a non-success run (the controller's state machine); run-level
`partial` is independent of that surface.

## SNMP MIB Management (v1.0.3)

The Docker image includes pre-compiled versions of the most commonly needed SNMP MIBs:
`IF-MIB`, `ENTITY-MIB`, `HOST-RESOURCES-MIB`, `IP-MIB`, `TCP-MIB`, `UDP-MIB`, `IANAifType-MIB`.

SNMP connectors automatically look for compiled Python MIB modules in `TRAM_MIB_DIR` (`/mibs`) without any pipeline-level configuration.

Runtime MIB management keeps both forms:
- compiled pysnmp modules in `TRAM_MIB_DIR`
- raw ASN.1 source files in `TRAM_MIB_SOURCE_DIR` (defaults to a sibling `mib-sources` directory beside `TRAM_MIB_DIR`)

Manager and standalone images also ship with a bundled raw-source cache at `/mib-sources` (`TRAM_MIB_BUNDLED_SOURCE_DIR`) so later vendor compiles can resolve common base imports locally before reaching out to the network.

**Add more MIBs at runtime:**

```bash
# Via CLI (requires tram[mib])
tram mib download CISCO-ENTITY-FRU-CONTROL-MIB --out /mibs --source-store /mib-sources

# Via REST API
curl -X POST http://localhost:8765/api/mibs/download \
  -H "Content-Type: application/json" \
  -d '{"names": ["CISCO-ENTITY-FRU-CONTROL-MIB"]}'

# Upload a local ASN.1 MIB source file (.mib, .my, .txt, or extensionless)
curl -X POST http://localhost:8765/api/mibs/upload \
  -F "file=@/path/to/MY-CUSTOM-MIB.mib"

# List managed MIBs (raw + compiled visibility)
curl http://localhost:8765/api/mibs
```

**Compile a directory of ASN.1 MIB source files:**

```bash
tram mib compile /path/to/vendor-mibs/ --out /mibs --source-store /mib-sources
```

Supported upload/compile source filenames are extensionless names plus `.mib`, `.my`, and `.txt`.

**Air-gapped environments** — copy pre-compiled MIB `.py` files into the image and optionally seed raw source files for future local dependency resolution:

```dockerfile
FROM ghcr.io/tosumitdhaka/trishul-ram:1.14.2
COPY vendor-mib-sources/ /mib-sources/
COPY compiled-mibs/*.py /mibs/
```

## Schema Management (v1.0.3)

Serialization schemas (Protobuf `.proto`, Avro `.avsc`, JSON Schema `.json`, XML Schema `.xsd`)
are stored in `TRAM_SCHEMA_DIR` (`/schemas`). Reference them in pipeline YAML:

```yaml
serializer_in:
  type: protobuf
  schema_file: /schemas/cisco/GenericRecord.proto
  message_class: PerformanceMonitoringMessage
  framing: none
```

**Upload schemas via REST API:**

```bash
# Upload a single file
curl -X POST http://localhost:8765/api/schemas/upload \
  -F "file=@GenericRecord.proto"

# Upload all Cisco EMS proto files to a subdirectory (imports resolve correctly)
for f in *.proto; do
  curl -F "file=@$f" \
    "http://localhost:8765/api/schemas/upload?subdir=cisco"
done

# List all schemas
curl http://localhost:8765/api/schemas

# Read a schema file
curl http://localhost:8765/api/schemas/cisco/GenericRecord.proto

# Delete a schema
curl -X DELETE http://localhost:8765/api/schemas/cisco/GenericRecord.proto
```

**Accepted extensions:** `.proto`, `.avsc`, `.json`, `.xsd`, `.yaml`, `.yml`

**Mount host directory** for development (read-write):

```bash
docker run -v ./schemas:/schemas ghcr.io/tosumitdhaka/trishul-ram:1.14.2
```

## Schema Registry Integration (v1.0.4)

Set `TRAM_SCHEMA_REGISTRY_URL` once to enable both the proxy endpoint and automatic serializer client fallback:

```bash
TRAM_SCHEMA_REGISTRY_URL=http://schema-registry:8081 tram daemon
```

With this set:
- `ANY /api/schemas/registry/{path}` proxies to `http://schema-registry:8081/{path}` — UI tools can reach the registry through TRAM as a single origin
- Avro and Protobuf serializers use `http://schema-registry:8081` as the default registry URL — no `schema_registry_url:` needed in pipeline YAML
- Per-pipeline override still works: `schema_registry_url: http://other-registry:8081` in a pipeline's `serializer_in:` or `serializer_out:` block takes precedence

**With authentication:**

```bash
TRAM_SCHEMA_REGISTRY_URL=https://schema-registry:8081
TRAM_SCHEMA_REGISTRY_USERNAME=myuser
TRAM_SCHEMA_REGISTRY_PASSWORD=mypassword
```

**In docker-compose:**

```yaml
environment:
  TRAM_SCHEMA_REGISTRY_URL: http://schema-registry:8081
  TRAM_SCHEMA_REGISTRY_USERNAME: ${SR_USER:-}
  TRAM_SCHEMA_REGISTRY_PASSWORD: ${SR_PASS:-}
```

## Web UI (v1.12.0+)

Both the React/TypeScript Web UI (`tram-ui-next`, built into `/ui-next`) and the frozen legacy UI (`tram-ui`, built into `/ui`) are packaged in the Docker image. By default (`TRAM_UI_DEFAULT=next`, `TRAM_ENABLE_LEGACY_UI=false`), `/ui/` (and `/ui-next/`) serves the React UI and `/ui-legacy/` is **disabled** (v1.14.0). Navigating to `/` redirects to `/ui/`.

The UI enforces RBAC role-gated authoring (`viewer` users cannot mutate or access `/create` and `/editor` authoring actions; only `admin` users see the Classic UI link when `TRAM_ENABLE_LEGACY_UI=true`) and Manager HA standby guards (`ClusterRoleContext` disables mutations across Cluster, Node Detail, Settings, and Schemas pages while a manager is in standby).

```bash
# Local development
tram daemon &
open http://localhost:8765/ui/

# Opt in to mounting the deprecated legacy UI at /ui-legacy/ (admin-only Classic UI link)
TRAM_ENABLE_LEGACY_UI=true tram daemon

# Instant zero-rebuild rollback of /ui/ to the legacy UI
TRAM_UI_DEFAULT=legacy TRAM_ENABLE_LEGACY_UI=true tram daemon
# Or via Helm: --set ui.default=legacy --set env.TRAM_ENABLE_LEGACY_UI=true

# Disable both UI mounts without rebuilding the image
TRAM_UI_DIR="" TRAM_UI_NEXT_DIR="" tram daemon
# Or via Helm: --set ui.enabled=false
```

### UI pages

| Page | Route | Description |
|------|-------|-------------|
| Dashboard | `#/dashboard` | Stat cards, active pipelines, recent runs (default view) |
| Pipelines | `#/pipelines`, `#/pipelines/templates` | Full list with search/filter, template gallery, start/stop/run/edit/delete |
| Pipeline Detail | `#/pipelines/:name` | Summary cards, run history, Versions tab, Config tab, rollback |
| Run History | `#/runs` | Filterable table with expandable error rows, CSV export |
| Run Detail | `#/runs/:runId` | Deep-linkable per-run view (run/pipeline/outcome/record cards, failure reasons, DLQ counts) |
| Cluster & DLQ | `#/cluster` | Worker status, pipeline assignments, HA role, and Dead Letter Queue (DLQ) browser with inspect/replay/delete |
| Node Detail | `#/cluster/nodes/:workerId` | Per-worker health, heartbeat, and assigned pipeline details (v1.12.0) |
| Dependency Graph | `#/graph` | Interactive pipeline topology and dependency visualization (v1.12.0) |
| Create Wizard | `#/create` | Guided five-step creation from live schema descriptors, template pre-seed, stale-schema guard |
| Pipeline Editor | `#/editor`, `#/editor/:name` | YAML editor, dry-run, save (create/update) |
| Schemas | `#/schemas` | Upload (drag-and-drop), list, delete |
| MIB Modules | `#/mibs` | Upload, bulk download from mibs.pysnmp.com, delete |
| Plugins | `#/plugins` | Registered sources/sinks/serializers/transforms |
| Settings | `#/settings` | Connection config, daemon status, Reload Pipelines |
| Audit Log | `#/audit` | Admin-only filterable audit event log (v1.12.0) |
| Login | `#/login` | Authentication view when API auth/RBAC is enabled |

### Kubernetes — UI Service

When `ui.enabled=true` (default), the Helm chart creates a dedicated `{release}-ui` Service:

```
tram        ClusterIP  :8765  ← API traffic (restrict via NetworkPolicy)
tram-ui     ClusterIP  :80    ← UI traffic  (expose via Ingress)
```

Both target the same pod on port 8765. The split lets you:
- Attach an Ingress rule only to `tram-ui`
- Apply a NetworkPolicy that allows internal services to reach `tram` but routes browsers to `tram-ui`

```bash
# Access the UI locally
kubectl port-forward svc/tram-ui -n tram 8080:80
open http://localhost:8080/ui/

# Expose via Ingress
kubectl apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: tram-ui
  namespace: tram
spec:
  rules:
  - host: tram.example.com
    http:
      paths:
      - path: /
        pathType: Prefix
        backend:
          service:
            name: tram-release-ui
            port:
              number: 80
EOF
```

The UI reads `TRAM_BASE_URL` from `localStorage` (set on the Settings page) to know where the API is. Default is `http://localhost:8765`.

## Docker

### Build and run

```bash
docker build -t tram:latest .
docker run -p 8765:8765 \
  -v ./pipelines:/pipelines:ro \
  -v ./schemas:/schemas \
  -v tram-data:/data \
  -e TRAM_DB_URL=sqlite:////data/tram.db \
  -e TRAM_PIPELINE_DIR=/pipelines \
  -e NE_SFTP_HOST=10.0.0.1 \
  tram:latest
```

Mount a volume at `/data` (or set `TRAM_DB_URL`) to persist run history and pipeline versions across container restarts.

### Standalone helper script

For local standalone Docker workflows, use the bundled helper script:

```bash
./scripts/deploy-docker-standalone.sh up
./scripts/deploy-docker-standalone.sh up --tag local-test
./scripts/deploy-docker-standalone.sh up --ghcr
./scripts/deploy-docker-standalone.sh up --ghcr --env 'TRAM_AUTH_USERS=admin:changeme123'
./scripts/deploy-docker-standalone.sh status
./scripts/deploy-docker-standalone.sh logs --tail 100
./scripts/deploy-docker-standalone.sh down
```

To deploy a published standalone image directly from GHCR in one command:

```bash
./scripts/deploy-docker-standalone.sh up --ghcr
./scripts/deploy-docker-standalone.sh up --ghcr --tag 1.14.2
```

For a no-clone bootstrap from GitHub:

```bash
curl -fsSL https://raw.githubusercontent.com/tosumitdhaka/trishul-ram/main/scripts/deploy-docker-standalone.sh | \
bash -s -- up --ghcr
```

The script wraps `docker build`, `docker run`, `docker stop/rm`, and log/status inspection for a
single standalone container. By default it:

- publishes `http://localhost:8765`
- creates and reuses a named Docker volume for `/data` (`trishul-ram-data` by default), including `/data/output`
- keeps runtime pipelines in `/data/pipelines` inside that Docker volume by default
- bootstraps `sample-health.yaml` into the runtime pipeline directory when it is empty
- mounts a host runtime pipeline directory only when you pass `--pipelines-dir`
- bind-mounts `/data/output` to a host path only when you pass `--output-dir`
- sets standalone-friendly defaults for SQLite, runtime MIBs, and runtime schemas under `/data`
- auto-builds a fresh local image for normal workflows, tagged `trishul-ram:local-<epoch>` unless you pass `--tag`
- prunes older local `local-*` images after builds, keeping the newest 5 by default; override with `--keep-images N`
- switches to the published image `ghcr.io/tosumitdhaka/trishul-ram:latest` when you pass `--ghcr` unless you also pass `--tag`

The standalone helper no longer injects a default UI credential (the weak
`admin:admin123` bootstrap was removed, GH #51). Enable browser login by
exporting `TRAM_AUTH_USERS`, using an `--env-file`, or passing
`--env 'TRAM_AUTH_USERS=admin:changeme123'` — required for published/`--ghcr`
deployments. Quote the full value if the password contains shell-special
characters. If you later change a password from the UI, the updated hash is
stored in `/data/tram.db` and overrides the bootstrap `TRAM_AUTH_USERS` value
on future redeploys while the same data volume is reused.

Run `./scripts/deploy-docker-standalone.sh help` for all options, including custom image tags,
env files, extra `TRAM_*` overrides, UDP port publishing for trap/syslog ingress, and an optional
host bind override (`--data-dir`) when you explicitly do not want a Docker-managed volume.

### Installed extras in the default image

The default standalone image (built from `Dockerfile`) installs the union of manager +
worker extras plus AI features:

`manager`, `worker`, `k8s`, `metrics`, `watch`, `mib`, `protobuf_ser`, `protobuf`,
`asn1`, `msgpack_ser`, `parquet`, `kafka`, `snmp`, `avro`, `jmespath`, `sql`,
`websocket`, `prometheus_rw`, `ai-anthropic`, `ai-openai`

**Serializer coverage (GH #79, v1.6.0):** all serializers advertised by `/api/plugins`
work in the worker and standalone images — msgpack, Parquet (pyarrow), Avro (fastavro),
ASN.1, and protobuf (runtime decode **and** `.proto` compilation via grpcio-tools, which
the serializer performs on the worker at run time). The worker image (`Dockerfile.worker`)
carries the same serializer set; the manager image adds fastavro (`avro`) for parity with
the schema-registry / UI paths. The protobuf + grpcio-tools pins share the protobuf 6.x
floor so the extras resolve without pip backtracking. Accept the pyarrow image-size cost:
**~+100 MB** on the worker and standalone images.

The following extras are **excluded by default** to keep the image lean. Extend with a custom layer:

| Extra | Reason excluded | ~Size |
|-------|----------------|-------|
| `s3` | boto3/botocore | ~60 MB |
| `gcs` | google-cloud-storage + deps | ~50 MB |
| `azure` | azure-storage-blob + SDK | ~30 MB |
| `otel` | only needed when `TRAM_OTEL_ENDPOINT` is set; no-op fallback when absent | ~15 MB |

```dockerfile
FROM ghcr.io/tosumitdhaka/trishul-ram:latest
RUN pip install "tram[s3,gcs,azure,otel]"
```

### docker-compose

```bash
cp .env.example .env
# Edit .env with your credentials
docker compose up
```

> **First-time setup (permission trap, GH #51):** `docker-compose.yml` bind-mounts the
> gitignored host dir `./output` (run output + `./output/sftp` for the SFTP fixture).
> Docker auto-creates a missing bind source as root while the containers run as uid 1000,
> so a fresh checkout hits `EACCES` on startup. Create the dirs with the right ownership
> before the first `up`:
>
> ```bash
> mkdir -p output && sudo chown -R 1000:1000 output
> ```
>
> (uid 1000 is the tram user in the image and the sftp upload user.)

## Kubernetes — Helm (recommended)

TRAM ships a production-ready Helm chart in `helm/`. The tag-triggered release workflow publishes it to GHCR OCI (merging to `main` publishes nothing).

### Install

Quick-start examples below use `latest`. For production, pin the chart with `--version 1.14.2` and its matching images with `image.tag: 1.14.2` (manager and worker tags default to `image.tag` unless explicitly overridden).

```bash
# Add chart from OCI registry
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --namespace tram --create-namespace \
  --set image.tag=latest

# Mount pipelines from local files
helm upgrade tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set-file "pipelines.pm-ingest\.yaml=./pipelines/pm-ingest.yaml"

# Inject SFTP credentials from a Kubernetes Secret
helm upgrade tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set envSecret.NE_SFTP_PASS.secretName=ne-creds \
  --set envSecret.NE_SFTP_PASS.secretKey=password
```

### Key values

| Value | Default | Description |
|-------|---------|-------------|
| `image.registry` | `ghcr.io` | Docker image registry |
| `image.repository` | `tosumitdhaka/trishul-ram` | Docker image repository without the registry prefix |
| `image.tag` | `""` in `helm/values.yaml` (inherits `.Chart.AppVersion`). The [published v1.14.2 template](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/helm/values-template.yaml) pins `1.14.2`; the draft template pins the unreleased candidate. | Image tag. Pin an explicit `--set image.tag=1.14.2` and chart `--version 1.14.2` for production releases (or use a configured `values-template.yaml` with the matching chart version) |
| `replicaCount` | `1` | Replicas for the standalone StatefulSet; not used when `manager.enabled=true` |
| `manager.enabled` | `false` | `true` = manager+worker mode (manager StatefulSet + worker StatefulSet); `false` = standalone StatefulSet |
| `worker.replicas` | `3` | Number of worker StatefulSet replicas (only when `manager.enabled=true`) |
| `manager.persistence.enabled` | `true` | RWO PVC for manager pod (SQLite DB, schemas, MIBs) — recommended in manager mode |
| `manager.persistence.existingClaim` | `""` | Reuse an existing manager PVC during Deployment → StatefulSet upgrades; skips `volumeClaimTemplates` when set |
| `worker.ingressPort` | `8767` | Worker public ingress port for `/webhooks/*`; `TRAM_WORKER_INGRESS_PORT` is set from this value |
| `worker.ingressService.enabled` | `true` | Create a separate published Service for worker `/webhooks/*` ingress in manager mode |
| `worker.ingressService.type` | `ClusterIP` (`NodePort` in `helm/values-template.yaml`) | Service type for worker ingress (`NodePort`, `ClusterIP`, or `LoadBalancer`) |
| `worker.ingressService.port` | `8767` | Service port for worker ingress |
| `worker.ingressService.nodePort` | `null` (`30002` in `helm/values-template.yaml`) | Fixed NodePort for worker ingress when `type=NodePort`; null lets Kubernetes assign one |
| `worker.journal.persistence.enabled` | `false` | Worker journal persistence (v1.8.0, V18-01 §4). For a fresh worker StatefulSet, `true` provisions a dedicated per-worker RWO PVC mounted at `/var/lib/tram/worker`, separate from the `/data` asset volume. The default `emptyDir` journal is lost when the pod is replaced. **Upgrade path:** `volumeClaimTemplates` is immutable; do not enable the claim template in place on an existing StatefulSet. Use `worker.journal.persistence.existingClaim` with a pre-provisioned PVC (each worker mounts its own journal subdirectory), or plan a worker StatefulSet recreation. See the [tagged chart values](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/helm/values.yaml) for storage and access-mode requirements. |
| Pipeline `kubernetes.service_type` | `NodePort` | Per-pipeline dedicated Service exposure for active `webhook` / `prometheus_rw` streams; requires image built with `tram[k8s]` |
| `persistence.enabled` | `false` | Standalone mode defaults to ephemeral storage. Enable on a fresh install to provision a per-pod RWO PVC via `volumeClaimTemplates` mounted at `/data`; auto-sets `TRAM_DB_URL=sqlite:////data/tram.db`, `TRAM_SCHEMA_DIR=/data/schemas`, `TRAM_MIB_DIR=/data/mibs`; disable when using `sharedStorage` |
| `persistence.size` | `1Gi` | PVC size per pod (standalone mode only) |
| `persistence.accessMode` | `ReadWriteOnce` | PVC access mode (standalone mode only) |
| `sharedStorage.enabled` | `false` | Provision a single shared `ReadWriteMany` PVC (`data-<release>`) mounted at `/data` (v1.0.9); schemas/MIBs uploaded via the UI are visible to all replicas immediately; requires a RWX StorageClass. In manager+worker mode the PVC is mounted on the manager only when `manager.persistence.enabled=false` — workers sync assets from the manager (`emptyDir` + `sync_assets()`) and never mount it. The chart does not render the PVC for the `manager.persistence.enabled=true` + `sharedStorage.enabled=true` combination (it would be mounted nowhere — GH #51) |
| `sharedStorage.size` | `2Gi` | Shared PVC size |
| `sharedStorage.storageClass` | `""` | RWX StorageClass: `nfs-rwx` (kind), `efs-sc` (AWS), `azurefile` (Azure), `filestore-rwx` (GKE), `longhorn-rwx` |
| `schemaRegistry.url` | `""` | External registry URL; injects `TRAM_SCHEMA_REGISTRY_URL` — enables proxy + serializer default (v1.0.4) |
| `schemaRegistry.username` | `""` | Registry basic-auth username; prefer `envSecret` in production |
| `schemaRegistry.password` | `""` | Registry basic-auth password; prefer `envSecret` in production |
| `service.snmpTrapPorts` | `[]` | List of UDP ports to expose for `snmp_trap` sources (e.g. `[1162, 1163]`); each entry creates one Service port + containerPort; requires `helm upgrade` to add/remove |
| `ui.enabled` | `true` | Serve tram-ui static assets at `/ui`; set to `false` to disable without rebuilding the image (injects `TRAM_UI_DIR=""`) |
| `apiKey` | `""` | API key (`X-API-Key` header) for machine clients; empty = auth disabled. There is **no committed plaintext default** — set explicitly or via `envSecret.TRAM_API_KEY` for any shared cluster; dev/kind deployments may leave it empty |
| `authUsers` | `""` | Comma-separated `user:password` pairs for browser login bootstrap; with `TRAM_DB_URL`, changed passwords are stored as scrypt hashes in `user_passwords` and override the env value. No committed plaintext default — set explicitly or via `envSecret.TRAM_AUTH_USERS` |
| `postgresql.enabled` | `false` | Deploy Bitnami PostgreSQL subchart and auto-wire `TRAM_DB_URL` (v1.0.8) |
| `postgresql.auth.username` | `tram` | PostgreSQL username |
| `postgresql.auth.password` | `""` | PostgreSQL password. Empty (default) = the chart generates a random 24-char password once and stores it in Secret `<release>-postgres` (keys `password`/`postgres-password`/`dbUrl`); the value is preserved across upgrades via lookup and never rotates on its own (GH #51). Set a fixed value for dev deployments |
| `postgresql.auth.existingSecret` | `'{{ .Release.Name }}-postgres'` | Secret the Bitnami subchart reads credentials from (tpl-evaluated). Point at your own Secret only if it carries the same keys; `TRAM_DB_URL` must then be provided via `envSecret` because the chart cannot read the password |
| `postgresql.auth.database` | `tram` | PostgreSQL database name |
| `nameOverride` | `""` | Override the chart name portion of resource names |
| `fullnameOverride` | `""` | Fully override the resource name prefix |
| `env` | [Tagged values](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/helm/values.yaml) | Plain env vars, including default logging and runtime settings |
| `envSecret` | `TRAM_AUTH_SECRET` → `tram-auth` / `authSecret` | Env vars from Secret (`secretName`/`secretKey`); the chart manages the default browser-session signing secret |
| `pipelines` | `{}` | Pipeline YAMLs mounted as ConfigMap at `/pipelines` |
| `podAnnotations` | `{}` | e.g. `prometheus.io/scrape: "true"` |
| `serviceMonitor.enabled` | `false` | Create a Prometheus Operator `ServiceMonitor` for the standalone/manager `/metrics` endpoint |
| `serviceMonitor.worker.enabled` | `false` | Also create a `ServiceMonitor` scraping distributed worker `/metrics` endpoints when `manager.enabled=true` and `serviceMonitor.enabled=true` |

### Standalone (default)

For a fresh install with durable SQLite storage, set `persistence.enabled=true`. The chart defaults to ephemeral storage when this flag is omitted. The cluster must be able to satisfy a ReadWriteOnce PVC.

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.2 \
  --namespace tram --create-namespace \
  --set image.tag=1.14.2 \
  --set persistence.enabled=true
```

A single-replica `StatefulSet` runs the full daemon. With `persistence.enabled=true`, a per-pod `PersistentVolumeClaim` is auto-provisioned via `volumeClaimTemplates` and mounted at `/data`. SQLite run history, API-uploaded schemas (`/data/schemas`), and runtime MIBs (`/data/mibs`) all share this single PVC and survive pod restarts. Standard MIBs baked into the image at `/mibs` remain available alongside any runtime-downloaded ones.

### Manager + Worker mode (v1.2.0)

Manager+Worker mode replaces the old v0.8.0 consistent-hashing cluster model. A single manager `StatefulSet` owns scheduling, the SQLite database, and the Web UI. A worker `StatefulSet` (N replicas) receives run requests over the internal agent API, exposes a separate ingress-only port for push traffic, executes pipelines statelessly, and POSTs results back to the manager.

SQLite on a `ReadWriteOnce` PVC is sufficient — only one manager pod ever writes to it.

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.2 \
  --namespace tram --create-namespace \
  --set image.tag=1.14.2 \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set worker.image.tag=1.14.2 \
  --set apiKey=mysecret
```

With the `tram` release name and default naming values, this creates:
- `tram-trishul-ram-manager` StatefulSet (1 replica, port 8765) — scheduler + DB + UI
- `tram-trishul-ram-manager` headless Service — stable manager pod DNS for the StatefulSet
- `tram-trishul-ram-worker` StatefulSet (3 replicas, agent port 8766, ingress port 8767) — stateless executors
- `tram-trishul-ram-worker` headless Service — stable DNS `tram-trishul-ram-worker-N.tram-trishul-ram-worker.<ns>.svc.cluster.local`
- `tram-trishul-ram-worker-ingress` Service — published ingress entrypoint for worker `/webhooks/*` traffic

If you are upgrading an existing release that used a manager `Deployment`, reuse the current PVC; back it up and replace the example claim name below with your actual PVC name:

```bash
helm upgrade tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.2 \
  --namespace tram \
  --set image.tag=1.14.2 \
  --set manager.enabled=true \
  --set manager.persistence.existingClaim=manager-data-tram
```

Check cluster state with the demo key from the fresh install above (`mysecret` is an example only; use your configured machine credentials and a Secret for a shared cluster):

```bash
kubectl exec -n tram pod/tram-trishul-ram-manager-0 -- \
  python -c 'import json, urllib.request as u; req=u.Request("http://127.0.0.1:8765/api/cluster/nodes", headers={"X-API-Key": "mysecret"}); print(json.dumps(json.load(u.urlopen(req, timeout=5)), indent=2))'
```

### PostgreSQL subchart (v1.0.8)

PostgreSQL is **optional** in manager+worker mode — SQLite on the manager's RWO PVC is the recommended default. Enable the PostgreSQL subchart only when you need external tooling to query run history directly, or when planning future manager HA failover:

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.2 \
  --namespace tram --create-namespace \
  --set image.tag=1.14.2 \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set postgresql.enabled=true
```

**Database choice for production:** SQLite is intended for development and small-scale,
single-writer deployments. For production scale use PostgreSQL — the Helm chart ships a
Bitnami PostgreSQL subchart (enable it as above, or point `TRAM_DB_URL` at an external
managed database via `envSecret`). Concurrency caveat: the SQLite driver is opened with
`check_same_thread=False`; since v1.4.8 every SQLite connection gets a 30s busy timeout
(`PRAGMA busy_timeout`), so transient contention retries for up to 30s instead of failing
fast. Treat SQLite as dev/small-scale and move to PostgreSQL once multiple writers or
sustained throughput are expected.

**Credentials (v1.4.8, GH #51):** the chart no longer ships a committed plaintext
password. `postgresql.auth.password` defaults to `""` — on install the chart generates a
random 24-char password, stores it in Secret `<release>-postgres` (keys
`password`/`postgres-password`/`dbUrl`), points the Bitnami subchart at it via
`postgresql.auth.existingSecret`, and TRAM pods read the full `TRAM_DB_URL` from the
`dbUrl` key (never interpolated into the pod spec). Upgrades reuse the value via lookup.
For dev, set a fixed `postgresql.auth.password` — it is still kept in the Secret, not in
values or the pod spec.

**Upgrading a release that used the old chart's `password: tram` default:** pass your
current password once so the postgres data volume keeps working:
`--set postgresql.auth.password=<your current password>` (Bitnami requires current
credentials on upgrade). Afterwards the chart-managed Secret pins it and the flag is no
longer needed.

For production with an existing external database, set `TRAM_DB_URL` via `envSecret` instead of the subchart.

> **Note:** For production, use an external managed PostgreSQL and set `TRAM_DB_URL` via `envSecret`.

### Shared RWX storage for schemas and MIBs (v1.0.9)

In standalone mode, enable `sharedStorage` to provision a single `ReadWriteMany` PVC that every replica mounts at `/data`, so schemas/MIBs uploaded via the UI are visible to all pods immediately.

In manager+worker mode the manager's RWO PVC already holds schemas and MIBs — workers sync them at run time via `sync_assets()` (`GET /api/schemas` and `GET /api/mibs/{name}`) into their own `emptyDir` and never mount the RWX volume. `sharedStorage` is therefore only meaningful in manager mode when `manager.persistence.enabled=false`. The chart will not render the RWX PVC for the `manager.persistence.enabled=true` + `sharedStorage.enabled=true` combination — it would be provisioned but mounted nowhere (GH #51).

**For kind clusters** — deploy the bundled NFS Ganesha provisioner first:

```bash
# Pull and load image into kind (substitute your cluster name)
docker pull registry.k8s.io/sig-storage/nfs-provisioner:v4.0.8
docker save registry.k8s.io/sig-storage/nfs-provisioner:v4.0.8 \
  | docker exec -i <kind-node> ctr --namespace=k8s.io images import -

kubectl apply -f ~/kind/nfs-provisioner.yaml
kubectl rollout status deploy/nfs-provisioner -n nfs-provisioner
```

Then install/upgrade TRAM with shared storage enabled (standalone mode):

```bash
helm upgrade trishul-ram helm/ \
  --namespace trishul-ram \
  --set image.tag=1.14.2 \
  --set manager.enabled=false \
  --set sharedStorage.enabled=true \
  --set sharedStorage.storageClass=nfs-rwx
```

This creates a single RWX PVC (`data-<release>`) for shared schemas/MIBs backed by NFS,
mounted at `/data` on every replica.

**For production clouds** — use the platform RWX StorageClass directly:

| Platform | StorageClass |
|----------|-------------|
| AWS EKS (EFS) | `efs-sc` |
| Azure AKS | `azurefile` |
| GKE (Filestore) | `filestore-rwx` |
| Longhorn | `longhorn-rwx` |

> **Note:** in manager+worker mode `sharedStorage` does not replace manager persistence —
> keep `manager.persistence.enabled=true` for SQLite; workers already receive schemas/MIBs
> from the manager at run time via `sync_assets()`.

### Scale up / scale down

**Standalone** — scaling is not supported; the standalone StatefulSet is always a single replica.

**Manager + Worker** — scale the worker StatefulSet:

```bash
# Scale out workers
kubectl scale statefulset tram-worker -n tram --replicas=5

# Scale in workers — the manager's WorkerPool health poll detects the change within 10s
kubectl scale statefulset tram-worker -n tram --replicas=2
```

Or via Helm (preferred — keeps values.yaml in sync):

```bash
helm upgrade tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --namespace tram \
  --reuse-values \
  --set worker.replicas=5
```

### Prometheus scraping

```yaml
# values.yaml — annotation-based scraping
podAnnotations:
  prometheus.io/scrape: "true"
  prometheus.io/port: "8765"
  prometheus.io/path: "/metrics"

# Or Prometheus Operator ServiceMonitor (manager + distributed workers)
serviceMonitor:
  enabled: true
  interval: 30s
  scrapeTimeout: 10s
  worker:
    enabled: true   # scrapes worker StatefulSet /metrics when manager.enabled=true
```

## Kubernetes — Raw manifests

For environments without Helm, use the chart as a reference. Minimum manifests needed:

```bash
# ConfigMap — pipeline YAMLs
kubectl create configmap tram-pipelines --from-file=./pipelines/

# PVC — SQLite persistence
kubectl apply -f - <<EOF
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: tram-data
spec:
  accessModes: [ReadWriteOnce]
  resources:
    requests:
      storage: 1Gi
EOF

# Deployment
kubectl apply -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: tram
spec:
  replicas: 1
  selector:
    matchLabels:
      app: tram
  template:
    metadata:
      labels:
        app: tram
    spec:
      containers:
      - name: tram
        image: ghcr.io/tosumitdhaka/trishul-ram:1.14.2
        command: ["tram", "daemon"]
        ports:
        - containerPort: 8765
        env:
        - name: TRAM_DB_PATH
          value: /data/tram.db
        - name: TRAM_PIPELINE_DIR
          value: /pipelines
        volumeMounts:
        - name: pipelines
          mountPath: /pipelines
          readOnly: true
        - name: data
          mountPath: /data
        livenessProbe:
          httpGet: {path: /api/health, port: 8765}
          initialDelaySeconds: 10
          periodSeconds: 30
        readinessProbe:
          httpGet: {path: /api/ready, port: 8765}
          initialDelaySeconds: 5
          periodSeconds: 10
      volumes:
      - name: pipelines
        configMap:
          name: tram-pipelines
      - name: data
        persistentVolumeClaim:
          claimName: tram-data
EOF
```

## Pipeline Variables

Pipeline YAMLs support `${VAR:-default}` syntax:

```yaml
source:
  host: ${NE_SFTP_HOST}          # required — error if not set
  port: ${NE_SFTP_PORT:-22}      # optional — defaults to 22
```

## Logging

TRAM outputs structured JSON logs to stdout:

```json
{"timestamp": "2026-03-03T12:00:00Z", "level": "INFO", "logger": "tram.pipeline.executor", "message": "Batch run completed", "pipeline": "pm-ingest", "run_id": "abc12345", "records_in": 1500, "records_out": 1487}
```

Configure with a log aggregator (Filebeat, Fluentd, Vector) to forward to Elasticsearch/OpenSearch/Loki.

Set `TRAM_LOG_FORMAT=text` for human-readable output during development.

## Prometheus Metrics

Install prometheus-client:

```bash
pip install tram[metrics]
```

Scrape endpoint:

```yaml
# prometheus.yml
scrape_configs:
  - job_name: tram
    static_configs:
      - targets: ['tram:8765']
    metrics_path: /metrics
```

Available metrics (all labeled by `pipeline`):

| Metric | Type | Description |
|--------|------|-------------|
| `tram_records_in_total` | Counter | Records read from source |
| `tram_records_out_total` | Counter | Records written to sinks |
| `tram_records_skipped_total` | Counter | Records skipped (filtered or error) |
| `tram_errors_total` | Counter | Processing errors |
| `tram_dlq_total` | Counter | Records sent to dead-letter queue |
| `tram_chunk_duration_seconds` | Histogram | Chunk processing time |
| `tram_kafka_consumer_lag` | Gauge | Kafka consumer lag per topic+partition (v1.0.0) |
| `tram_stream_queue_depth` | Gauge | Internal stream queue depth per pipeline (v1.0.0) |
| `tram_mgr_dispatch_total` | Counter | Manager dispatch attempts, `result` = `accepted` / `no_capacity` / `no_workers` / `dispatch_failed` (v1.4.0 labels) |
| `tram_mgr_redispatch_total` | Counter | Reconciler-triggered re-dispatches per pipeline |
| `tram_mgr_reconcile_action_total` | Counter | Reconciler per-slot actions (`action` = recover, config-drift redispatch, adopt, …) |
| `tram_mgr_placement_status` | Gauge | 1 when the placement is in the given status |
| `tram_mgr_worker_healthy` | Gauge | Currently healthy worker count |
| `tram_mgr_worker_total` | Gauge | Total configured worker count |
| `tram_mgr_run_complete_received_total` | Counter | Run-complete callbacks received at the manager |
| `tram_mgr_pipeline_stats_received_total` | Counter | Pipeline-stats callbacks received at the manager |
| `tram_mgr_stats_missed_total` | Counter | Missed stats heartbeats per worker (v1.4.0) |
| `tram_mgr_queue_depth` | Gauge | Durably queued manual runs (v1.4.0) |
| `tram_mgr_queue_enqueued_total` | Counter | Runs enqueued on no-capacity (v1.4.0) |
| `tram_mgr_queue_dispatched_total` | Counter | Queued runs dispatched when capacity returned (v1.4.0) |
| `tram_mgr_queue_expired_total` | Counter | Queued runs expired at TTL (v1.4.0) |
| `tram_mgr_queue_wait_seconds` | Histogram | Request→dispatch wait for queued runs (v1.4.0) |
| `tram_mgr_queue_drain_result_total` | Counter | Drain pass outcomes (`dispatched` / `reverted` / …) (v1.4.0) |
| `tram_transform_counter_wraps_total` | Counter | Counter32/64 wrap corrections in `counter_delta` (v1.4.0) |
| `tram_transform_counter_resets_total` | Counter | Counter reset/reboot detections (v1.4.0) |
| `tram_transform_state_io_total` | Counter | Transform-state load/save round-trips (v1.4.0) |
| `tram_transform_window_late_dropped_total` | Counter | Records dropped after window finalization (v1.4.0) |
| `tram_transform_windows_emitted_total` | Counter | Windows emitted, complete and partial (v1.4.0) |

## Webhook Integration

To receive data from Filebeat HTTP output or any HTTP client:

```yaml
# Pipeline YAML
source:
  type: webhook
  path: filebeat-events
  secret: ${WEBHOOK_SECRET}   # optional
```

Then configure Filebeat:

```yaml
# filebeat.yml
output.http:
  hosts: ["http://tram:8765"]
  path: "/webhooks/filebeat-events"
  headers:
    Authorization: "Bearer ${WEBHOOK_SECRET}"
```

## Prometheus Remote Write

To ingest Prometheus metrics:

```yaml
# Pipeline YAML
source:
  type: prometheus_rw
  path: prom-rw
```

Configure Prometheus:

```yaml
# prometheus.yml
remote_write:
  - url: http://tram:8765/webhooks/prom-rw
```

## Isolated connector verification

Connector fault-test profiles use separate disposable services. The test-only
`TRAM_TEST_CLICKHOUSE_NATIVE_PORT` selects the native ClickHouse port (default
`9000`) when `TRAM_TEST_CLICKHOUSE_URL` gates live tests.
`TRAM_TEST_SFTP_URL` selects an isolated SFTP fixture in the form
`sftp://user:password@host:port/path`. Use a disposable writable directory:
publication tests create source/output files and exercise move/delete/replay.
These selectors are not application settings and need no Helm deployment change.
The 1.8.3 campaign uses dedicated localhost fixtures; see its
[evidence ledger](reviews/v1.8.3-connector-hardening-evidence.md).

## Security

- Run as non-root user `tram` (uid 1000) in container
- Credentials **always** via env vars — never hardcode in YAML files
- XML input parsed with `defusedxml` to prevent XXE attacks
- Expression evaluation uses `simpleeval` sandbox — no code execution risk
- Private keys mounted as read-only secrets
- Webhook `secret` enforced via `Authorization: Bearer` header

## Scaling

TRAM supports two Kubernetes deployment shapes controlled by `manager.enabled`:

- **Standalone** (`manager.enabled: false`, default) — a single-replica `StatefulSet` (`tram-0`) with local SQLite via auto-provisioned PVC `data-tram-0`. Zero configuration overhead.
- **Manager + Worker** (`manager.enabled: true`) — a manager `StatefulSet` (1 replica, port 8765) for scheduling/DB/UI, and a worker `StatefulSet` (N replicas, agent port 8766, ingress port 8767) for stateless execution. SQLite on the manager's RWO PVC; no PostgreSQL required.

Using `StatefulSet` for standalone, manager, and worker pods ensures stable pod identity, consistent `TRAM_NODE_ID` across restarts, and proper PVC affinity so the data volume follows the pod when it reschedules.
