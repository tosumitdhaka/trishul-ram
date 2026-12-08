# TRAM — 🔱 Trishul Real-time Aggregation & Mediation

> A production-ready pipeline daemon for telecom data integration.
> Define your data flows in YAML. TRAM runs them — on a schedule, continuously, or on demand.

[![License](https://img.shields.io/github/license/tosumitdhaka/trishul-ram-python?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.13%2B-blue?style=flat-square)](https://www.python.org/)
[![GHCR](https://img.shields.io/badge/Container-GHCR-blue?style=flat-square&logo=github)](https://github.com/tosumitdhaka?tab=packages&repo_name=trishul-ram-python)
[![CI](https://img.shields.io/github/actions/workflow/status/tosumitdhaka/trishul-ram-python/ci.yml?style=flat-square&label=CI)](https://github.com/tosumitdhaka/trishul-ram-python/actions)

> **Need custom integration, MIB/telemetry workflows, or production deployment support?** I offer fixed-scope engineering sprints and 48-hour fixes: [trishul-dev.com/hire](https://www.trishul-dev.com/hire)

---

## What problem does it solve?

Telecom networks produce data in dozens of formats across dozens of protocols — PM counters over SFTP, fault events over SNMP, streaming telemetry over gNMI, logs over syslog, CDRs over CORBA. Getting that data into your analytics stack (OpenSearch, Kafka, InfluxDB, ClickHouse, S3) typically means writing and maintaining bespoke glue scripts for each source-sink pair.

**TRAM replaces that glue.** You write a pipeline YAML that says "poll this SFTP path every 5 minutes, parse the CSV, normalize the fields, and publish to Kafka" — TRAM handles the scheduling, error handling, retries, dead-lettering, and observability.

---

## Use Cases

### PM Data Collection (Performance Management)

Poll NE SFTP servers for PM CSV/XML exports, normalize field names, filter low-quality rows, and forward to Kafka or OpenSearch for real-time dashboards.

```yaml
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
    condition: "rrc_conn_max > 1000"   # only high-load cells to OS

schedule:
  type: interval
  interval_seconds: 300
```

### Fault Event Mediation (SNMP Traps → Ticketing)

Receive SNMP traps from network elements, enrich them with MIB OID resolution, apply severity mapping, and push to a REST-based ticketing system.
In manager mode, `snmp_trap` is supported in `v1.3.2+` with a per-pipeline Kubernetes ingress service (`kubernetes: enabled: true`).

```yaml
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
    topic: fm-all    # all severities to Kafka for archival

schedule:
  type: stream       # continuous listener
```

### Streaming Telemetry (gNMI → InfluxDB)

Subscribe to gNMI telemetry from routers, decode Protobuf, and write time-series metrics to InfluxDB.

```yaml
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

### Log Aggregation (Syslog → OpenSearch)

Collect syslog from network nodes, parse structured fields, mask sensitive data, and index into OpenSearch.
In manager mode, `syslog` is supported in `v1.3.2+` with a per-pipeline Kubernetes ingress service (`kubernetes: enabled: true`).

```yaml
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

### Multi-format Protocol Mediation (CORBA → Kafka)

Read PM data exposed over a CORBA Itf-N interface (3GPP, Ericsson ENM, Nokia NetAct), convert to JSON, and publish to Kafka for downstream consumers.

```yaml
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

---

## How It Works

```
Source ──► Deserialize ──► Transforms ──► ┬──► condition? ──► per-sink transforms ──► Serialize ──► Sink A
                                          ├──► condition? ──► per-sink transforms ──► Serialize ──► Sink B
                                          └──► (on any error) ──────────────────────────────────► DLQ
```

- **Sources** emit raw bytes (files, network streams, API responses)
- **Deserializers** decode to `list[dict]` (CSV, JSON, XML, Avro, Protobuf, PM-XML, …)
- **Transforms** are applied per-record — one bad record goes to DLQ, others continue
- **Condition filters** route records to specific sinks
- **Serializers** re-encode per sink (Avro to Kafka, JSON to SFTP, CSV to S3 — from one pipeline)
- **Schedules** are `interval`, `cron`, `manual`, or `stream` (continuous)

All plugins (sources, sinks, transforms, serializers) self-register via decorators or third-party `importlib.metadata.entry_points` — adding a new protocol requires zero changes to the core engine.

---

## Quick Start

```bash
pip install tram
tram version
tram plugins                          # list all registered connectors

# Scaffold a new pipeline
tram pipeline init pm-ingest --output pipelines/pm-ingest.yaml

# Validate before running
tram validate pipelines/pm-ingest.yaml

# Test without side effects
tram run pipelines/pm-ingest.yaml --dry-run

# Start the daemon
tram daemon &
open http://localhost:8765/ui/

# Manage pipelines
tram pipeline add pipelines/pm-ingest.yaml
tram pipeline run pm-ingest
tram pipeline history pm-ingest
```

Or with Docker:

```bash
docker compose up
curl http://localhost:8765/api/ready
```

For a single standalone container without Compose:

```bash
./scripts/deploy-docker-standalone.sh up
./scripts/deploy-docker-standalone.sh up --tag local-test
./scripts/deploy-docker-standalone.sh up --ghcr
./scripts/deploy-docker-standalone.sh up --ghcr --tag 1.9.0
./scripts/deploy-docker-standalone.sh up --ghcr --env 'TRAM_AUTH_USERS=admin:changeme123'
./scripts/deploy-docker-standalone.sh status
```

One-shot standalone deploy from GitHub + GHCR:

```bash
curl -fsSL https://raw.githubusercontent.com/tosumitdhaka/trishul-ram-python/main/scripts/deploy-docker-standalone.sh | \
bash -s -- up --ghcr
```

The one-shot command pulls `ghcr.io/tosumitdhaka/trishul-ram:latest` by default, creates or reuses
the `trishul-ram-data` Docker volume, keeps runtime pipelines in `/data/pipelines` inside that
Docker-managed volume by default, keeps `/data/output` inside the same volume unless you pass
`--output-dir`, and starts the UI/API on `http://localhost:8765`. When the runtime pipeline area is
empty, the helper bootstraps `sample-health.yaml` automatically. Pass `--pipelines-dir` only if you
explicitly want a host-managed runtime pipeline directory.

The standalone script does not inject a default UI credential (the weak `admin:admin123`
bootstrap was removed, GH #51). Enable browser login by exporting `TRAM_AUTH_USERS`, using an
`--env-file`, or passing `--env 'TRAM_AUTH_USERS=admin:changeme123'` — required for published
`--ghcr` deployments. Quote the full value if the password contains shell-special characters.
If you later change a password from the UI, the DB-backed hash stored in `/data/tram.db`
overrides the bootstrap env value on future redeploys while the same data volume is reused.

For local repo-based development, plain `up` auto-builds a fresh `trishul-ram:local-<epoch>` image
on each run unless you pin a tag with `--tag`, and it prunes older `local-*` images afterward so
only the newest 5 are kept by default. Override that with `--keep-images N`.

---

## Deployment Modes

| Mode | When to use |
|------|-------------|
| **Standalone** (default) | Single pod — scheduler + DB + UI + execution. Simplest setup. |
| **Manager + Worker** | Scale execution horizontally. Manager runs as a single-replica StatefulSet; workers are executors with a durable SQLite run journal (`/var/lib/tram/worker/journal.db`), internal agent `:8766`, and a published ingress service targeting worker `:8767` for `/webhooks/*`. |

```bash
# Standalone (Helm)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set image.tag=latest

# Manager + Worker (3 workers)
helm install tram oci://ghcr.io/tosumitdhaka/charts/trishul-ram \
  --set image.tag=latest \
  --set manager.enabled=true \
  --set worker.replicas=3 \
  --set apiKey=mysecret
```

Quick-start examples use `latest`. For production deployments, pin a specific release tag in Helm values.

---

## Plugin Registry

| Category | Count | Keys |
|----------|-------|------|
| **Sources** | 24 | `sftp` `kafka` `rest` `snmp_trap` `snmp_poll` `syslog` `gnmi` `corba` `nats` `mqtt` `amqp` `websocket` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `elasticsearch` `prometheus_rw` `webhook` `local` `ftp` |
| **Sinks** | 20 | `sftp` `kafka` `rest` `opensearch` `snmp_trap` `mqtt` `amqp` `nats` `sql` `clickhouse` `influxdb` `redis` `s3` `gcs` `azure_blob` `websocket` `elasticsearch` `ves` `local` `ftp` |
| **Serializers** | 12 | `json` `ndjson` `csv` `xml` `avro` `parquet` `protobuf` `msgpack` `bytes` `text` `asn1` `pm_xml` |
| **Transforms** | 29 | `rename` `cast` `add_field` `drop` `filter` `value_map` `flatten` `json_flatten` `explode` `unnest` `select_from_list` `coalesce_fields` `project` `inject_meta` `aggregate` `enrich` `deduplicate` `regex_extract` `template` `mask` `validate` `sort` `limit` `jmespath` `melt` `timestamp_normalize` `hex_decode` `counter_delta` `window_aggregate` |

Install only what you need:

```bash
pip install tram[kafka,snmp,avro]          # Kafka + SNMP + Avro
pip install tram[manager,kafka,opensearch] # manager mode with common connectors
pip install tram[all]                      # everything except corba & heavy optional extras (s3, gcs, azure, parquet, http_accel)
```

---

## Key Capabilities

- **Hot-reload** — update pipeline YAML via API or file watcher; no restart needed
- **Broadcast push streams** — `webhook` and `prometheus_rw` scale across all healthy workers in manager mode
- **Durable stream placement** — count=1 streams survive manager restarts (adopted, never double-dispatched) and worker deaths (recovered within ~60s)
- **Stateful transforms** — `counter_delta` (Counter32/64 wrap correction, rates) and `window_aggregate` (epoch-aligned tumbling windows with watermark finalization) with durable per-pipeline state
- **Queued manual runs** — a manual run with no healthy workers is durably queued and auto-dispatched when capacity returns
- **Pipeline versioning** — every update saved; one-command rollback to any previous version
- **Guided creation wizard** — `#create` builds pipelines through a five-step schema-driven form (required/optional fields from the live schema, template pre-seed, stale-schema guard), with an editor hand-off (v1.4.3)
- **Deep-linkable run detail** — `#runs/:id` shows a per-run breakdown (outcome, failure reasons, DLQ); route-parameter deep links survive refresh and Back/Forward (v1.4.2–v1.4.3)
- **CodeMirror 6 YAML editor & AI streaming** — syntax-highlighted YAML editor with `POST /api/ai/suggest/stream` SSE streaming, staged diff preview (Accept/Reject), and Anthropic / OpenAI / Bedrock / local Ollama support
- **Dead Letter Queue & Cluster Drain** — failed records wrapped in a JSON envelope with `/api/dlq` spool browsing, secret masking, and one-click replay alongside worker Drain/Resume controls
- **Per-sink routing** — condition expressions, independent retry/circuit-breaker, and separate serializer per sink
- **Observability** — Prometheus metrics, OpenTelemetry tracing, live web dashboard, per-run history
- **Security** — fail-closed `TRAM_INTERNAL_AUTH_MODE=enforce`, API key & HMAC browser auth, post-parse `${VAR}` expansion with secret masking, SSRF IPv6/DNS guards, TLS, and per-IP rate limiting
- **Schema management** — upload `.proto`, `.avsc`, `.xsd` files at runtime; Confluent/Apicurio schema registry integration

---

## Documentation

| Doc | Contents |
|-----|----------|
| [Architecture](docs/architecture.md) | System design, execution modes, manager+worker internals |
| [Connectors](docs/connectors.md) | All sources and sinks — config reference, SNMPv3, retry/circuit-breaker |
| [Transforms](docs/transforms.md) | All 29 transforms and condition expression syntax |
| [API Reference](docs/api.md) | REST API endpoints, authentication, rate limiting |
| [Deployment](docs/deployment.md) | Docker, Kubernetes/Helm, TLS, environment variables |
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
