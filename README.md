# TRAM — 🔱 Trishul Real-time Aggregation & Mediation

> A container-native telecom data pipeline daemon.
> Define your data flows in YAML. TRAM runs them — on a schedule, continuously, or on demand.

[![Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram-python?style=flat-square)](https://github.com/tosumitdhaka/trishul-ram-python/releases)
[![License](https://img.shields.io/github/license/tosumitdhaka/trishul-ram-python?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.13%2B-blue?style=flat-square)](https://www.python.org/)
[![GHCR](https://img.shields.io/badge/Container-GHCR-blue?style=flat-square&logo=github)](https://github.com/tosumitdhaka?tab=packages&repo_name=trishul-ram-python)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram-python/ci.yml?style=flat-square&label=CI)](https://github.com/tosumitdhaka/trishul-ram-python/actions)

> **Need custom integration, MIB/telemetry workflows, or production deployment support?** Fixed-scope engineering sprints and 48-hour fixes: [trishul-dev.com/hire](https://www.trishul-dev.com/hire)

---

## Why TRAM?

Telecom networks emit data across dozens of protocols and formats — PM counters over SFTP, fault events over SNMP, streaming telemetry over gNMI, logs over syslog, CDRs over CORBA. Moving that data into Kafka, OpenSearch, InfluxDB, ClickHouse, or object storage usually turns into a fleet of fragile glue scripts.

**TRAM replaces that glue** with declarative YAML pipelines, a built-in web UI (guided creation wizard, CodeMirror 6 YAML editor, streaming AI assistant, and DLQ browser/replay), horizontal Manager + Worker scaling on Kubernetes, and production-grade security and observability out of the box.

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

---

## Quick Start

### 1. Run with Docker (GHCR — fastest)

```bash
curl -fsSL https://raw.githubusercontent.com/tosumitdhaka/trishul-ram-python/main/scripts/deploy-docker-standalone.sh | \
  bash -s -- up --ghcr --tag 1.12.0 --env 'TRAM_AUTH_USERS=admin:changeme123'
```

Open `http://localhost:8765/ui/` and sign in with the credentials you passed in `TRAM_AUTH_USERS` (no default credentials are baked in). See [docs/deployment.md](docs/deployment.md) for all standalone script flags, volume mounts, and Compose options.

### 2. Install from GitHub (CLI & local dev)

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

---

## Example Pipeline (PM Counters: SFTP → Kafka & OpenSearch)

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
    condition: "rrc_conn_max > 1000"   # route only high-load cells to OpenSearch

schedule:
  type: interval
  interval_seconds: 300
```

<details>
<summary><strong>More Telecom Use Cases</strong> (SNMP Traps → Ticketing, gNMI → InfluxDB, Syslog → OpenSearch, CORBA → Kafka)</summary>

#### Fault Event Mediation (SNMP Traps → Ticketing & Kafka)

```yaml
name: snmp-fault-mediation
source:
  type: snmp_trap
  host: 0.0.0.0
  port: 162
  mib_dirs: [/data/mibs]
  mib_modules: [IF-MIB, ENTITY-MIB]
  resolve_oids: true

transforms:
  - type: value_map
    field: severity
    mapping: {1: critical, 2: major, 3: minor, 4: warning}
  - type: add_field
    fields: {source_system: tram, region: ${REGION}}

sinks:
  - type: rest
    url: ${TICKET_API}/events
    method: POST
    condition: "severity in ['critical', 'major']"
  - type: kafka
    topic: fm-all

schedule:
  type: stream
```

#### Streaming Telemetry (gNMI → InfluxDB)

```yaml
name: gnmi-interface-counters
source:
  type: gnmi
  host: ${ROUTER_HOST}
  port: 57400
  tls: true
  username: ${GNMI_USER}
  password: ${GNMI_PASS}
  subscriptions:
    - path: /interfaces/interface/state/counters
      mode: stream

serializer_in:
  type: protobuf
  schema_file: /schemas/gnmi.proto
  message_class: Notification

transforms:
  - type: jmespath
    fields:
      iface: path
      rx: val.in_octets
      tx: val.out_octets
  - type: cast
    fields: {rx: int, tx: int}

sinks:
  - type: influxdb
    url: ${INFLUX_URL}
    token: ${INFLUX_TOKEN}
    org: ${INFLUX_ORG}
    bucket: telemetry
    measurement: interface_counters

schedule:
  type: stream
```

#### Log Aggregation (Syslog → OpenSearch)

```yaml
name: syslog-to-opensearch
source:
  type: syslog
  host: 0.0.0.0
  port: 514

transforms:
  - type: regex_extract
    field: message
    pattern: "(?P<facility>\\w+)\\[(?P<pid>\\d+)\\]: (?P<body>.*)"
  - type: mask
    fields: [password, secret, community_string]
  - type: timestamp_normalize
    fields: [timestamp]
    output_format: iso

sinks:
  - type: opensearch
    hosts: [${OS_HOST}]
    index: "syslog-{facility}"

schedule:
  type: stream
```

#### Multi-Format Protocol Mediation (CORBA → Kafka)

```yaml
name: corba-pm-to-kafka
source:
  type: corba
  ior: ${CORBA_IOR}
  operation: getPMData
  args: {granularity: 15min}

serializer_in:
  type: asn1

transforms:
  - type: flatten
  - type: rename
    fields: {measValue: value, measType: counter}

sinks:
  - type: kafka
    brokers: [${KAFKA_BROKERS}]
    topic: pm-corba

schedule:
  type: interval
  interval_seconds: 900
```

</details>

---

## Performance (`v1.10.0` Benchmarks)

**2-vCPU Container A/B** (`v1.9.3` baseline vs `v1.10.0` across 4 optimization waves, Python 3.11.2, PyArrow 26.0.1, `orjson`, 50,000-record E2E & microbenchmarks):

| Workload | `v1.9.3` Baseline | `v1.10.0` | Delta |
|---|---|---|---|
| E2E `s2_local_local_csv` (50k CSV→CSV passthrough) | `111.7k rec/s` (`0.4478s`) | **`2.06M rec/s`** (`0.0243s`) | **18.43× faster** |
| E2E `t5_chain` (5-stage stateless chain, 50k) | `100.1k rec/s` (`0.4996s`) | **`254.8k rec/s`** (`0.1962s`) | **2.55× faster** |
| E2E `t4_counter_delta_window` (stateful, 50k) | `130.6k rec/s` (`0.3829s`) | **`224.7k rec/s`** (`0.2225s`) | **1.72× faster** |
| E2E `fsweep_json` (JSON→JSON sweep, 50k) | `206.0k rec/s` (`0.2427s`) | **`342.0k rec/s`** (`0.1462s`) | **1.66× faster** |
| Arrow Columnar CSV (`pyarrow.compute`, 50k) | `164.8k rec/s` (`0.3034s`) | **`641.8k rec/s`** (`0.0779s`) | **3.89× faster** |
| Arrow Columnar Parquet (`pyarrow.compute`, 50k) | `234.4k rec/s` (`0.2133s`) | **`823.7k rec/s`** (`0.0607s`) | **3.51× faster** |
| `jmespath` transform (flat/dotted fast path) | `110.4k rec/s` | **`1.58M rec/s`** (`0.63 µs/rec`) | **14.31× faster** |
| `hex_decode` transform (TBCD table + `inet_ntop`) | `79.5k rec/s` | **`540.6k rec/s`** (`1.85 µs/rec`) | **6.80× faster** |
| `xml` / `pm_xml` serialize (direct string builders) | `38.9k` / `100.2k rec/s` | **`208.0k`** / **`443.9k rec/s`** | **5.34×** / **4.43× faster** |

See [`docs/benchmarks/v1.10-performance-report.md`](docs/benchmarks/v1.10-performance-report.md) for the full Wave 1–4 attribution report and [`docs/benchmarks/release-log.md`](docs/benchmarks/release-log.md) for the version-by-version engineering record (`v1.8.3` → `v1.10.0`).

### Historical `v1.9.3` Benchmarks

**Bare-Metal WSL A/B** (`v1.9.0` vs `v1.9.3` back-to-back on identical hardware, Python 3.13, 50,000 canonical CDRs for E2E pipelines / 10,000 CDRs for microbenchmarks):

| Workload | `v1.9.0` | `v1.9.3` | Delta |
|---|---|---|---|
| `FilterRowsTransform` (AST closure fast path) | `808k rec/s` | **`5.18M rec/s`** (`0.193 µs/rec`) | **6.41× faster** |
| `DeduplicateTransform` (single-key `set` fast path) | `3.79M rec/s` | **`15.68M rec/s`** (`0.064 µs/rec`) | **4.14× faster** |
| `AddFieldTransform` (AST closure fast path) | `362k rec/s` | **`1.46M rec/s`** (`0.684 µs/rec`) | **4.04× faster** |
| `ProjectTransform` (precompiled flat plan) | `1.41M rec/s` | **`3.87M rec/s`** (`0.258 µs/rec`) | **2.75× faster** |
| `CounterDeltaTransform` (`state_ttl_seconds=3600`, 1k series) | `7.2k rec/s` | **`117k rec/s`** (lazy min-heap) | **16.2× faster** |
| E2E `t5_chain` (5-transform chain, 50k CDRs) | `128k rec/s` (`0.389s`) | **`198k rec/s`** (`0.253s`) | **1.54× faster** |
| E2E `t4_counter_delta_window` (stateful, 50k CDRs) | `140k rec/s` (`0.357s`) | **`211k rec/s`** (`0.237s`) | **1.51× faster** |
| E2E `t1_project_filter` (JSON → filter+project, 50k CDRs) | `265k rec/s` (`0.189s`) | **`361k rec/s`** (`0.139s`) | **1.36× faster** |
| E2E `t3_deduplicate` (JSON → dedup → JSON, 50k CDRs) | `342k rec/s` (`0.146s`) | **`377k rec/s`** (`0.133s`) | **1.10× faster** |
| E2E `s2_local_local_csv` (CSV → CSV, 50k CDRs) | `177k rec/s` (`0.283s`) | **`195k rec/s`** (`0.257s`) | **1.10× faster** |

### Historical `v1.8.3` → `v1.9.0` Baseline

**Published Container A/B** (`ghcr.io/tosumitdhaka/trishul-ram:1.8.3` vs `1.9.0`, pinned `--cpus=2 --memory=2g`, Python 3.13.18, `orjson`, 50,000 canonical CDRs for end-to-end pipelines / 10,000 CDRs for microbenchmarks):

| Workload | `v1.8.3` | `v1.9.0` | Delta |
|---|---|---|---|
| `JsonSerializer` serialize (`orjson`) | `488k rec/s` (`246 MB/s`) | **`4.01M rec/s`** (`1,863 MB/s`) | **8.21× faster** |
| `NdjsonSerializer` serialize (`orjson`) | `295k rec/s` (`148 MB/s`) | **`1.41M rec/s`** (`654 MB/s`) | **4.77× faster** |
| `NdjsonSerializer` parse (`orjson`) | `334k rec/s` (`155 MB/s`) | **`677k rec/s`** (`315 MB/s`) | **2.03× faster** |
| E2E `fsweep_json` (JSON → JSON, 50k CDRs) | `176k rec/s` (`0.284s`) | **`322k rec/s`** (`0.155s`) | **1.83× faster** |
| E2E `t3_deduplicate` (JSON → dedup → JSON, 50k) | `152k rec/s` (`0.330s`) | **`282k rec/s`** (`0.177s`) | **1.86× faster** |
| E2E `t1_project_filter` (JSON → filter+project, 50k) | `144k rec/s` (`0.347s`) | **`183k rec/s`** (`0.273s`) | **1.27× faster** |
| E2E `fsweep_ndjson` (NDJSON → NDJSON, 50k) | `120k rec/s` (`0.415s`) | **`152k rec/s`** (`0.330s`) | **1.26× faster** |
| E2E `t5_chain` (5-transform chain, 50k) | `92.7k rec/s` (`0.539s`) | **`106k rec/s`** (`0.473s`) | **1.14× faster** |
| E2E `t4_counter_delta_window` (stateful, 50k) | `99.7k rec/s` (`0.502s`) | **`103k rec/s`** (`0.483s`) | **+3.8%** (`1.05×–1.07×` linear scaling 10k→100k) |

**Subsystem Highlights** (`v1.9.0`, Python 3.13.18, 2 vCPU):
- **SNMP MIB `load_bundle(lazy=True)`**: **`3.91 ms`** p50 (**3.93×** faster than eager); `reverse_enum_map()` at **`8.93M lookups/s`** (`trishul-smi 0.6.0`, `trishul-snmp 0.7.2`).
- **SQLite `WAL` concurrency** (4 writers + 4 readers): **`2,050 ops/s`**, p50 write **`0.68 ms`**, **0** lock/busy errors.

Full microbenchmark tables, scaling probes, and historical `v1.5.1` baseline live in [`scripts/perf/microbench/results/summary.md`](scripts/perf/microbench/results/summary.md).

---

## Deployment Modes

| Mode | When to use |
|------|-------------|
| **Standalone** (default) | Single pod — scheduler + SQLite (WAL) + UI + execution. Simplest setup. |
| **Manager + Worker** | Horizontal execution scaling. Manager runs as a single-replica StatefulSet; workers execute pipelines with a durable run journal (`/var/lib/tram/worker/journal.db`), zero-RBAC `ServiceAccount`, internal agent `:8766` (`/agent/ready`, `/agent/health`, `/metrics`), and `/webhooks/*` ingress on `:8767`. |

```bash
# Standalone (Helm)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.12.0 --set image.tag=1.12.0

# Manager + Worker (3 workers)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.12.0 --set image.tag=1.12.0 \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set apiKey=mysecret
```

---

## Plugin Registry

All plugins self-register via decorators or third-party `importlib.metadata.entry_points` (`tram.sources`, `tram.sinks`, `tram.transforms`, `tram.serializers`) — adding a custom protocol requires zero core changes.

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

---

## Key Capabilities

- **Web UI & Authoring (v1.12.0)**: React/TypeScript UI (`trishul-ui` v0.2.0, WCAG 2.1 AA Light/Dark, strict CSP) served by default at `/ui/` with guided 5-step wizard, CM6 YAML editor with live schema diagnostics, streaming AI workbench with staged diff preview, ticket-authenticated WebSocket Live Logs, Pipeline Dependency Graph (`#/graph`), HA Cluster & Node Detail console, RBAC/API Keys/Audit Log, and DLQ triage. Legacy UI remains live at `/ui-legacy/`; set `TRAM_UI_DEFAULT=legacy` (or Helm `--set ui.default=legacy`) for instant zero-rebuild rollback.
- **Operator Controls & DLQ**: Hot-reload via API or ConfigMap watcher, pipeline versioning & rollback, worker Drain/Resume controls (`/api/cluster/nodes/{drain,resume}`), and persistent DLQ disk-spool browsing, secret masking, and one-click replay (`/api/dlq`).
- **Stateful & Streaming Execution**: `counter_delta` (Counter32/64 wrap/reset math, rates, LRU/TTL) and `window_aggregate` (epoch-aligned tumbling windows, watermark skew guard), broadcast push streams (`webhook`, `prometheus_rw`), durable stream placement, and queued manual runs.
- **Security by Default**: Fail-closed `TRAM_INTERNAL_AUTH_MODE=enforce`, API key & HMAC browser auth, post-parse `${VAR}` expansion with secret masking (`?reveal_secrets=true`), IPv6/DNS SSRF guards, SFTP host-key verification, TLS, per-IP rate limiting, and hardened read-only root Kubernetes pods.
- **Observability & Schemas**: Prometheus `/metrics` (manager + worker), OpenTelemetry tracing + JSON structured logs with `trace_id`/`span_id`, runtime `.proto`/`.avsc`/`.xsd`/MIB uploads, and Confluent/Apicurio schema registry integration.

---

## Documentation

| Doc | Contents |
|-----|----------|
| [Architecture](docs/architecture.md) | System design, execution modes, manager+worker internals |
| [Connectors](docs/connectors.md) | All sources and sinks — config reference, SNMPv3, retry/circuit-breaker |
| [Transforms](docs/transforms.md) | All 29 transforms and condition expression syntax |
| [API Reference](docs/api.md) | REST API endpoints, authentication, rate limiting |
| [Deployment](docs/deployment.md) | Docker, Kubernetes/Helm, TLS, environment variables |
| [SNMP Polling Performance](docs/snmp-polling-performance.md) | `trishul-smi`/`trishul-snmp` benchmarks & tuning |
| [Roadmap](docs/roadmap.md) | Planned features and known issues |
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

- **Custom connectors, serializers & transforms** — build or extend source/sink plugins (SNMP/MIB, gNMI, SFTP/PM XML, CORBA, Kafka, OpenSearch, VES) and stateful transforms (`counter_delta`, `window_aggregate`, custom enrichment).
- **Production Kubernetes & Manager+Worker deployments** — Helm hardening, horizontal worker scaling, TLS/auth setup, durable stream placement, and Prometheus/OpenTelemetry observability.
- **End-to-end telecom mediation pipelines** — fixed-scope sprints and 48-hour fixes for PM counter ingestion, SNMP trap/fault mediation, DLQ routing, and schema registry integration.

Get in touch via [trishul-dev.com/hire](https://www.trishul-dev.com/hire) or email [sumitdhaka@trishul-dev.com](mailto:sumitdhaka@trishul-dev.com).

---

<div align="center">

**Made with 🔱 by [Sumit Dhaka](https://github.com/tosumitdhaka)**

[![GitHub](https://img.shields.io/badge/GitHub-tosumitdhaka-181717?style=for-the-badge&logo=github)](https://github.com/tosumitdhaka)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-0077B5?style=for-the-badge&logo=linkedin)](https://www.linkedin.com/in/sumit-dhaka-a5a796b3/)

*If this project helps you, please consider [starring it](https://github.com/tosumitdhaka/trishul-ram-python).*

</div>
