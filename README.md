# TRAM — 🔱 Trishul Real-time Aggregation & Mediation

[![Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram?style=flat-square)](https://github.com/tosumitdhaka/trishul-ram/releases)
[![Python](https://img.shields.io/badge/Python-3.13%2B-blue?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/github/license/tosumitdhaka/trishul-ram?style=flat-square)](LICENSE)
[![GHCR](https://img.shields.io/badge/Container-GHCR-blue?style=flat-square&logo=github)](https://github.com/tosumitdhaka?tab=packages&repo_name=trishul-ram)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram/ci.yml?style=flat-square&label=CI)](https://github.com/tosumitdhaka/trishul-ram/actions)

**TRAM** is a container-native telecom data pipeline daemon. Define ingestion, transformation, and routing flows in declarative YAML and run them on a schedule, continuously, or on demand — replacing fragile glue scripts across SFTP, SNMP, gNMI, syslog, CORBA, Kafka, OpenSearch, InfluxDB, ClickHouse, and object storage.

> **Need custom connectors, MIB/telemetry workflows, or production deployment support?** Fixed-scope engineering sprints and 48-hour fixes: [trishul-dev.com/hire](https://www.trishul-dev.com/hire)

---

## Why TRAM?

```mermaid
flowchart LR
    Src["Source<br/>(24 connectors)"] --> Deser["Deserialize<br/>(13 formats)"]
    Deser --> Tx["Transforms<br/>(29 built-in + plugins)"]
    Tx --> CondA{"Condition A?"}
    Tx --> CondB{"Condition B?"}
    Tx -. "on error" .-> DLQ["DLQ / Disk Spool<br/>(/api/dlq replay)"]
    CondA --> SerA["Serialize + Per-Sink Tx"] --> SinkA["Sink A"]
    CondB --> SerB["Serialize + Per-Sink Tx"] --> SinkB["Sink B"]
```

- **Declarative YAML & Extensible Plugins:** 24 sources, 20 sinks, 13 serializers, and 29 built-in transforms out of the box, plus self-registering third-party plugins via `importlib.metadata.entry_points` (`tram.sources`, `tram.sinks`, `tram.transforms`, `tram.serializers`).
- **Modern Web UI (`v1.12.0+`):** React/TypeScript UI (`trishul-ui` v0.2.0, WCAG 2.1 AA Light/Dark, strict CSP) served at `/ui/` with a 5-step pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, streaming AI workbench with staged diff preview, ticket-authenticated WebSocket live logs, Pipeline Dependency Graph (`#/graph`), HA Cluster console with standby read-only guards, RBAC role-gated authoring/API keys/audit log, and DLQ triage. Legacy `/ui-legacy/` mount is opt-in as of `v1.14.0` (`TRAM_ENABLE_LEGACY_UI=false` by default; set `TRAM_ENABLE_LEGACY_UI=true` for the admin-only Classic UI link or `TRAM_UI_DEFAULT=legacy` / Helm `--set ui.default=legacy` for zero-rebuild rollback).
- **Stateful & Streaming Execution:** `counter_delta` (Counter32/64 wrap/reset math, rates, LRU/TTL), `window_aggregate` (epoch-aligned tumbling windows with watermark skew guard), broadcast push streams (`webhook`, `prometheus_rw`), durable stream placement, queued manual runs, and persistent DLQ disk-spool replay (`/api/dlq`).
- **Security & Observability:** Fail-closed internal auth (`TRAM_INTERNAL_AUTH_MODE=enforce`), RBAC, scoped API keys, HMAC browser auth, post-parse `${VAR}` expansion with fail-closed YAML secret masking (admin-only `?reveal_secrets=true`), fail-closed DNS/IP-pinned SSRF guards (`PinnedIPTransport`, `TRAM_ALLOW_PRIVATE_TARGETS`), Bedrock model ID validation, SFTP host-key verification, Prometheus `/metrics` (`serviceMonitor.worker.enabled`), OpenTelemetry tracing, and Confluent/Apicurio schema registry integration.

<details>
<summary><strong>Full Plugin Registry</strong> (24 sources · 20 sinks · 13 serializers · 29 transforms)</summary>

| Category | Count | Keys |
|----------|-------|------|
| **Sources** | 24 | `sftp` `kafka` `rest` `snmp_trap` `snmp_poll` `syslog` `gnmi` `corba` `nats` `mqtt` `amqp` `websocket` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `elasticsearch` `prometheus_rw` `webhook` `local` `ftp` |
| **Sinks** | 20 | `sftp` `kafka` `rest` `opensearch` `snmp_trap` `mqtt` `amqp` `nats` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `websocket` `elasticsearch` `ves` `local` `ftp` |
| **Serializers** | 13 | `json` `ndjson` `csv` `xml` `avro` `parquet` `protobuf` `msgpack` `bytes` `text` `asn1` `pm_xml` `pm_json` |
| **Transforms** | 29 | `rename` `cast` `add_field` `drop` `filter` `value_map` `flatten` `json_flatten` `explode` `unnest` `select_from_list` `coalesce_fields` `project` `inject_meta` `aggregate` `enrich` `deduplicate` `regex_extract` `template` `mask` `validate` `sort` `limit` `jmespath` `melt` `timestamp_normalize` `hex_decode` `counter_delta` `window_aggregate` |

Install only the extras you need:

```bash
pip install "tram[kafka,snmp,avro] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
pip install "tram[all] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
```

</details>

---

## Quick Start

### Docker (GHCR — fastest)

```bash
curl -fsSL https://raw.githubusercontent.com/tosumitdhaka/trishul-ram/main/scripts/deploy-docker-standalone.sh | \
  bash -s -- up --ghcr --tag 1.14.0 --env 'TRAM_AUTH_USERS=admin:changeme123'
```

Open `http://localhost:8765/ui/` and sign in with the credentials passed in `TRAM_AUTH_USERS` (no default credentials are baked in).

### Local CLI

```bash
pip install "git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
tram version
tram plugins --json

# Scaffold, validate, and dry-run a pipeline
tram pipeline init pm-ingest --output pipelines/pm-ingest.yaml
tram validate pipelines/pm-ingest.yaml
tram run pipelines/pm-ingest.yaml --dry-run

# Start the daemon + Web UI
tram daemon &
open http://localhost:8765/ui/
```

### Kubernetes (Helm)

```bash
# Standalone
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.0 --set image.tag=1.14.0

# HA Manager + Worker (3 workers)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.0 --set image.tag=1.14.0 \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set apiKey=mysecret
```

### Example Pipeline (PM Counters: SFTP → Kafka & OpenSearch)

```yaml
name: pm-cell-counters
source:
  type: sftp
  host: ${NE_HOST}
  remote_path: /export/pm/
  file_pattern: "A*.csv"

serializer_in:
  type: csv

transforms:
  - type: rename
    fields: {measObjLdn: cell_id, pmRrcConnMax: rrc_conn_max}
  - type: cast
    fields: {rrc_conn_max: int}
  - type: filter
    condition: "rrc_conn_max >= 0"

sinks:
  - type: kafka
    topic: pm-raw
  - type: opensearch
    index: pm-hourly
    condition: "rrc_conn_max > 1000"   # route only high-load cells

schedule:
  type: interval
  interval_seconds: 300
```

More ready-to-run telecom templates (SNMP Traps, gNMI streaming telemetry, Syslog, CORBA/ASN.1) live in [`pipelines/`](pipelines/) and [docs/connectors.md](docs/connectors.md).

---

## Architecture

| Mode | When to use |
|------|-------------|
| **Standalone** (default) | Single container/pod running scheduler, SQLite (WAL), Web UI, and pipeline execution. Simplest setup for edge sites or dev. |
| **HA Manager + Worker** | Horizontal execution scaling on Kubernetes. Manager runs as a StatefulSet; workers execute pipelines with a durable run journal (`/var/lib/tram/worker/journal.db`), zero-RBAC `ServiceAccount`, Drain/Resume controls (`/api/cluster/nodes/{drain,resume}`), internal agent `:8766`, and `/webhooks/*` ingress on `:8767`. |

See [docs/architecture.md](docs/architecture.md) and [docs/deployment.md](docs/deployment.md) for deployment topologies, TLS, and environment variable references.

---

## Performance Benchmarks (`v1.8.3` → `v1.10.0`)

Apples-to-apples throughput and peak memory measured on a single pinned vCPU with a 2 GiB address-space cap across all four releases using `v1.8.3` as baseline (higher rec/s is better; lower Peak RSS is better):

| Workload | `v1.8.3` (Baseline) | `v1.9.0` (vs `v1.8.3`) | `v1.9.3` (vs `v1.8.3`) | `v1.10.0` (vs `v1.8.3`) |
|---|---:|---:|---:|---:|
| **End-to-End Pipelines (50,000 CDRs · rec/s · Peak RSS)** | | | | |
| E2E `s2_local_local_csv` (CSV → CSV passthrough) | 89.1k · 193 MB | 90.9k (1.02×) · 193 MB | 100.4k (1.13×) · 194 MB | **1.18M (13.28×) · 72 MB** |
| E2E `fsweep_ndjson` (NDJSON → NDJSON) | 75.3k · 278 MB | 96.7k (1.28×) · 571 MB | 98.3k (1.31×) · 570 MB | **238.8k (3.17×) · 176 MB** |
| E2E `t3_deduplicate` (JSON → dedup → JSON)\* | 97.1k · 215 MB | 196.2k (2.02×) · 204 MB | 195.6k (2.01×) · 204 MB | **224.2k (2.31×) · 205 MB** |
| E2E `t5_chain` (5-stage stateless chain) | 63.9k · 175 MB | 76.9k (1.20×) · 245 MB | 117.7k (1.84×) · 245 MB | **226.7k (3.55×) · 205 MB** |
| E2E `fsweep_json` (JSON → JSON) | 96.6k · 215 MB | 186.8k (1.93×) · 204 MB | 192.3k (1.99×) · 204 MB | **271.4k (2.81×) · 205 MB** |
| E2E `t4_counter_delta_window` (stateful delta + window) | 74.6k · 78 MB | 71.0k (0.95×) · 105 MB | 113.8k (1.53×) · 93 MB | **158.9k (2.13×) · 94 MB** |
| E2E `t1_project_filter` (JSON → filter + project) | 107.3k · 175 MB | 126.9k (1.18×) · 204 MB | 207.8k (1.94×) · 204 MB | **283.7k (2.64×) · 205 MB** |
| **Transformations (10,000 CDRs · rec/s)** | | | | |
| `jmespath` (nested/dotted extraction) | 99.2k rec/s | 97.1k rec/s (0.98×) | 98.9k rec/s (1.00×) | **1.60M rec/s (16.14×)** |
| `filter` (expression predicate) | 402.3k rec/s | 409.6k rec/s (1.02×) | 3.70M rec/s (9.19×) | **3.61M rec/s (8.97×)** |
| `hex_decode` (packed IPv4 hex) | 81.1k rec/s | 80.6k rec/s (0.99×) | 80.1k rec/s (0.99×) | **431.8k rec/s (5.32×)** |
| `add_field` (derived expressions) | 188.5k rec/s | 199.1k rec/s (1.06×) | 661.6k rec/s (3.51×) | **685.6k rec/s (3.64×)** |
| `deduplicate` (10% duplicates, stateful) | 1.74M rec/s | 1.76M rec/s (1.01×) | 5.82M rec/s (3.34×) | **5.56M rec/s (3.19×)** |
| `explode` (2-element list fan-out) | 178.9k rec/s | 168.7k rec/s (0.94×) | 174.0k rec/s (0.97×) | **410.4k rec/s (2.29×)** |
| `rename` (3-field rename) | 574.3k rec/s | 574.1k rec/s (1.00×) | 899.0k rec/s (1.57×) | **877.7k rec/s (1.53×)** |
| `select_from_list` (serving cell match) | 495.4k rec/s | 497.7k rec/s (1.00×) | 485.4k rec/s (0.98×) | **830.1k rec/s (1.68×)** |
| `project` (6-field projection) | 721.1k rec/s | 721.7k rec/s (1.00×) | 1.73M rec/s (2.40×) | **1.69M rec/s (2.34×)** |
| `window_aggregate` (500 groups, 900s window) | 117.5k rec/s | 109.9k rec/s (0.94×) | 167.9k rec/s (1.43×) | **175.8k rec/s (1.50×)** |
| `counter_delta` (500 cell series × 2 counters) | 177.8k rec/s | 144.9k rec/s (0.82×) | 245.7k rec/s (1.38×) | **264.1k rec/s (1.49×)** |
| `json_flatten` (nested session object) | 292.1k rec/s | 295.3k rec/s (1.01×) | 300.8k rec/s (1.03×) | **396.9k rec/s (1.36×)** |
| `cast` (string → float/int/bool) | 689.5k rec/s | 692.5k rec/s (1.00×) | 980.9k rec/s (1.42×) | **1.02M rec/s (1.48×)** |
| `aggregate` (group by `cell_id`, `rat`) | 415.4k rec/s | 412.6k rec/s (0.99×) | 466.8k rec/s (1.12×) | **478.6k rec/s (1.15×)** |

*Methodology & hardware: Median of 5 interleaved rounds (rotating tag order each round, 1 warmup discarded per fresh isolated subprocess) across read-only tag exports for `v1.8.3` (`2751401`), `v1.9.0` (`95c01a3`), `v1.9.3` (`474fcd6`), and `v1.10.0` (`2bc4425`), pinned to 1 vCPU (`taskset -c 0`) with a 2 GiB cap (`prlimit --as=2147483648`) on Intel Xeon Platinum 8481C (Linux 6.12), CPython 3.13.18, `orjson` 3.13.0, and `pydantic` 2.14.4, using identical deterministic CDR datasets (`seed=42`, `scripts/perf/microbench/corpus.py`). Peak RSS is per-process `resource.getrusage(RUSAGE_SELF).ru_maxrss` (MiB, median across isolated runs from a minimal-RSS parent). \*In `v1.8.3`, E2E `t3_deduplicate` applied transforms per record (50,000 out); `v1.9.0+` batches transforms and outputs the deduplicated 45,001 records.*

See [docs/benchmarks/v1.10-performance-report.md](docs/benchmarks/v1.10-performance-report.md) for wave-by-wave attribution (including Arrow columnar & serializer numbers) and [docs/benchmarks/release-log.md](docs/benchmarks/release-log.md) for the full release history.

---

## Documentation

| Document | Contents |
|----------|----------|
| [Architecture](docs/architecture.md) | System design, execution modes, Manager + Worker internals |
| [Connectors](docs/connectors.md) | All 24 sources and 20 sinks — config reference, SNMPv3, retry/circuit-breaker |
| [Transforms](docs/transforms.md) | All 29 transforms and condition expression syntax |
| [API Reference](docs/api.md) | REST API endpoints, RBAC/API keys, audit log, rate limiting |
| [Deployment](docs/deployment.md) | Docker, Kubernetes/Helm, TLS, environment variables |
| [Performance Report](docs/benchmarks/v1.10-performance-report.md) | Wave 1–4 optimization attribution, serializers, and Arrow columnar lane |
| [SNMP Polling Performance](docs/snmp-polling-performance.md) | `trishul-smi` / `trishul-snmp` benchmarks and tuning |
| [Roadmap](docs/roadmap.md) | Planned features and open milestones |
| [Changelog](docs/changelog.md) | Full release history |

---

## Development

```bash
pip install -e ".[dev]"
pytest tests/unit/        # unit tests — no network required
pytest tests/integration/ # integration tests (SFTP, Kafka, schema registry)
ruff check .              # lint
```

---

## Commercial Support & Custom Work

Custom connectors, serializers, stateful transforms, production Kubernetes/Helm deployments, and end-to-end telecom mediation pipelines: reach out via [trishul-dev.com/hire](https://www.trishul-dev.com/hire) or [sumitdhaka@trishul-dev.com](mailto:sumitdhaka@trishul-dev.com).

---

<div align="center">

**Made with 🔱 by [Sumit Dhaka](https://github.com/tosumitdhaka)**

[![GitHub](https://img.shields.io/badge/GitHub-tosumitdhaka-181717?style=for-the-badge&logo=github)](https://github.com/tosumitdhaka)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-0077B5?style=for-the-badge&logo=linkedin)](https://www.linkedin.com/in/sumit-dhaka-a5a796b3/)

*If this project helps you, please consider [starring it](https://github.com/tosumitdhaka/trishul-ram).*

</div>
