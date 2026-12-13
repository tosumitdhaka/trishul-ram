<div align="center">

# Trishul RAM

**Collect telecom counters, alarms and logs with YAML pipelines you can review in Git.**

[![GitHub Release](https://img.shields.io/github/v/release/tosumitdhaka/trishul-ram?style=flat&color=E8792A)](https://github.com/tosumitdhaka/trishul-ram/releases)
[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-2563EB?style=flat)](pyproject.toml)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram/ci.yml?branch=main&style=flat&label=CI)](https://github.com/tosumitdhaka/trishul-ram/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/github/license/tosumitdhaka/trishul-ram?style=flat&color=16A34A)](LICENSE)

[![GHCR tag](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/latest_tag?trim=major&label=ghcr)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)
[![GHCR image size](https://ghcr-badge.egpl.dev/tosumitdhaka/trishul-ram/size)](https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram)

**[24 sources · 20 sinks](#plugins)** · **[1.21M records/s](docs/benchmarks/release-log.md)** on local CSV passthrough (v1.14.0)

[Quick start](#quick-start) · [Deployment](#deployment) · [Benchmarks](#benchmarks) · [Docs](#documentation)

<sub>Part of the <a href="https://www.trishul-dev.com/">Trishul Ecosystem</a></sub>

</div>

Trishul Real-time Aggregation & Mediation (TRAM) is a Python daemon for telecom operations and data teams. Run a pipeline once from the CLI, put it on a schedule or process a continuous stream.

For example, [collect hourly performance files over SFTP](pipelines/sftp-pm-to-kafka.yaml), normalize the counters and send them to Kafka while keeping a local JSON archive. You can also [route syslog messages to OpenSearch](pipelines/syslog-to-opensearch.yaml) or [write interface counters to InfluxDB](pipelines/snmp-poll-ifmib-to-influxdb.yaml).

## Quick Start

### Local CLI

Start in an empty directory with Git and an activated Python 3.13+ virtual environment. This first check uses local JSON files. You don't need a running daemon, broker or network device.

```bash
python -m pip install "tram @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
tram version
tram pipeline init pm-ingest --output pm-ingest.yaml
tram validate pm-ingest.yaml --json
tram run pm-ingest.yaml --dry-run
```

Look for `tram 1.14.0`, `"valid": true` and `Dry run OK`. Validation can report warning `L002`: the generated pipeline continues on errors without a dead-letter queue. The dry run checks the wiring without moving records. Before running it for real, change the input and output paths in `pm-ingest.yaml` and decide how to handle failed records.

### Example pipeline: route cell counters to two destinations

Send each row with a nonnegative `pmRrcConnMax` to Kafka. When the counter exceeds 1,000, also send that row to OpenSearch.

<details>
<summary>Show SFTP → CSV → Kafka and OpenSearch configuration</summary>

For a Python install, add the Kafka and OpenSearch dependencies:

```bash
python -m pip install "tram[kafka,opensearch] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
```

Set the five `TRAM_PIPE_*` variables below in the pipeline's environment. Use a single `host:port` for the broker and an HTTPS URL for OpenSearch. Configure the [connector options](docs/connectors.md) for your services before running this example. The schedule is manual so you control when the files are read.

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

Save this as `pm-cell-counters.yaml` and run `tram validate pm-cell-counters.yaml` to check the configuration. Validation does not test the remote connections.

</details>

## Web UI

The standalone container includes the web console. Use it to create pipelines with the wizard, edit YAML, inspect live logs and replay records from the dead-letter queue.

For a temporary local session, export `TRAM_AUTH_USERS` in `username:password` format using a password you choose. Then run:

```bash
docker run --rm -p 127.0.0.1:8765:8765 -e TRAM_AUTH_USERS \
  ghcr.io/tosumitdhaka/trishul-ram:1.14.0
```

Open [the console](http://localhost:8765/ui/) and sign in with that account. This command does not persist container data after removal. For persistent storage, see the [standalone deployment script](scripts/deploy-docker-standalone.sh).

## Deployment

Choose how to run the scheduler and execute your pipelines.

### Architecture

| Mode | When to use |
|------|-------------|
| **Standalone** (default) | Single container/pod running scheduler, SQLite (WAL), Web UI, and pipeline execution for edge sites, labs and single-node deployments. |
| **HA Manager + Worker** | Horizontal execution scaling on Kubernetes with StatefulSet managers, stateless workers with durable run journals, drain/resume controls, and dedicated internal/webhook ports. |

See [docs/architecture.md](docs/architecture.md) and [docs/deployment.md](docs/deployment.md) for deployment topologies, TLS, RBAC, and full environment variable references.

### Local daemon

For a local Python daemon, install the scheduler and database dependencies with the `manager` extra before starting `tram daemon`. The Docker image above bundles the web UI separately.

```bash
python -m pip install "tram[manager] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
tram daemon --host 127.0.0.1
```

### Kubernetes (Helm)

Use the [chart values](helm/values.yaml) to configure storage and authentication. For a shared cluster, reference Kubernetes Secrets through `envSecret` in your values file. For example, after preparing `tram-values.yaml`:

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.0 --values tram-values.yaml
```

For a dedicated manager and three workers, add these sections to the values file before installation:

```yaml
manager:
  enabled: true
worker:
  replicas: 3
```

<sub>Part of the <a href="https://www.trishul-dev.com">Trishul Ecosystem</a> · Container registry: <a href="https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram">GHCR</a> · Helm OCI: <a href="https://github.com/users/tosumitdhaka/packages/container/package/charts%2Ftrishul-ram">charts/trishul-ram</a></sub>

## Key Capabilities

- **Conditional routing:** Apply transforms once, then choose a different condition, format or transform for each sink.
- **Stateful processing:** Calculate rates from wrapping counters with `counter_delta`, group events into time windows with `window_aggregate` and replay failed records from disk.
- **Operations:** Monitor pipelines with Prometheus metrics, OpenTelemetry traces and the [REST API](docs/api.md). Control access with roles and scoped API keys.

## Plugins

TRAM includes 24 sources, 20 sinks, 13 serializers and 29 transforms. Some require optional dependencies. Run `tram plugins --json` to list registered plugins, including third-party plugins loaded via Python entry points.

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

Choose specific extras or the full set:

```bash
python -m pip install "tram[kafka,snmp,avro] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
python -m pip install "tram[all] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.0"
```

</details>

## Benchmarks

**Local CSV passthrough reached 1.21 million records/s on one pinned vCPU.** A five-stage transform pipeline processed 235,100 records/s under the same constraints. Neither figure measures throughput over SFTP, Kafka or other network services.

| Local workload | v1.8.3 records/s | v1.14.0 records/s | Speedup | Peak RSS, before → after |
|---|---:|---:|---:|---:|
| CSV → CSV passthrough | 91.1k | 1.21M | 13.32× | 193 → 72 MiB |
| Five stateless transforms | 63.3k | 235.1k | 3.72× | 175 → 206 MiB |
| Counter deltas and time windows | 74.2k | 170.3k | 2.30× | 78 → 94 MiB |

Each pipeline processed 50,000 seeded input records. The table reports medians from five interleaved rounds with CPython 3.13.18 and a 2 GiB address-space limit. Peak memory fell for CSV passthrough and rose for both transform pipelines.

See the [release log](docs/benchmarks/release-log.md) for all four versions, individual transform timings and the change in deduplication output counts. The [performance report](docs/benchmarks/v1.10-performance-report.md) explains which optimizations contributed to the gains.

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
