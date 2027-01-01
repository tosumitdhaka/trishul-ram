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

**24 sources & 20 sinks** · **13 serializers & 29 transforms** · **1.21M rec/s CSV** · **React 19 UI & Kubernetes worker scaling**

[Capabilities](#capabilities) · [Architecture](#architecture) · [Quick Start](#quick-start) · [Plugins](#plugins) · [Benchmarks](#benchmarks) · [Documentation](#documentation)

<sub>Part of the <a href="https://www.trishul-dev.com">Trishul Ecosystem</a> · Containers: <a href="https://github.com/users/tosumitdhaka/packages/container/package/trishul-ram">GHCR</a> · Helm OCI: <a href="https://github.com/users/tosumitdhaka/packages/container/package/charts%2Ftrishul-ram">charts/trishul-ram</a></sub>

</div>
<div align="center">
  <p><img src="docs/media/Trishul-RAM-Cell-Load.gif" alt="Trishul RAM Web UI: run a YAML pipeline that calculates cell load, writes all five rows to CSV, and routes cells at 90% load or higher to NDJSON."></p>
  <p><a href="docs/media/Trishul-RAM-Cell-Load.mp4?raw=true">Download the full demo (MP4)</a></p>
</div>

**Trishul Real-time Aggregation & Mediation (TRAM)** replaces brittle telecom glue scripts across SFTP, SNMP, gNMI, syslog, CORBA, Kafka, OpenSearch, InfluxDB, ClickHouse, and cloud object storage with Git-reviewable YAML pipelines that run on demand, on a schedule, or as continuous streams.

Try the [local cell-counter example](#example-pipeline-route-cell-pm-counters-to-two-local-files): one CSV input feeds two output files, with a different rule for each. No network device or external service is needed.

## Capabilities

| Pillar | What TRAM Delivers |
|---|---|
| **Declarative Pipeline Engine** | Compose **24 sources**, **20 sinks**, **13 serializers**, and **29 transforms** in YAML with conditional per-sink routing, per-sink transforms/serializers, `strict` delivery contracts, and third-party plugins via Python `entry_points`. |
| **High-Throughput Data Plane** | AST-compiled stateless transform fusion, zero-parse same-serializer byte passthrough, Arrow columnar lane (`pyarrow`), core `orjson` serialization, lazy min-heap TTL eviction, and the [`trishul-smi`](https://github.com/tosumitdhaka/trishul-smi) / [`trishul-snmp`](https://github.com/tosumitdhaka/trishul-snmp) SNMPv3 stack. |
| **Stateful & Streaming Mediation** | Built-in `counter_delta` (Counter32/64 wrap/reset and rate math), tumbling `window_aggregate` with watermark skew guards, push ingestion (`webhook`, `prometheus_rw`), and a disk-spooled dead-letter queue (DLQ). Replay atomically claims one spool file; a successful API response is not a downstream commit receipt. |
| **React 19 Web Console (`/ui/`)** | TypeScript console with light and dark themes, a keyboard-operated command palette, a 5-step pipeline wizard, CodeMirror 6 YAML editor with live schema diagnostics, WebSocket live logs, dependency graph, MIB/Schema managers, cluster controls, and DLQ triage. Browser tests check keyboard focus and contrast for selected color pairs in both themes. |
| **AI-Assisted YAML Authoring** | Built-in streaming AI workbench (`POST /api/ai/suggest` & `POST /api/ai/suggest/stream`) with Anthropic, OpenAI, and OpenAI-compatible provider support for generating and refining pipeline YAML. |
| **Access Control & Cluster Operations** | RBAC + scoped API keys, audit log, fail-closed internal auth, secret masking with post-parse `${VAR}` expansion, DNS/IP-pinned SSRF guards, Prometheus `/metrics`, OpenTelemetry tracing, and manager leader election and worker drain/resume controls. Worker run journals survive pod replacement only with persistent storage. |

## Architecture

```mermaid
flowchart LR
    subgraph Control["Control Plane & Ops"]
        UI["React 19 Web UI (/ui/)<br/>Wizard · CM6 Editor · DLQ"]
        AI["AI Workbench<br/>POST /api/ai/suggest"]
        API["FastAPI REST API<br/>RBAC · API Keys · Audit"]
        MGR["Manager<br/>Scheduler · Leader Election"]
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
        DLQ["Disk-Spooled DLQ<br/>Claim + replay (/api/dlq)"]

        SRC --> DESER --> TX --> ROUTE
        ROUTE --> SINKA
        ROUTE --> SINKB
        TX -. "on error" .-> DLQ
    end

    MGR -->|"Dispatch & Drain/Resume"| Data
    Data -. "Prometheus /metrics · OTel Traces" .-> OBS["Observability"]
```

On replay, the API claims the envelope by renaming its spool file, then passes it to the configured DLQ sink. A buffered sink can return from `write` before the destination commits the record. Do not treat replay success as an exactly-once delivery guarantee.

### Deployment Topologies & Container Images

| Mode | Container Images (GHCR) | When to Use |
|---|---|---|
| **Standalone** *(default)* | `ghcr.io/tosumitdhaka/trishul-ram:1.14.2` | One scheduler, SQLite database, web UI, and execution engine. The Docker quick start is disposable; the Helm chart also defaults to ephemeral SQLite unless you configure persistence. |
| **Manager + Worker** | `ghcr.io/tosumitdhaka/trishul-ram-manager:1.14.2`<br/>`ghcr.io/tosumitdhaka/trishul-ram-worker:1.14.2` | The v1.14.2 chart starts one manager and, by default, three workers. The manager stores SQLite on a persistent volume; workers scale execution, not manager availability. PostgreSQL is off by default. |

See [docs/architecture.md](docs/architecture.md) and [docs/deployment.md](docs/deployment.md) for deployment topologies, TLS, RBAC, and environment variable references.

## Quick Start

### Docker (GHCR — Fastest with Web UI)

The standalone image bundles the React 19 Web UI. In Bash, enter a strong, generated admin password at the hidden prompt; no default login is provided. For this bootstrap command, use printable ASCII with no commas or leading/trailing spaces. `TRAM_AUTH_USERS` splits accounts on commas and trims whitespace; the prefixes `scrypt$` and `sha256$` are reserved for password hashes.

```bash
(
  export LC_ALL=C
  while :; do
    IFS= read -rsp 'TRAM admin password: ' tram_password || exit 1
    printf '\n'
    case "$tram_password" in
      ''|*,*|' '*|*' '|*[![:print:]]*|'scrypt$'*|'sha256$'*)
        printf '%s\n' 'Use printable ASCII without commas, edge spaces or reserved hash prefixes.' >&2 ;;
      *) break ;;
    esac
  done
  TRAM_AUTH_USERS="admin:$tram_password" \
    docker run --rm -p 127.0.0.1:8765:8765 -e TRAM_AUTH_USERS \
      ghcr.io/tosumitdhaka/trishul-ram:1.14.2
)
```

Open `http://localhost:8765/ui/` and sign in. This loopback-only demo has no volume: stopping the container removes its SQLite state. Use the standalone Helm example below if you need to keep the database when a pod is replaced.

### Local CLI (No External Services)

Requires Python 3.13+ in an activated virtual environment. Scaffold, validate, and dry-run a local pipeline without any external broker or network device. `validate` checks the configuration; `--dry-run` checks wiring without reading or writing records:

```bash
python -m pip install "tram @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.2"
tram version
tram plugins --json

tram pipeline init pm-ingest --output pm-ingest.yaml
tram validate pm-ingest.yaml --json
tram run pm-ingest.yaml --dry-run
```

The generated scaffold can pass validation with warning `L002`: it continues past failed records without a dead-letter queue. Choose an error policy before using it with real data.

For a local scheduler and REST API, install the `manager` extra. Use the standalone Docker image above if you want the prebuilt web UI:

```bash
python -m pip install "tram[manager] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.2"
tram daemon --host 127.0.0.1
```

### Kubernetes (Helm OCI, standalone)

For a fresh standalone installation, provision a Kubernetes Secret named `tram-credentials` in the release namespace through your secret manager. Give it two keys: `apiKey` (a strong random shared machine credential) and `authUsers` (the browser login in `admin:password` format, using your chosen password with the same restrictions as the Docker example above). Commas separate account entries; leading/trailing whitespace is ignored and the first colon separates the username from its password. Do not put the values in Git or Helm command-line arguments. Save the following in `tram-values.yaml`. The chart defaults to ephemeral SQLite; `persistence.enabled: true` keeps `/data/tram.db` on a persistent volume. Your cluster must be able to fulfill a ReadWriteOnce claim:

```yaml
persistence:
  enabled: true
envSecret:
  TRAM_API_KEY: {secretName: tram-credentials, secretKey: apiKey}
  TRAM_AUTH_USERS: {secretName: tram-credentials, secretKey: authUsers}
env:
  TRAM_INTERNAL_AUTH_MODE: enforce
```

The chart manages the separate browser-session signing secret by default. For a standalone install with these credentials:

```bash
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --version 1.14.2 --values tram-values.yaml
```

**Planning a split deployment?** Do not reuse the standalone credentials file. In v1.14.2, the chart injects a global `envSecret.TRAM_AUTH_USERS` reference into both manager and worker pods. Keep the browser login on the manager only; share only the required machine credential with workers. The chart's global values alone do not express that separation, so the installation recipe above is for standalone only.

With `manager.enabled: true`, the chart runs one manager and defaults to three workers. More workers do not provide manager failover, and selecting PostgreSQL does not add manager replicas. Worker journals use `emptyDir` by default: replacing a pod loses its journal and pending completion reports. For durable journals on a fresh installation, set `worker.journal.persistence.enabled: true` to request a PVC per worker. For existing StatefulSets, do not add a claim template in place; see the [v1.14.2 chart values](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/helm/values.yaml) for the existing-claim option.

### Example Pipeline: Route Cell PM Counters to Two Local Files

With the base CLI installed, you can test conditional routing without a broker, credentials, or network device. In an empty working directory, create a sample with one ordinary cell, one high-load cell and one invalid counter:

```bash
mkdir -p input
printf 'measObjLdn,pmRrcConnMax\ncell-a,400\ncell-b,1200\ncell-c,-1\n' > input/pm.csv
```

Save this as `pm-cell-counters.yaml` in the same directory:

```yaml
name: pm-cell-counters
schedule: {type: manual}
source:
  type: local
  path: ./input
  file_pattern: "*.csv"
serializer_in: {type: csv}
transforms:
  - type: rename
    fields: {measObjLdn: cell_id, pmRrcConnMax: rrc_conn_max}
  - type: cast
    fields: {rrc_conn_max: int}
  - type: filter
    condition: "rrc_conn_max >= 0"
serializer_out: {type: ndjson}
sinks:
  - type: local
    path: ./output
    filename_template: all.ndjson
  - type: local
    path: ./output
    filename_template: high.ndjson
    condition: "rrc_conn_max > 1000"
on_error: abort
```

```bash
tram validate pm-cell-counters.yaml --json
tram run pm-cell-counters.yaml
cat output/all.ndjson   # cell-a and cell-b
cat output/high.ndjson  # cell-b only
```

For remote deployments, two v1.14.2 limits matter:

- **SFTP:** The pipeline YAML schema does not expose the connector's server host-key verification settings. A password or client key authenticates the client, not the server. Do not send credentials to an unverified SSH endpoint. Where verified SFTP is required, stage the files with a host-key-verifying transfer client and ingest them locally.
- **OpenSearch:** The stock standalone image does not include the OpenSearch client and removes `pip`. For a Python deployment, install `python -m pip install "tram[opensearch] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.2"` in your virtual environment. For a container deployment, build a custom execution image with that extra installed at build time, rather than modifying a running container.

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
python -m pip install "tram[kafka,snmp,avro] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.2"
python -m pip install "tram[all] @ git+https://github.com/tosumitdhaka/trishul-ram.git@v1.14.2"
```

*(Heavy cloud/columnar extras `s3`, `gcs`, `azure`, `parquet`, and system-only `corba` are installed individually when needed; `parquet` is pre-baked into the worker and standalone container images.)*

</details>

## Benchmarks

[v1.14.2 release benchmark report](docs/benchmarks/v1.14.2-performance-report.md): paired workload-specific correctness and performance measurements, including memory reductions, control variability, and limitations. These are separate from the historical test protocol below.

Historical release benchmark: the tables show the first and last releases from a four-tag run, **`v1.8.3`** (Oct 2026) and **`v1.14.0`** (Dec 2026). The run was pinned to **1 vCPU** with a **2 GiB** address-space cap. These figures measure in-process pipeline and transform performance on local seeded CDR corpora rather than network I/O over SFTP or Kafka.

### End-to-End Pipelines (50,000 CDRs · `v1.8.3` vs `v1.14.0`)

| Pipeline Workload | v1.8.3 (Pre-Sprint) | v1.14.0 | Speedup | Peak RSS (v1.8.3 → v1.14.0) |
|---|---:|---:|---:|---:|
| CSV → CSV byte passthrough | 91.1k rec/s | **1.21M rec/s** | **13.3×** | 193 → **72 MiB** |
| NDJSON → NDJSON | 81.0k rec/s | **321.4k rec/s** | **3.97×** | 278 → **177 MiB** |
| 5-stage stateless transform chain | 63.3k rec/s | **235.1k rec/s** | **3.72×** | 175 → 206 MiB |
| JSON → JSON | 103.1k rec/s | **337.1k rec/s** | **3.27×** | 214 → **205 MiB** |
| JSON → filter + project | 107.9k rec/s | **279.3k rec/s** | **2.59×** | 175 → 206 MiB |
| JSON → deduplicate → JSON\* | 102.5k rec/s | **258.8k rec/s** | **2.53×** | 215 → **206 MiB** |
| Stateful `counter_delta` + `window_aggregate` | 74.2k rec/s | **170.3k rec/s** | **2.30×** | 78 → 94 MiB |

### Transform Microbenchmarks (10,000 CDRs · `v1.8.3` vs `v1.14.0`)

| Transform | Workload | v1.8.3 (Pre-Sprint) | v1.14.0 | Speedup |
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

*Methodology: Pipeline IDs map to `s2_local_local_csv`, `fsweep_ndjson`, `t5_chain`, `fsweep_json`, `t1_project_filter`, `t3_deduplicate`, and `t4_counter_delta_window`. Median of 5 interleaved rounds (rotating tag order each round, 1 discarded warmup per isolated subprocess from a minimal-RSS parent) across four clean tag worktrees: `v1.8.3` (`2751401`), `v1.9.3` (`474fcd6`), `v1.10.0` (`2bc4425`), and `v1.14.0` (`83e5802`), pinned to 1 vCPU (`taskset -c 0`) with a 2 GiB cap (`prlimit --as=2147483648`) on Intel Xeon Platinum 8481C (Linux 6.12), CPython 3.13.18, `orjson` 3.13.0, and `pydantic` 2.14.4 using deterministic CDR datasets (`seed=42`, [`scripts/perf/microbench/corpus.py`](scripts/perf/microbench/corpus.py)). Peak RSS is `resource.getrusage(RUSAGE_SELF).ru_maxrss` (MiB). \*In `v1.8.3`, `t3_deduplicate` applied transforms per record (50,000 out); `v1.14.0` batches transforms and outputs 45,001 deduplicated records. Note: As a container-native Python telecom mediation engine with stateful PM transforms and multi-sink YAML routing, no drop-in Python equivalent is benchmarked on the same CDR suite.*

See [docs/benchmarks/release-log.md](docs/benchmarks/release-log.md) for all 14 transforms and full release history, and [docs/benchmarks/v1.10-performance-report.md](docs/benchmarks/v1.10-performance-report.md) for data-plane optimization architecture.

## Documentation

| Document | Contents |
|---|---|
| [Architecture](docs/architecture.md) | System design, execution modes, manager and worker internals |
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
