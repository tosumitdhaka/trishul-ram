---
layout: default
title: TRAM Documentation
---

# TRAM Documentation

**Trishul Real-time Aggregation & Mediation**

Lightweight, container-native Python daemon for telecom data pipeline orchestration.

**Version:** 1.14.2 | **Status:** Production-ready | **Python:** 3.13+

---

## Quick Links

- [GitHub Repository](https://github.com/tosumitdhaka/trishul-ram)
- [Docker Image](https://ghcr.io/tosumitdhaka/trishul-ram)
- [Helm Chart](https://ghcr.io/tosumitdhaka/charts/trishul-ram)

---

## Core Documentation

### Getting Started

- **[Architecture](architecture.md)** - System design, data flow, execution modes, cluster coordination
- **[Deployment Guide](deployment.md)** - Docker, Kubernetes, TLS, environment variables

### Features & Configuration

- **[Connectors](connectors.md)** - All sources and sinks (SFTP, Kafka, REST, SNMP, ClickHouse, etc.)
- **[Transforms](transforms.md)** - All transforms and expression syntax
- **[API Reference](api.md)** - REST API endpoints, authentication, rate limiting

### Design & Roadmap

- **[Pipeline Controller Design](archive/pipeline-controller-design.md)** - Historical design notes for the v1.1.x controller transition; current manager/worker architecture is documented in `architecture.md`
- **[Roadmap](roadmap.md)** - Planned features and version checklist
- **[v1.4.0 Plan](plans/v1.4.0_plan.md)** - Implementation-plan waves A–F: stopgaps, correctness core, security rollout, visibility/stats, enhancements, and domain gaps (GH #16–#22) with full kind-cluster verification
- **[v1.3.3 Plan](archive/v1.3.3_plan.md)** - Completed UI revalidation, shared-system consolidation, and release-close record for `1.3.3`
- **Archive**
  - **[v1.3.2 Plan](archive/v1.3.2-plan.md)** - Archived consolidated `1.3.2` design and implementation plan covering stats parity, multi-worker UDP streams, ASN.1 flattening, CDR record shaping, and batch resilience
  - **[v1.3.1 Plan](archive/v1.3.1-plan.md)** - Archived planning document for the `1.3.1` implementation slice set
  - **[v1.3.0 Plan *Architecture Change*](archive/v1.3.0-plan.md)** - Archived design document for the `1.3.0` broadcast-streams rollout

---

## Quick Start

### Local Development

```bash
pip install -e ".[dev]"
tram version
tram plugins

# Validate a pipeline
tram validate pipelines/minimal.yaml

# Run the daemon
tram daemon &

# Open web UI
open http://localhost:8765/ui/
```

### Docker

```bash
docker pull ghcr.io/tosumitdhaka/trishul-ram:latest
docker compose up
curl http://localhost:8765/api/ready
```

### Kubernetes (Helm)

Quick-start examples below use `latest`. For production, pin the chart with `--version 1.14.2` and the images with `--set image.tag=1.14.2` (manager and worker tags inherit it unless explicitly overridden).

```bash
# Standalone mode (SQLite, single pod)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set image.tag=latest

# Manager + Worker mode (3 workers, dedicated worker image)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set image.tag=latest \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set apiKey=mysecret
```

---

## Plugin Registry

| Category | Count | Examples |
|----------|-------|----------|
| **Sources** | 24 | sftp, kafka, rest, snmp_poll, snmp_trap, syslog, webhook, mqtt, amqp, nats, gnmi, sql, clickhouse, influxdb, corba, websocket, prometheus_rw |
| **Sinks** | 20 | sftp, kafka, rest, opensearch, snmp_trap, mqtt, amqp, nats, sql, clickhouse, influxdb, ves, websocket, elasticsearch |
| **Serializers** | 13 | json, ndjson, csv, xml, avro, parquet, protobuf, msgpack, bytes, text, asn1, pm_xml, pm_json |
| **Transforms** | 29 | rename, cast, filter, aggregate, jmespath, flatten, json_flatten, explode, unnest, select_from_list, coalesce_fields, project, inject_meta, melt, deduplicate, mask, validate, template, enrich, hex_decode, sort, limit, value_map, regex_extract, timestamp_normalize, counter_delta, window_aggregate |

---

## Key Features

### Pipeline Management
- YAML-based pipeline definitions with `${ENV_VAR}` substitution
- Hot-reload via REST API or file watcher
- Versioning and rollback support
- Pipeline templates library

### Execution Modes
- **Batch**: Interval, cron, or manual trigger
- **Stream**: Continuous processing (Kafka, NATS, webhooks)
- **Parallel workers**: Multi-threaded processing per pipeline

### Observability
- Live metrics dashboard (records, errors, latency)
- Prometheus metrics export
- OpenTelemetry tracing
- Per-pipeline run history

### Reliability
- Dead Letter Queue (DLQ) for failed records
- Per-sink retry with exponential backoff
- Circuit breakers for failing sinks
- Rate limiting per pipeline

### Web UI (`v1.12.0+`)
- React 19 + TypeScript UI (`trishul-ui` v0.2.0, light/dark themes, strict CSP) served at `/ui/`. Browser checks cover keyboard focus and selected contrast pairs; see the [open UI follow-up](reviews/v1.14.1-ui-follow-up.md#remaining-work-in-implementation-order). As of `v1.14.0`, the frozen legacy UI mount at `/ui-legacy/` is disabled by default (`TRAM_ENABLE_LEGACY_UI=false`; opt-in with `TRAM_ENABLE_LEGACY_UI=true` for the admin-only Classic UI link, or `TRAM_UI_DEFAULT=legacy` / Helm `--set ui.default=legacy` for zero-rebuild rollback)
- 5-step schema-driven pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, and streaming AI workbench with staged diff preview
- Ticket-authenticated WebSocket live logs, Pipeline Dependency Graph (`#/graph`), HA Cluster console with standby read-only guards, and DLQ triage
- RBAC role-gated authoring, scoped API keys, audit log, alert rules & evaluation history, and MIB/schema file management

### Cluster Mode / Manager + Worker (v1.2.0+)
- **Manager** StatefulSet — scheduler, DB, and UI; dispatches runs to workers via HTTP
- **Worker** StatefulSet — stateless executors; internal agent on `:8766`, ingress-only webhook receiver on `:8767`
- Dedicated `Dockerfile.worker` — lighter image without apscheduler/sqlalchemy/UI
- Least-loaded dispatch plus multi-worker placement for HTTP push streams
- `TRAM_MODE=manager` / `TRAM_MODE=worker` — SQLite on manager PVC is sufficient (single writer)
- `PipelineController` — unified pipeline lifecycle authority; core lifecycle states are `scheduled`, `running`, `stopped`, `error`, with `degraded` / `reconciling` surfaced for multi-worker placements in v1.3.0

### Security
- API key authentication
- Browser session authentication (HMAC tokens, shared secret via `tram-auth` K8s secret)
- TLS/HTTPS support
- Rate limiting per IP

---

## Architecture Overview

```
Source → Deserialize → Transform → [per-sink routing] → Serialize → Sink
                                            ↓
                                    (on any error)
                                            ↓
                                        DLQ sink
```

**Plugin-based architecture:**
- All connectors, transforms, and serializers are plugins
- Self-register via decorators at import time
- Zero core engine changes to add new plugins

---

## Documentation Structure

```
docs/
├── index.md                      # This page
├── architecture.md               # System design, data flow, manager+worker
├── api.md                        # REST API reference
├── connectors.md                 # All sources and sinks
├── deployment.md                 # Docker, k8s, environment variables
├── transforms.md                 # Transform reference
├── changelog.md                  # Full release history
├── checklist.md                  # Development & release checklist
├── roadmap.md                    # Planned features and version checklist
├── plans/                        # Implementation plan, approved design docs, v1.4.0 release record
├── reviews/                      # Code/domain/UI reviews, RCA reports, kind verification
├── ideas/                        # Analysis and improvement notes
└── archive/                      # Historical plans (v1.3.0–v1.3.3) and controller design notes
```

---

## Support & Contributing

- **Issues**: [GitHub Issues](https://github.com/tosumitdhaka/trishul-ram/issues)
- **Discussions**: [GitHub Discussions](https://github.com/tosumitdhaka/trishul-ram/discussions)
- **License**: Apache 2.0

---

## Version History

See [changelog.md](changelog.md) for detailed release notes.

**Current Release:** [v1.14.2](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.14.2) (2026-12-31)
- Targeted pipeline correctness fixes and measured improvements to file tracking, process-shard reference retention, raw passthrough, CSV/NDJSON handling, membership checks and eligible YAML loads. See the [benchmark report](benchmarks/v1.14.2-performance-report.md) and [remaining audit findings](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/docs/reviews/next-release-performance-backlog.md).
- Tagged release gate, container/chart publishing and [actual published-artifact smoke](https://github.com/tosumitdhaka/trishul-ram/actions/runs/53013729394) passed; a scoped maintainer exception substituted automated deployed checks for a personal human UI click-through.

**[v1.14.1](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.14.1)** (2026-12-30)
- Editor draft/save safety, cancellable long-running requests, stale response guards, keyboard focus and live log polling improvements in Classic and Next.
- Pipelined batch EOF and writer-failure fixes, numeric non-root container UID and fail-fast deployment gate. Remaining UI work is tracked in the [follow-up backlog](reviews/v1.14.1-ui-follow-up.md#remaining-work-in-implementation-order).

**v1.14.0** (2026-12-12)
- Comprehensive 9-phase remediation resolving all 92 audit findings across Performance Optimization (`P1–P20`), Code Quality/Bugs/Security (`Q1–Q19`), Manager–Worker Distributed Workflow (`M1–M20`), and Web UI Functional Gaps, Accessibility & Visual Polish (`U1–U18`, `D1–D15`)
- Security & HA hardening: fail-closed DNS/IP-pinned SSRF transport (`PinnedIPTransport`, `TRAM_ALLOW_PRIVATE_TARGETS`), admin-only `?reveal_secrets=true`, fail-closed YAML masking, Bedrock model ID validation, DB-server-clock HA leases with standby `503` (`Retry-After: 2`, `X-Tram-Standby: true`), periodic worker journal GC (`TRAM_JOURNAL_GC_INTERVAL_SECONDS`), `POST /agent/journal/recover-clock`, and `TRAM_ENABLE_LEGACY_UI=false` default

**v1.13.0** (2026-12-11)
- Messaging connector hardening (`#61`) & core fixes (`#69`): `paho-mqtt>=2.0` `CallbackAPIVersion.VERSION2`, QoS validation, persistent `MqttSink` with bounded publish timeout, optional AMQP queue/exchange declarations, NATS clean `stop()`, single-worker `workers.list` pinning, and `window_aggregate` `max_groups` cap
- Telecom quick wins (`#66`): zero-dependency 3GPP TS 28.550 `pm_json` serializer (`parse` + `serialize` with `pm_xml` interop) and `add_field` RF math helpers (`log10` and safe bounded `pow`)

**v1.12.0** (2026-12-10)
- React 19 + TypeScript Web UI overhaul (`tram/ui-next/`, `trishul-ui` v0.2.0, WCAG 2.1 AA Light/Dark, strict CSP) with zero-downtime `/ui/` cutover and instant `/ui-legacy/` rollback (`TRAM_UI_DEFAULT=legacy`)
- 5-step Pipeline Wizard, CodeMirror 6 YAML editor with live diagnostics, streaming AI workbench with staged diff preview, WebSocket live logs, Pipeline Dependency Graph (`#/graph`), HA Cluster console, RBAC/API keys/audit log, and DLQ triage

**v1.11.0** (2026-12-10)
- Connector & scheduler hardening: gNMI mTLS client certificates (`#59`), OpenSearch `429` `Retry-After` backoff & S3 multipart upload (`#60`), Kafka rebalance/offset-commit & producer error handling (`#58`), scheduler IANA timezone/misfire & `window_aggregate` `align_timezone`
- DB-backed Active/Standby Manager HA leader election with `fencing_epoch` (`#68`), WebSocket live log tail & cron-scheduled alerts (`#62`), and RBAC roles, scoped API keys, and immutable audit log (`#63`)

**v1.10.0** (2026-12-10)
- Four-wave backend data-plane optimization: AST-compiled stateless transform fusion, stateful `apply_batch()`, same-serializer byte passthrough, zero-dict `pyarrow.compute` columnar lane, core `orjson`, and transform/serializer micro-optimizations

**v1.9.0** (2026-12-08)
- Security & runtime hardening (post-parse `${VAR}` expansion, fail-closed internal auth, SSRF guards, secret masking, `trishul-smi`/`trishul-snmp` upgrades, SQLite WAL, CodeMirror 6, DLQ spool UI, and third-party `entry_points` plugins)

**v1.4.5** (2026-09-23)
- SNMP poll data-integrity pass (GH #32, #33, #35, #36): tuple-space WALK subtree boundaries, refuse instead of silently collapsing rows on `classify` + no `yield_rows`, layered INTEGER classification (code-default label patterns `*Id,*ID,*Index,*Port`; `*Vdom` removed with a documented migration), and structured index grouping with `_index`/`_index_parts`
- Browser-harness hardening: lazy page-chunk init errors surface loudly (console + toast), and pipeline-create navigation uses the response's authoritative `created.name`
- BuildKit cache mounts for pip and npm in the Dockerfiles

**v1.4.0** (2026-09-16)
- Correctness & security core: threaded batch-path rework (bounded in-flight chunks, deferred source finalize — the #16 OOMKill root cause), alert-rule edits persist across restarts, watcher delete stops pipelines, syslog RFC 6587 framing + concurrent TCP, internal-surface auth (`TRAM_INTERNAL_AUTH_MODE`), webhook body-size limit, Kafka at-least-once default
- Visibility: durable count=1 stream placements with manager-restart adoption, worker-death recovery, and config-drift redispatch (GH #17); live mid-run dashboard stats (GH #22); linear-time `json_flatten`/`explode` (GH #18)
- Enhancements: ASN.1 `split_path` (GH #19), queued manual runs — durable, auto-dispatched on capacity (GH #21), templates-page action contract (GH #20)
- Stateful transforms: `counter_delta` (Counter32/64 wrap correction, per-second rates) and `window_aggregate` (epoch-aligned tumbling windows, watermark finalization) with durable per-pipeline state
- Domain gaps: local/SFTP file-done guards, gNMI subscription modes + reconnect, CORBA dedupe window, `source_timezone` for timestamp normalization
- Worker memory: `MALLOC_ARENA_MAX=2` + `post_batch_cleanup` default on + schema-cache LRU — kind-verified with a 13-run threaded RSS soak, stable peak, zero OOMKills

**v1.3.3** (2026-05-01)
- Full UI revalidation completed across Dashboard, Pipelines, Detail, Editor, Runs, Cluster, Templates, Settings, MIBs, Schemas, and Plugins in both manager and standalone mode
- Dashboard overview now uses shared records/bytes in/out cards, a bytes-processed load chart with metric toggle and bucket tooltip, contextual `Run now` handling for manual pipelines, and manual refresh
- Cluster now presents runtime state first, merged input/output traffic summaries, per-worker processed records/bytes totals, and clearer active pipeline/live metric truth
- Shell, route aliases, and shared renderers were consolidated: `#templates` now resolves through Pipelines, hash navigation preserves browser history, login boot no longer flashes unauthorized errors, and shared YAML diff/run-monitor helpers back the main flows
- Pipeline detail/version flows were tightened with version dedupe, scoped version YAML caching, rollback correctness, shared compare/view/download tooling, and visible failed-run reasons for no-worker batch dispatch
- Schemas/MIBs/template/settings surfaces were normalized onto the shared UI system, including search, theme-safe modal/result chrome, and raw-source-aware MIB management

**v1.3.2** (2026-04-21)
- Standalone live stats: local stream runs now feed `StatsStore` so `/api/pipelines/{name}/placement` returns a live single-slot view in standalone mode
- Manager operational metrics: 8 new `tram_mgr_*` Prometheus series for dispatch, redispatch, reconcile actions, placement status, worker health, and callback receipt; `/metrics` is process-local
- UDP multi-worker streams: `syslog` and `snmp_trap` sources work in manager mode with `kubernetes: enabled: true`; per-pipeline NodePort Services; `count: N` uses manual Endpoints pinned to dispatched workers; L012 enforces the kubernetes requirement
- ASN.1 decode improvements: concatenated BER multi-record split, ordered `message_classes` fallback, and the explicit `json_flatten` / `hex_decode` shaping path
- CDR shaping primitives: dotted-path support across core transforms plus `select_from_list`, `coalesce_fields`, `project`, conditional `drop`, and narrow wildcard path support for explicit LTE/SGW/PGW mediation pipelines
- Batch resilience: `BatchReconciler` adopts or clears lost worker-owned batch runs after manager restart or worker loss, reusing the normal final status path
- Large-file batch efficiency: `record_chunk_size` enables bounded serial batch decode windows, and ASN.1 BER payloads now support incremental record parsing instead of one giant in-memory decode
- Safer batch file output: serial batch `csv` / `ndjson` sinks stage temp files per source unit, publish only on successful source completion, and run post-batch heap cleanup by default (`post_batch_cleanup`; opt out with `post_batch_cleanup: false`)

**v1.3.1** (2026-04-20)
- `workers.count: N` and `workers.list` placement behavior are now implemented for multi-worker push streams in manager mode
- Dedicated per-pipeline Kubernetes Services are available for active `webhook` and `prometheus_rw` streams, including pinned-worker `workers.list` endpoints
- File sinks support shared source filename variables, executor-side `{field.*}` partitioning, and append-mode rolling via `max_records`, `max_time`, and `max_bytes`
- SNMP connectors now target `pysnmp>=7,<8`, and the `1.3.1` pass was revalidated on a live kind cluster for placement, ingress, and scale-down recovery

**v1.2.0** (2026-04-10)
- Manager + Worker mode (`TRAM_MODE=manager/worker`) — replaces shared-DB cluster model
- `Dockerfile.worker` — dedicated worker image without scheduler/DB/UI
- Helm: manager/worker split introduced; SQLite on RWO PVC (no PostgreSQL required)
- `WorkerPool` — health polling, dispatch, run-complete callback handling

**v1.1.4**
- `PipelineController` — unified pipeline lifecycle authority; 4-state machine
- `melt` transform; SNMP fixes; DB-backed `runtime_status`

---

*Last updated: 2026-12-12*
