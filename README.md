<div align="center">

# trishul-ram

**Container-native telecom data pipeline daemon — define ingestion, transformation, and routing in declarative YAML.**

[![GitHub Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram?style=flat&color=E8792A)](https://github.com/tosumitdhaka/trishul-ram/releases)
[![GHCR Latest](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/latest_tag?trim=major&label=ghcr)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)
[![GHCR Image Size](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/size)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)
[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-2563EB?style=flat)](https://www.python.org/)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram/ci.yml?branch=main&style=flat&label=CI)](https://github.com/tosumitdhaka/trishul-ram/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/github/license/tosumitdhaka/trishul-ram?style=flat&color=16A34A)](LICENSE)

[![GitHub Stars](https://img.shields.io/github/stars/tosumitdhaka/trishul-ram?style=flat&logo=github&color=F59E0B)](https://github.com/tosumitdhaka/trishul-ram/stargazers)

**24 sources & 20 sinks** · **13 serializers & 29 transforms** · **1.21M rec/s CSV** · **HA Kubernetes & Web UI**

[Quick Start](#quick-start) · [Plugins](#plugins) · [Architecture](#architecture) · [Benchmarks](#benchmarks) · [Documentation](#documentation) · [Commercial Support](https://www.trishul-dev.com/hire)

<sub>Part of the <a href="https://www.trishul-dev.com">Trishul Ecosystem</a> · Container registry: <a href="https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram">GHCR</a> · Helm OCI: <a href="https://github.com/users/tosumitdhaka/packages/container/package/charts%2Ftrishul-ram">charts/trishul-ram</a></sub>

</div>
<div align="center">
  <p><img src="docs/media/Trishul-RAM-Cell-Load.gif" alt="Trishul RAM Web UI: run a YAML pipeline that calculates cell load, writes all five rows to CSV, and routes cells at 90% load or higher to NDJSON."></p>
  <p><a href="docs/media/Trishul-RAM-Cell-Load.mp4?raw=true">Download the full demo (MP4)</a></p>
</div>

Replace fragile telecom glue scripts across SFTP, SNMP, gNMI, syslog, CORBA, Kafka, OpenSearch, InfluxDB, ClickHouse, and object storage with versioned YAML pipelines that run on a schedule, continuously, or on demand.

---

## Key Capabilities

- **Declarative Pipelines** — Compose 24 sources, 20 sinks, 13 serializers, and 29 built-in transforms in YAML with conditional per-sink routing and self-registering third-party plugins via Python entry points ([docs/connectors.md](docs/connectors.md), [docs/transforms.md](docs/transforms.md)).
- **Modern Web UI** — React/TypeScript console at `/ui/` (Light/Dark, WCAG 2.1 AA) with a 5-step pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, streaming AI workbench, live WebSocket logs, dependency graph, and DLQ triage.
- **Stateful & Streaming Engine** — Built-in `counter_delta` (Counter32/64 wrap/reset math and rates), tumbling `window_aggregate` with watermark skew guards, push streams (`webhook`, `prometheus_rw`), and persistent disk-spooled DLQ replay.
- **Production Security & HA** — Fail-closed internal auth, RBAC and scoped API keys, secret masking with post-parse `${VAR}` expansion, DNS/IP-pinned SSRF guards, Prometheus `/metrics`, OpenTelemetry tracing, and Kubernetes Manager + Worker HA ([docs/api.md](docs/api.md), [docs/deployment.md](docs/deployment.md), [docs/architecture.md](docs/architecture.md)).

---

## Plugins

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
| **Standalone** (default) | Single container/pod running scheduler, SQLite (WAL), Web UI, and pipeline execution — ideal for edge sites, labs, and single-node deployments. |
| **HA Manager + Worker** | Horizontal execution scaling on Kubernetes with StatefulSet managers, stateless workers with durable run journals, drain/resume controls, and dedicated internal/webhook ports. |

See [docs/architecture.md](docs/architecture.md) and [docs/deployment.md](docs/deployment.md) for deployment topologies, TLS, RBAC, and full environment variable references.

---

## Benchmarks

Apples-to-apples throughput (`rec/s`, higher is better) and Peak RSS (`MB`, lower is better) from `v1.8.3` through `v1.14.0` on a single pinned vCPU with a 2 GiB address-space cap:

| Workload | `v1.8.3` (Baseline) | `v1.9.3` (vs `v1.8.3`) | `v1.10.0` (vs `v1.8.3`) | `v1.14.0` (vs `v1.8.3`) |
|---|---:|---:|---:|---:|
| **End-to-End Pipelines (50,000 CDRs · rec/s · Peak RSS)** | | | | |
| `s2_local_local_csv` (CSV → CSV passthrough) | 91.1k · 193 MB | 98.9k (1.09×) · 193 MB | 1.10M (12.03×) · 72 MB | **1.21M (13.32×) · 72 MB** |
| `fsweep_ndjson` (NDJSON → NDJSON) | 81.0k · 278 MB | 104.0k (1.28×) · 570 MB | 263.7k (3.25×) · 176 MB | **321.4k (3.97×) · 177 MB** |
| `t5_chain` (5-stage stateless chain) | 63.3k · 175 MB | 116.5k (1.84×) · 245 MB | 223.6k (3.53×) · 205 MB | **235.1k (3.72×) · 206 MB** |
| `fsweep_json` (JSON → JSON) | 103.1k · 214 MB | 221.9k (2.15×) · 204 MB | 333.7k (3.24×) · 205 MB | **337.1k (3.27×) · 205 MB** |
| `t1_project_filter` (JSON → filter + project) | 107.9k · 175 MB | 211.0k (1.96×) · 204 MB | 274.9k (2.55×) · 205 MB | **279.3k (2.59×) · 206 MB** |
| `t3_deduplicate` (JSON → dedup → JSON)\* | 102.5k · 215 MB | 189.1k (1.85×) · 204 MB | 277.5k (2.71×) · 205 MB | **258.8k (2.53×) · 206 MB** |
| `t4_counter_delta_window` (stateful delta + window) | 74.2k · 78 MB | 115.6k (1.56×) · 93 MB | 169.4k (2.28×) · 94 MB | **170.3k (2.30×) · 94 MB** |
| **Transformations (10,000 CDRs · rec/s)** | | | | |
| `jmespath` (nested/dotted extraction) | 106.8k rec/s | 102.8k rec/s (0.96×) | 1.69M rec/s (15.78×) | **1.71M rec/s (16.03×)** |
| `filter` (expression predicate) | 438.1k rec/s | 3.48M rec/s (7.95×) | 3.69M rec/s (8.42×) | **3.73M rec/s (8.51×)** |
| `hex_decode` (packed IPv4 hex) | 84.0k rec/s | 84.5k rec/s (1.01×) | 490.4k rec/s (5.84×) | **483.0k rec/s (5.75×)** |
| `add_field` (derived expressions) | 205.9k rec/s | 812.0k rec/s (3.94×) | 809.1k rec/s (3.93×) | **781.9k rec/s (3.80×)** |
| `deduplicate` (10% duplicates, stateful) | 1.84M rec/s | 6.10M rec/s (3.32×) | 6.15M rec/s (3.35×) | **5.58M rec/s (3.04×)** |
| `project` (6-field projection) | 925.0k rec/s | 2.70M rec/s (2.92×) | 2.76M rec/s (2.98×) | **2.67M rec/s (2.89×)** |
| `explode` (2-element list fan-out) | 195.3k rec/s | 177.6k rec/s (0.91×) | 430.9k rec/s (2.21×) | **431.9k rec/s (2.21×)** |
| `cast` (string → float/int/bool) | 837.4k rec/s | 1.50M rec/s (1.79×) | 1.47M rec/s (1.76×) | **1.39M rec/s (1.66×)** |
| `counter_delta` (500 cell series × 2 counters) | 191.7k rec/s | 285.4k rec/s (1.49×) | 292.5k rec/s (1.53×) | **313.6k rec/s (1.64×)** |
| `window_aggregate` (500 groups, 900s window) | 121.1k rec/s | 184.3k rec/s (1.52×) | 180.8k rec/s (1.49×) | **181.0k rec/s (1.49×)** |

*Methodology: Median of 5 interleaved rounds (rotating tag order each round, 1 discarded warmup per isolated subprocess from a minimal-RSS parent) across clean tag worktrees for `v1.8.3` (`2751401`), `v1.9.3` (`474fcd6`), `v1.10.0` (`2bc4425`), and `v1.14.0` (`83e5802`), pinned to 1 vCPU (`taskset -c 0`) with a 2 GiB cap (`prlimit --as=2147483648`) on Intel Xeon Platinum 8481C (Linux 6.12), CPython 3.13.18, `orjson` 3.13.0, and `pydantic` 2.14.4 using deterministic CDR datasets (`seed=42`, `scripts/perf/microbench/corpus.py`). Peak RSS is `resource.getrusage(RUSAGE_SELF).ru_maxrss` (MiB). \*In `v1.8.3`, `t3_deduplicate` applied transforms per record (50,000 out); `v1.9.3+` batches transforms and outputs 45,001 deduplicated records.*

See [docs/benchmarks/release-log.md](docs/benchmarks/release-log.md) for all 14 transforms and full release history, and [docs/benchmarks/v1.10-performance-report.md](docs/benchmarks/v1.10-performance-report.md) for wave-by-wave optimization attribution.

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
| [Benchmark Release Log](docs/benchmarks/release-log.md) | Full 4-version benchmark matrix (`v1.8.3` → `v1.14.0`) and release history |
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

## Commercial Support

Need custom connectors, MIB/telemetry workflows, or production Kubernetes/Helm deployments? Fixed-scope engineering sprints and 48-hour fixes: [trishul-dev.com/hire](https://www.trishul-dev.com/hire) or [sumit.dhaka@trishul-dev.com](mailto:sumit.dhaka@trishul-dev.com).

---

<div align="center">

**Made with 🔱 by [Sumit Dhaka](https://github.com/tosumitdhaka)**

[![GitHub](https://img.shields.io/badge/GitHub-tosumitdhaka-181717?style=for-the-badge&logo=github)](https://github.com/tosumitdhaka)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-0077B5?style=for-the-badge&logo=linkedin)](https://www.linkedin.com/in/sumit-dhaka-a5a796b3/)

*If this project helps you, please consider [starring it](https://github.com/tosumitdhaka/trishul-ram).*

</div>
