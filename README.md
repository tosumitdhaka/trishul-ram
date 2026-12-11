# TRAM — 🔱 Trishul Real-time Aggregation & Mediation

[![Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram-python?style=flat-square)](https://github.com/tosumitdhaka/trishul-ram-python/releases)
[![Python](https://img.shields.io/badge/Python-3.13%2B-blue?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/github/license/tosumitdhaka/trishul-ram-python?style=flat-square)](LICENSE)
[![GHCR](https://img.shields.io/badge/Container-GHCR-blue?style=flat-square&logo=github)](https://github.com/tosumitdhaka?tab=packages&repo_name=trishul-ram-python)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram-python/ci.yml?style=flat-square&label=CI)](https://github.com/tosumitdhaka/trishul-ram-python/actions)

**TRAM** is a container-native telecom data pipeline daemon. Define ingestion, transformation, and routing flows in declarative YAML and run them on a schedule, continuously, or on demand — replacing fragile glue scripts across SFTP, SNMP, gNMI, syslog, CORBA, Kafka, OpenSearch, InfluxDB, ClickHouse, and object storage.

> **Need custom connectors, MIB/telemetry workflows, or production deployment support?** Fixed-scope engineering sprints and 48-hour fixes: [trishul-dev.com/hire](https://www.trishul-dev.com/hire)

---

## Why TRAM?

```mermaid
flowchart LR
    Src["Source<br/>(24 connectors)"] --> Deser["Deserialize<br/>(12 formats)"]
    Deser --> Tx["Transforms<br/>(29 built-in + plugins)"]
    Tx --> CondA{"Condition A?"}
    Tx --> CondB{"Condition B?"}
    Tx -. "on error" .-> DLQ["DLQ / Disk Spool<br/>(/api/dlq replay)"]
    CondA --> SerA["Serialize + Per-Sink Tx"] --> SinkA["Sink A"]
    CondB --> SerB["Serialize + Per-Sink Tx"] --> SinkB["Sink B"]
```

- **Declarative YAML & Extensible Plugins:** 24 sources, 20 sinks, 12 serializers, and 29 built-in transforms out of the box, plus self-registering third-party plugins via `importlib.metadata.entry_points` (`tram.sources`, `tram.sinks`, `tram.transforms`, `tram.serializers`).
- **Modern Web UI (`v1.12.0`):** React/TypeScript UI (`trishul-ui` v0.2.0, WCAG 2.1 AA Light/Dark, strict CSP) served at `/ui/` with a 5-step pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, streaming AI workbench with staged diff preview, ticket-authenticated WebSocket live logs, Pipeline Dependency Graph (`#/graph`), HA Cluster console, RBAC/API keys/audit log, and DLQ triage. Legacy UI stays mounted at `/ui-legacy/` (`TRAM_UI_DEFAULT=legacy` or Helm `--set ui.default=legacy` for zero-rebuild rollback).
- **Stateful & Streaming Execution:** `counter_delta` (Counter32/64 wrap/reset math, rates, LRU/TTL), `window_aggregate` (epoch-aligned tumbling windows with watermark skew guard), broadcast push streams (`webhook`, `prometheus_rw`), durable stream placement, queued manual runs, and persistent DLQ disk-spool replay (`/api/dlq`).
- **Security & Observability:** Fail-closed internal auth (`TRAM_INTERNAL_AUTH_MODE=enforce`), RBAC, scoped API keys, HMAC browser auth, post-parse `${VAR}` expansion with secret masking (`?reveal_secrets=true`), IPv6/DNS SSRF guards, SFTP host-key verification, Prometheus `/metrics`, OpenTelemetry tracing, and Confluent/Apicurio schema registry integration.

<details>
<summary><strong>Full Plugin Registry</strong> (24 sources · 20 sinks · 12 serializers · 29 transforms)</summary>

| Category | Count | Keys |
|----------|-------|------|
| **Sources** | 24 | `sftp` `kafka` `rest` `snmp_trap` `snmp_poll` `syslog` `gnmi` `corba` `nats` `mqtt` `amqp` `websocket` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `elasticsearch` `prometheus_rw` `webhook` `local` `ftp` |
| **Sinks** | 20 | `sftp` `kafka` `rest` `opensearch` `snmp_trap` `mqtt` `amqp` `nats` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `websocket` `elasticsearch` `ves` `local` `ftp` |
| **Serializers** | 12 | `json` `ndjson` `csv` `xml` `avro` `parquet` `protobuf` `msgpack` `bytes` `text` `asn1` `pm_xml` |
| **Transforms** | 29 | `rename` `cast` `add_field` `drop` `filter` `value_map` `flatten` `json_flatten` `explode` `unnest` `select_from_list` `coalesce_fields` `project` `inject_meta` `aggregate` `enrich` `deduplicate` `regex_extract` `template` `mask` `validate` `sort` `limit` `jmespath` `melt` `timestamp_normalize` `hex_decode` `counter_delta` `window_aggregate` |

Install only the extras you need:

```bash
pip install "tram[kafka,snmp,avro] @ git+https://github.com/tosumitdhaka/trishul-ram-python.git@v1.12.0"
pip install "tram[all] @ git+https://github.com/tosumitdhaka/trishul-ram-python.git@v1.12.0"
```

</details>

---

## Quick Start

### Docker (GHCR — fastest)

```bash
curl -fsSL https://raw.githubusercontent.com/tosumitdhaka/trishul-ram-python/main/scripts/deploy-docker-standalone.sh | \
  bash -s -- up --ghcr --tag 1.12.0 --env 'TRAM_AUTH_USERS=admin:changeme123'
```

Open `http://localhost:8765/ui/` and sign in with the credentials passed in `TRAM_AUTH_USERS` (no default credentials are baked in).

### Local CLI

```bash
pip install "git+https://github.com/tosumitdhaka/trishul-ram-python.git@v1.12.0"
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
  --version 1.12.0 --set image.tag=1.12.0

# HA Manager + Worker (3 workers)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.12.0 --set image.tag=1.12.0 \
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

Apples-to-apples throughput measured in the same sandbox across all four releases using `v1.8.3` as baseline (higher is better):

| Workload | `v1.8.3` (Baseline) | `v1.9.0` (vs `v1.8.3`) | `v1.9.3` (vs `v1.8.3`) | `v1.10.0` (vs `v1.8.3`) |
|---|---:|---:|---:|---:|
| **End-to-End Pipelines (50,000 CDRs)** | | | | |
| E2E `s2_local_local_csv` (CSV → CSV passthrough) | 92.7k rec/s | 96.7k rec/s (1.04×) | 101.8k rec/s (1.10×) | **825.8k rec/s (8.91×)** |
| E2E `fsweep_ndjson` (NDJSON → NDJSON) | 68.8k rec/s | 89.9k rec/s (1.31×) | 92.4k rec/s (1.34×) | **338.6k rec/s (4.92×)** |
| E2E `t3_deduplicate` (JSON → dedup → JSON)\* | 73.2k rec/s | 157.0k rec/s (2.14×) | 185.5k rec/s (2.53×) | **252.8k rec/s (3.45×)** |
| E2E `t5_chain` (5-stage stateless chain) | 67.8k rec/s | 70.3k rec/s (1.04×) | 101.6k rec/s (1.50×) | **222.0k rec/s (3.28×)** |
| E2E `fsweep_json` (JSON → JSON) | 94.7k rec/s | 135.2k rec/s (1.43×) | 167.1k rec/s (1.76×) | **237.7k rec/s (2.51×)** |
| E2E `t4_counter_delta_window` (stateful delta + window) | 78.6k rec/s | 73.9k rec/s (0.94×) | 129.1k rec/s (1.64×) | **196.3k rec/s (2.50×)** |
| E2E `t1_project_filter` (JSON → filter + project) | 105.4k rec/s | 140.5k rec/s (1.33×) | 179.3k rec/s (1.70×) | **262.0k rec/s (2.49×)** |
| **Transformations (10,000 CDRs)** | | | | |
| `jmespath` (nested/dotted extraction) | 111.4k rec/s | 112.2k rec/s (1.01×) | 111.7k rec/s (1.00×) | **1.31M rec/s (11.80×)** |
| `filter` (expression predicate) | 419.9k rec/s | 432.3k rec/s (1.03×) | 3.24M rec/s (7.71×) | **3.37M rec/s (8.02×)** |
| `hex_decode` (packed IPv4 hex) | 82.4k rec/s | 83.2k rec/s (1.01×) | 83.1k rec/s (1.01×) | **471.3k rec/s (5.72×)** |
| `add_field` (derived expressions) | 203.6k rec/s | 209.8k rec/s (1.03×) | 697.7k rec/s (3.43×) | **936.2k rec/s (4.60×)** |
| `deduplicate` (10% duplicates, stateful) | 1.45M rec/s | 1.54M rec/s (1.07×) | 4.32M rec/s (2.99×) | **4.70M rec/s (3.25×)** |
| `explode` (2-element list fan-out) | 175.8k rec/s | 191.6k rec/s (1.09×) | 189.5k rec/s (1.08×) | **460.3k rec/s (2.62×)** |
| `rename` (3-field rename) | 769.6k rec/s | 740.7k rec/s (0.96×) | 1.65M rec/s (2.14×) | **1.59M rec/s (2.06×)** |
| `select_from_list` (serving cell match) | 555.2k rec/s | 618.1k rec/s (1.11×) | 574.0k rec/s (1.03×) | **990.7k rec/s (1.78×)** |
| `project` (6-field projection) | 828.8k rec/s | 753.3k rec/s (0.91×) | 1.51M rec/s (1.82×) | **1.41M rec/s (1.71×)** |
| `window_aggregate` (500 groups, 900s window) | 107.9k rec/s | 102.9k rec/s (0.95×) | 186.9k rec/s (1.73×) | **173.8k rec/s (1.61×)** |
| `counter_delta` (500 cell series × 2 counters) | 174.5k rec/s | 153.7k rec/s (0.88×) | 280.2k rec/s (1.60×) | **276.8k rec/s (1.59×)** |
| `json_flatten` (nested session object) | 338.9k rec/s | 331.0k rec/s (0.98×) | 342.3k rec/s (1.01×) | **485.6k rec/s (1.43×)** |
| `cast` (string → float/int/bool) | 687.4k rec/s | 609.3k rec/s (0.89×) | 930.6k rec/s (1.35×) | **929.5k rec/s (1.35×)** |
| `aggregate` (group by `cell_id`, `rat`) | 466.0k rec/s | 487.6k rec/s (1.05×) | 559.5k rec/s (1.20×) | **573.9k rec/s (1.23×)** |

*Methodology & hardware: Median of 5 interleaved rounds (1 warmup discarded per subprocess) across isolated git worktrees for `v1.8.3` (`2751401`), `v1.9.0` (`95c01a3`), `v1.9.3` (`474fcd6`), and `v1.10.0` (`2bc4425`) on Intel Xeon Platinum 8481C (2 vCPU, 7.8 GiB RAM, Linux 6.12), Python 3.11.2, `orjson` 3.13.0, PyArrow 26.0.1, using identical deterministic CDR datasets (`seed=42`, `scripts/perf/microbench/corpus.py`). \*In `v1.8.3`, E2E `t3_deduplicate` applied transforms per record (50,000 out); `v1.9.0+` batches transforms and outputs the deduplicated 45,001 records.*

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

*If this project helps you, please consider [starring it](https://github.com/tosumitdhaka/trishul-ram-python).*

</div>
