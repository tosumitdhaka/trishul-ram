<div align="center">

# trishul-ram

**Container-native telecom telemetry mediation engine — declarative YAML pipelines for PM, FM, and logs.**

[![GitHub Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram?style=flat&color=E8792A)](https://github.com/tosumitdhaka/trishul-ram/releases)
[![GHCR Latest](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/latest_tag?trim=major&label=ghcr)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)
[![GHCR Image Size](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/size)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)
[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-2563EB?style=flat)](pyproject.toml)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram/ci.yml?branch=main&style=flat&label=CI)](https://github.com/tosumitdhaka/trishul-ram/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/github/license/tosumitdhaka/trishul-ram?style=flat&color=16A34A)](LICENSE)

[![GitHub Stars](https://img.shields.io/github/stars/tosumitdhaka/trishul-ram?style=flat&logo=github&color=F59E0B)](https://github.com/tosumitdhaka/trishul-ram/stargazers)

**24 sources & 20 sinks** · **13 serializers & 29 transforms** · **1.21M rec/s CSV** · **React 19 UI & HA K8s**

[Capabilities](#capabilities) · [Architecture](#architecture) · [Quick Start](#quick-start) · [Plugins](#plugins) · [Benchmarks](#benchmarks) · [Documentation](#documentation)

<sub>Part of the <a href="https://www.trishul-dev.com">Trishul Ecosystem</a> · Containers: <a href="https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram">GHCR</a> · Helm OCI: <a href="https://github.com/users/tosumitdhaka/packages/container/package/charts%2Ftrishul-ram">charts/trishul-ram</a></sub>

</div>
<div align="center">
  <p><img src="docs/media/Trishul-RAM-Cell-Load.gif" alt="Trishul RAM Web UI: run a YAML pipeline that calculates cell load, writes all five rows to CSV, and routes cells at 90% load or higher to NDJSON."></p>
  <p><a href="docs/media/Trishul-RAM-Cell-Load.mp4?raw=true">Download the full demo (MP4)</a></p>
</div>

**Trishul Real-time Aggregation & Mediation (TRAM)** replaces brittle telecom glue scripts across SFTP, SNMP, gNMI, syslog, CORBA, Kafka, OpenSearch, InfluxDB, ClickHouse, and cloud object storage with Git-reviewable YAML pipelines that run on demand, on a schedule, or as continuous streams.

Start from ready-to-run telecom templates in [`pipelines/`](pipelines/) — including [SFTP PM counters to Kafka](pipelines/sftp-pm-to-kafka.yaml), [Syslog to OpenSearch](pipelines/syslog-to-opensearch.yaml), [SNMP IF-MIB polling to InfluxDB](pipelines/snmp-poll-ifmib-to-influxdb.yaml), and [Ericsson ASN.1 BER PM decoding](pipelines/ericsson-pm-ber-to-json.yaml).

## Capabilities

| Pillar | What TRAM Delivers |
|---|---|
| **Declarative Pipeline Engine** | Compose **24 sources**, **20 sinks**, **13 serializers**, and **29 transforms** in YAML with conditional per-sink routing, per-sink transforms/serializers, `strict` delivery contracts, and third-party plugins via Python `entry_points`. |
| **High-Throughput Data Plane** | AST-compiled stateless transform fusion, zero-parse same-serializer byte passthrough, Arrow columnar lane (`pyarrow`), core `orjson` serialization, lazy min-heap TTL eviction, and the [`trishul-smi`](https://github.com/tosumitdhaka/trishul-smi) / [`trishul-snmp`](https://github.com/tosumitdhaka/trishul-snmp) SNMPv3 stack. |
| **Stateful & Streaming Mediation** | Built-in `counter_delta` (Counter32/64 wrap/reset and rate math), tumbling `window_aggregate` with watermark skew guards, push ingestion (`webhook`, `prometheus_rw`), and atomic disk-spooled DLQ replay (`/api/dlq`). |
| **React 19 Web Console (`/ui/`)** | Full TypeScript console (Light/Dark, WCAG 2.1 AA, Command Palette) with a 5-step pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, WebSocket live logs, dependency graph, MIB/Schema managers, cluster controls, and DLQ triage. |
| **AI-Assisted YAML Authoring** | Built-in streaming AI workbench (`POST /api/ai/suggest` & `POST /api/ai/suggest/stream`) with Anthropic, OpenAI, and OpenAI-compatible provider support for generating and refining pipeline YAML. |
| **Enterprise Security & HA** | RBAC + scoped API keys, audit log, fail-closed internal auth, secret masking with post-parse `${VAR}` expansion, DNS/IP-pinned SSRF guards, Prometheus `/metrics`, OpenTelemetry tracing, and Kubernetes Manager leader election + stateless Workers with durable run journals and drain/resume controls. |

## Architecture

```mermaid
flowchart LR
    subgraph Control["Control Plane & Ops"]
        UI["React 19 Web UI (/ui/)<br/>Wizard · CM6 Editor · DLQ"]
        AI["AI Workbench<br/>POST /api/ai/suggest"]
        API["FastAPI REST API<br/>RBAC · API Keys · Audit"]
        MGR["HA Manager<br/>Scheduler · Leader Election"]
        UI --> API
        AI --> API
        API --> MGR
    end

    subgraph Data["Data Plane (Standalone or Worker Pool)"]
        SRC["Sources (24)<br/>SFTP · SNMP · gNMI · Kafka · Syslog"]
        DESER["Deserialize (13)<br/>CSV · JSON · PM-XML · ASN.1 · Parquet"]
        TX["Transforms (29 + Plugins)<br/>AST Fusion · counter_delta · window_aggregate"]
        ROUTE{"Per-Sink<br/>Conditions"}
        SINKA["Sink A + Per-Sink Tx<br/>Kafka · ClickHouse · S3"]
        SINKB["Sink B + Per-Sink Tx<br/>OpenSearch · InfluxDB · VES"]
        DLQ["Disk-Spooled DLQ<br/>Atomic Replay (/api/dlq)"]

        SRC --> DESER --> TX --> ROUTE
        ROUTE --> SINKA
        ROUTE --> SINKB
        TX -. "on error" .-> DLQ
    end

    MGR -->|"Dispatch & Drain/Resume"| Data
    Data -. "Prometheus /metrics · OTel Traces" .-> OBS["Observability"]
```

### Deployment Topologies & Container Images

| Mode | Container Images (GHCR) | When to Use |
|---|---|---|
| **Standalone** *(default)* | `ghcr.io/tosumitdhaka/trishul-ram:1.14.0` | Single container/pod running the scheduler, SQLite (WAL), bundled React Web UI, and pipeline execution — ideal for edge sites, labs, and single-node deployments. |
| **HA Manager + Worker** | `ghcr.io/tosumitdhaka/trishul-ram-manager:1.14.0`<br/>`ghcr.io/tosumitdhaka/trishul-ram-worker:1.14.0` | Horizontal Kubernetes scaling with StatefulSet HA managers, PostgreSQL metadata store, stateless workers with durable run journals, drain/resume controls, and isolated internal/webhook ports. |

See [docs/architecture.md](docs/architecture.md) and [docs/deployment.md](docs/deployment.md) for deployment topologies, TLS, RBAC, and environment variable references.

## Quick Start

### Docker (GHCR — Fastest with Web UI)

The standalone image bundles the React 19 Web UI. Export `TRAM_AUTH_USERS` (`username:password`) using credentials you choose (no default credentials are baked in), then run:

```bash
export TRAM_AUTH_USERS="admin:<choose-a-strong-password>"
docker run --rm -p 127.0.0.1:8765:8765 -e TRAM_AUTH_USERS \
  ghcr.io/tosumitdhaka/trishul-ram:1.14.0
```

Open `http://localhost:8765/ui/` and sign in. For persistent volumes and production flags, use [`scripts/deploy-docker-standalone.sh`](scripts/deploy-docker-standalone.sh).

### Local CLI (Zero-Dependency Check)

Requires Python 3.13+ in an activated virtual environment. Scaffold, validate, and dry-run a local pipeline without any external broker or network device:

```bash
python -m pip install "tram @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
tram version
tram plugins --json

tram pipeline init pm-ingest --output pm-ingest.yaml
tram validate pm-ingest.yaml --json
tram run pm-ingest.yaml --dry-run
```

To run the local Python daemon (`tram daemon --host 127.0.0.1`), install the scheduler and database dependencies via the `manager` extra:

```bash
python -m pip install "tram[manager] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
tram daemon --host 127.0.0.1
```

### Kubernetes (Helm OCI)

Configure storage and secrets via `envSecret` in your `tram-values.yaml` (see [`helm/values.yaml`](helm/values.yaml)):

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.0 --values tram-values.yaml
```

For dedicated HA Manager + Worker scaling, enable the split topology in `tram-values.yaml`:

```yaml
manager:
  enabled: true
worker:
  replicas: 3
```

### Example Pipeline: Route Cell PM Counters to Kafka & OpenSearch

Ingest CSV performance files over SFTP, normalize and filter `pmRrcConnMax`, fan out all valid rows to Kafka, and conditionally route high-load cells (`> 1000`) to OpenSearch:

<details>
<summary><strong>Show complete YAML (SFTP → CSV → Transforms → Kafka & OpenSearch)</strong></summary>

Install optional extras when running outside Docker:

```bash
python -m pip install "tram[kafka,opensearch] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
```

Set the five `TRAM_PIPE_*` environment variables before running. Validate locally with `tram validate pm-cell-counters.yaml`.

```yaml
name: pm-cell-counters
schedule:
  type: manual
source:
  type: sftp
  host: "${TRAM_PIPE_SFTP_HOST}"
  username: "${TRAM_PIPE_SFTP_USER}"
  password: "${TRAM_PIPE_SFTP_PASSWORD}"
  remote_path: /export/pm/
  file_pattern: "A*.csv"

serializer_in:
  type: csv
  has_header: true

transforms:
  - type: rename
    fields: {measObjLdn: cell_id, pmRrcConnMax: rrc_conn_max}
  - type: cast
    fields: {rrc_conn_max: int}
  - type: filter
    condition: "rrc_conn_max >= 0"

serializer_out:
  type: json
sinks:
  - type: kafka
    brokers: ["${TRAM_PIPE_KAFKA_BROKER}"]
    topic: pm-raw
  - type: opensearch
    hosts: ["${TRAM_PIPE_OPENSEARCH_URL}"]
    use_ssl: true
    index: pm-hourly
    condition: "rrc_conn_max > 1000"
on_error: abort
```

</details>

## Plugins

TRAM ships with **24 sources**, **20 sinks**, **13 serializers**, and **29 transforms**, plus automatic discovery of third-party plugins via Python `entry_points` (`tram.sources`, `tram.sinks`, `tram.transforms`, `tram.serializers`). Run `tram plugins --json` to inspect active plugins in your environment.

<details>
<summary><strong>Full Plugin Registry</strong> (24 sources · 20 sinks · 13 serializers · 29 transforms)</summary>

| Category | Count | Keys |
|---|---:|---|
| **Sources** | 24 | `amqp` `azure_blob` `clickhouse` `corba` `elasticsearch` `ftp` `gcs` `gnmi` `influxdb` `kafka` `local` `mqtt` `nats` `prometheus_rw` `redis` `rest` `s3` `sftp` `snmp_poll` `snmp_trap` `sql` `syslog` `webhook` `websocket` |
| **Sinks** | 20 | `amqp` `azure_blob` `clickhouse` `elasticsearch` `ftp` `gcs` `influxdb` `kafka` `local` `mqtt` `nats` `opensearch` `redis` `rest` `s3` `sftp` `snmp_trap` `sql` `ves` `websocket` |
| **Serializers** | 13 | `asn1` `avro` `bytes` `csv` `json` `msgpack` `ndjson` `parquet` `pm_json` `pm_xml` `protobuf` `text` `xml` |
| **Transforms** | 29 | `add_field` `aggregate` `cast` `coalesce_fields` `counter_delta` `deduplicate` `drop` `enrich` `explode` `filter` `flatten` `hex_decode` `inject_meta` `jmespath` `json_flatten` `limit` `mask` `melt` `project` `regex_extract` `rename` `select_from_list` `sort` `template` `timestamp_normalize` `unnest` `validate` `value_map` `window_aggregate` |

Install specific connector/serializer extras or the standard full set:

```bash
python -m pip install "tram[kafka,snmp,avro] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
python -m pip install "tram[all] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
```

*(Heavy cloud/columnar extras `s3`, `gcs`, `azure`, `parquet`, and system-only `corba` are installed individually when needed; `parquet` is pre-baked into the worker and standalone container images.)*

</details>

## Benchmarks

Apples-to-apples local engine throughput and peak memory comparing **`v1.8.3`** (last pre-sprint release, Oct 2026) against **`v1.14.0`** (current release, Dec 2026), pinned to **1 vCPU** with a **2 GiB** address-space cap. These figures measure in-process pipeline and transform performance on local seeded CDR corpora rather than network I/O over SFTP or Kafka.

### End-to-End Pipelines (50,000 CDRs · `v1.8.3` vs `v1.14.0`)

| Pipeline Workload | v1.8.3 (Pre-Sprint) | v1.14.0 (Current) | Speedup | Peak RSS (v1.8.3 → v1.14.0) |
|---|---:|---:|---:|---:|
| CSV → CSV byte passthrough | 91.1k rec/s | **1.21M rec/s** | **13.3×** | 193 → **72 MiB** |
| NDJSON → NDJSON | 81.0k rec/s | **321.4k rec/s** | **3.97×** | 278 → **177 MiB** |
| 5-stage stateless transform chain | 63.3k rec/s | **235.1k rec/s** | **3.72×** | 175 → 206 MiB |
| JSON → JSON | 103.1k rec/s | **337.1k rec/s** | **3.27×** | 214 → **205 MiB** |
| JSON → filter + project | 107.9k rec/s | **279.3k rec/s** | **2.59×** | 175 → 206 MiB |
| JSON → deduplicate → JSON\* | 102.5k rec/s | **258.8k rec/s** | **2.53×** | 215 → **206 MiB** |
| Stateful `counter_delta` + `window_aggregate` | 74.2k rec/s | **170.3k rec/s** | **2.30×** | 78 → 94 MiB |

### Transform Microbenchmarks (10,000 CDRs · `v1.8.3` vs `v1.14.0`)

| Transform | Workload | v1.8.3 (Pre-Sprint) | v1.14.0 (Current) | Speedup |
|---|---|---:|---:|---:|
| `jmespath` | Nested/dotted extraction | 106.8k rec/s | **1.71M rec/s** | **16.03×** |
| `filter` | Expression predicate | 438.1k rec/s | **3.73M rec/s** | **8.51×** |
| `hex_decode` | Packed IPv4 hex | 84.0k rec/s | **483.0k rec/s** | **5.75×** |
| `add_field` | Derived expressions | 205.9k rec/s | **781.9k rec/s** | **3.80×** |
| `deduplicate` | 10% duplicates, stateful | 1.84M rec/s | **5.58M rec/s** | **3.04×** |
| `project` | 6-field projection | 925.0k rec/s | **2.67M rec/s** | **2.89×** |
| `explode` | 2-element list fan-out | 195.3k rec/s | **431.9k rec/s** | **2.21×** |
| `cast` | String → float/int/bool | 837.4k rec/s | **1.39M rec/s** | **1.66×** |
| `counter_delta` | 500 cell series × 2 counters | 191.7k rec/s | **313.6k rec/s** | **1.64×** |
| `window_aggregate` | 500 groups, 900s window | 121.1k rec/s | **181.0k rec/s** | **1.49×** |
| `select_from_list` | Serving cell match | 650.5k rec/s | **948.9k rec/s** | **1.46×** |
| `rename` | 3-field rename | 841.3k rec/s | **1.15M rec/s** | **1.36×** |

*Methodology: Pipeline IDs map to `s2_local_local_csv`, `fsweep_ndjson`, `t5_chain`, `fsweep_json`, `t1_project_filter`, `t3_deduplicate`, and `t4_counter_delta_window`. Median of 5 interleaved rounds (rotating tag order each round, 1 discarded warmup per isolated subprocess from a minimal-RSS parent) across clean tag worktrees for `v1.8.3` (`2751401`) and `v1.14.0` (`83e5802`), pinned to 1 vCPU (`taskset -c 0`) with a 2 GiB cap (`prlimit --as=2147483648`) on Intel Xeon Platinum 8481C (Linux 6.12), CPython 3.13.18, `orjson` 3.13.0, and `pydantic` 2.14.4 using deterministic CDR datasets (`seed=42`, [`scripts/perf/microbench/corpus.py`](scripts/perf/microbench/corpus.py)). Peak RSS is `resource.getrusage(RUSAGE_SELF).ru_maxrss` (MiB). \*In `v1.8.3`, `t3_deduplicate` applied transforms per record (50,000 out); `v1.14.0` batches transforms and outputs 45,001 deduplicated records. Note: As a container-native Python telecom mediation engine with stateful PM transforms and multi-sink YAML routing, no drop-in Python equivalent is benchmarked on the same CDR suite.*

See [docs/benchmarks/release-log.md](docs/benchmarks/release-log.md) for all 14 transforms and full release history, and [docs/benchmarks/v1.10-performance-report.md](docs/benchmarks/v1.10-performance-report.md) for data-plane optimization architecture.

## Documentation

| Document | Contents |
|---|---|
| [Architecture](docs/architecture.md) | System design, execution modes, Manager + Worker HA internals |
| [Connectors](docs/connectors.md) | All 24 sources and 20 sinks — config reference, SNMPv3, retry/circuit-breaker |
| [Transforms](docs/transforms.md) | All 29 transforms and condition expression syntax |
| [API Reference](docs/api.md) | REST API endpoints, AI workbench, RBAC/API keys, audit log, rate limiting |
| [Deployment](docs/deployment.md) | Docker, Kubernetes/Helm, TLS, environment variables |
| [Performance Report](docs/benchmarks/v1.10-performance-report.md) | Data-plane optimization attribution, serializers, and Arrow columnar lane |
| [Benchmark Log](docs/benchmarks/release-log.md) | Complete transform matrices and benchmark history |
| [SNMP Polling Performance](docs/snmp-polling-performance.md) | `trishul-smi` / `trishul-snmp` benchmarks and tuning |
| [Roadmap](docs/roadmap.md) | Planned features and open milestones |
| [Changelog](docs/changelog.md) | Full release history |

## Development

```bash
pip install -e ".[dev]"
pytest tests/unit/        # unit tests — no network required
pytest tests/integration/ # integration tests (SFTP, Kafka, schema registry)
ruff check .              # lint
```

## Commercial Support & Consulting

Need custom telecom connectors, MIB/telemetry workflows, or production Kubernetes/Helm deployments? Fixed-scope engineering sprints and 48-hour fixes: **[trishul-dev.com/hire](https://www.trishul-dev.com/hire)** or **[sumit.dhaka@trishul-dev.com](mailto:sumit.dhaka@trishul-dev.com)**.

<div align="center">

**Made with 🔱 by [Sumit Dhaka](https://github.com/tosumitdhaka) · [Trishul Ecosystem](https://www.trishul-dev.com)**

[![GitHub](https://img.shields.io/badge/GitHub-tosumitdhaka-181717?style=flat&logo=github)](https://github.com/tosumitdhaka)
[![LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-0077B5?style=flat&logo=linkedin)](https://www.linkedin.com/in/sumit-dhaka-a5a796b3/)

*If TRAM helps your telemetry workflows, please consider [starring the repository](https://github.com/tosumitdhaka/trishul-ram).*

</div>
