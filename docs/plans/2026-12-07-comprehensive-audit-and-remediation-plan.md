# Trishul RAM (`trishul-ram-python`) — Comprehensive Technical Audit & Remediation Plan

**Repository:** `https://github.com/tosumitdhaka/trishul-ram-python`  
**Audited Revision:** `main` (`9c03847`, `v1.8.3`)  
**Audit Date:** 2026-12-07  
**Upstream Targets Evaluated:** `tosumitdhaka/trishul-smi` (`v0.6.0`) & `tosumitdhaka/trishul-snmp` (`v0.7.2`)

---

## Executive Summary

A 6-perspective audit (Downstream Libraries, Core Runtime, Plugins/API/Security, DevOps/SRE, UI/UX & DX, and Repo Hygiene/CI) confirms that `trishul-ram-python` has a strong engineering foundation—3,347 unit tests, 45 integration tests, 8 Playwright checks, an 11-check release gate, and well-structured schema-driven UI/AI flows—but currently ships **release-blocking Helm defaults**, **critical security and data-safety defects**, **broken worker graceful shutdown and observability**, and **major uncaptured performance gains** from the newly upgraded `trishul-smi` and `trishul-snmp` libraries.

| Domain | Critical | High | Medium | Low | Headline Finding |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **1. Downstream Upgrade (`smi`/`snmp`)** | 0 | 3 | 3 | 1 | Near drop-in upgrade (`1` RFC test fix); adopting `SnmpClientPool` + `GETBULK` + disk cache unlocks **3×–9.5×** SNMP/MIB speedups |
| **2. Core Engine & Runtime** | 5 | 6 | 6 | 0 | Thread-unsafe shared transforms, worker `SIGTERM` bypasses graceful drain, global batch transforms silently no-op, threaded stream shutdown deadlock |
| **3. Plugins, API & Security** | 5 | 10 | 5 | 0 | Pre-YAML `${VAR}` secret exfiltration, DB-only auth bypass, unauthenticated `prometheus_rw`, AI key exfil/SSRF, MQTT deadlock, broken MySQL upsert |
| **4. DevOps, SRE & Observability** | 5 | 11 | 8 | 4 | Published OCI Helm chart ships `local-20260420-v131` kind tags & hardcoded PVC; workers expose no `/metrics`; DLQ spool sits on ephemeral `emptyDir` |
| **5. UI/UX, Operator & Dev Experience** | 2 | 7 | 7 | 3 | Pipeline read/export exposes plaintext secrets; AI `modify`/`fix` clobbers secrets with `***redacted***`; mobile sidebar broken; `npm run dev` proxy missing |
| **6. Repo Hygiene, CI & Issue Triage** | 0 | 6 | 8 | 3 | `scripts/perf/results/` bloats repo (2,862 files / 4.45 MB); 19 stale branches + unprotected `main`; broken `trishul-ram` URLs; 14 un-triaged issues |

---

## 1. Downstream Library Upgrade Feasibility (`trishul-smi` & `trishul-snmp`)

### Version Inventory & Upstream Delta

Both libraries are strictly pinned in `pyproject.toml:64-69` under `[project.optional-dependencies].snmp`:

| Package | Current Pin | Latest Release | Release Date | Key Upstream Additions |
| :--- | :--- | :--- | :--- | :--- |
| `trishul-smi` | `==0.5.3` | **`v0.6.0`** | 2026-12-06 | `0.5.4` (security/perf, dropped `jinja2`), `0.5.5` (TC enums in IR, inline LALR + disk cache, wave batching, lazy exports), `0.6.0` (contextual `ParseError`, `permissive=True`, SMIv2 lint/SARIF) |
| `trishul-snmp[v3]` | `==0.6.2` | **`v0.7.2`** | 2026-12-05 | `0.7.0` (`DatagramProtocol`, multiplexed dispatcher, USM hardening, `set()`, `iter_walk()`/`iter_bulkwalk()`, `DISPLAY-HINT`, `reverse_enum_map()`), `0.7.1` (PEP 562 lazy imports), `0.7.2` (wire fast path, lazy `VarBind`, `SnmpClientPool`, `load_bundle(lazy=True)`, string interning) |

Both remain MIT-licensed, Python `>=3.10`, and preserve JSON IR `schema_version = 1.1`.

### Upgrade Feasibility Verdict: **Minor Refactor (Near Drop-In)**

- **Zero breaking production API changes.**
- **One confirmed test failure (RFC 1157 bugfix):** In `trishul-snmp 0.7.0` (PR #45), `V1Notifier.send_trap()` stopped auto-prepending `sysUpTime.0` (`1.3.6.1.2.1.1.3.0`) as a varbind because SNMPv1 carries `time-stamp` in the PDU header.
  - **Fix required:** Update `tests/unit/test_snmp_tsnmp_paths.py:975` (`assert "1.3.6.1.2.1.1.3.0" not in varbinds` and assert `d["timestamp"]`) and update the stale comment in `tram/connectors/snmp/sink.py:337-339`.
- **Verified Safe Watch Items:**
  - `trishul_smi.parser._constants.BASE_MIBS` (`tram/core/mib_compiler.py:385`) still exists in `0.6.0` (though private and worth decoupling later).
  - `_TsmiCachingReader` (`tram/core/mib_compiler.py:466-487`) implements `fetch()` only; `ReaderChain` and `MibResolver` duck-type `fetch_with_source` and fall back cleanly.
  - `HttpReader` SSRF guards (`0.5.4+`) block loopback/private IPs and `https→http` downgrades—safe for default `https://mibs.pysnmp.com/asn1/@mib@`, but operators using private-IP MIB mirrors will need an explicit local mirror path.
  - SNMPv3 USM strictness (`0.7.0+`) rejects `noAuthPriv`, `DES`, and empty keys; `tram/connectors/snmp/mib_utils.py:331-344` and `tram/models/pipeline.py:219` already enforce this.
  - `V2cResponder` `max_response_bytes` lowered from `65535` → `4096`; safe for current test fixtures (`tests/unit/test_snmp_tsnmp_paths.py:326`).

### What We Are Leaving on the Table in Current SNMP/MIB Integration

Bumping pins alone gives free gains (up to `4.1×` faster BER/PDU encoding, `3×` faster cold v3 KDF, `4.5×` faster `import trishul_snmp`, `3.3×–7.4×` faster cold `trishul-smi` compiles), but **7 integration anti-patterns** block the biggest wins:

1. **Per-poll, per-target socket & SNMPv3 engine churn** (`tram/connectors/snmp/source.py:624-685, 1288-1356`): `_collect_targets()` constructs a fresh child `SNMPPollSource` and `V1/V2c/V3Manager` per host per poll, allocating up to `max_concurrency` UDP sockets and discarding SNMPv3 engine discovery + localized USM keys every cycle. `SnmpClientPool` (`0.7.2`) uses **1 shared UDP socket** (`18,321 req/s` across 16 hosts) and caches `UsmModel` state (**3.3× faster** warm v3 `authPriv` GET: `3.304 ms → 0.997 ms`).
2. **Hardcoded `GETNEXT`-only walks** (`tram/connectors/snmp/source.py:668-685`): Forces `bulk=False` even on v2c/v3. Switching to `GETBULK` (`max_repetitions=25`) cuts a 200-OID v2c walk from `22.58 ms` to `2.38 ms` (**9.5× speedup**), with automatic v1 downgrade.
3. **Per-record `asyncio.run()` + notifier/socket churn in trap sink** (`tram/connectors/snmp/sink.py:272-361, 464-476`): Calls `asyncio.run(self._send_trap(...))` *inside* the record loop, recreating event loops, UDP sockets, and v3 keys per trap.
4. **Eager full-directory MIB loading** (`tram/connectors/snmp/mib_utils.py:185`): Calls `load_bundle(d)` with `lazy=False`. Switching to `lazy=True` cuts 50-module load time from `60.52 ms` to `18.76 ms` (**3.23× faster**) for numeric and `MODULE::symbol` OIDs.
5. **Linear $O(K)$ enum reverse-scan per row/column** (`tram/connectors/snmp/source.py:1014-1042`): Linearly scans `node.enums.items()` per INTEGER cell; replace with cached `O(1)` `MibBundle.reverse_enum_map(module, symbol)`.
6. **Disabled compiler disk cache & sync-over-async thread bridge** (`tram/core/mib_compiler.py:353-410`, `tram/api/routers/mibs.py:221`): Hardcodes `cache_dir=None` (forfeiting **6.2× faster** warm compiles: `263.7 ms → 42.7 ms`), spawns a `ThreadPoolExecutor` + nested `asyncio.run()` per FastAPI upload, and doesn't expose `CompilerConfig.permissive=True` for non-strict vendor MIBs.
7. **Redundant double JSON round-trip & repeated `get_mib_view()` lookups** (`tram/connectors/snmp/source.py:404, 1372-1377`, `tram/connectors/snmp/sink.py:237`): `_read_targets()` serializes records to JSON, immediately `json.loads()` to inject `_source_host`, and `json.dumps()` again; trap source/sink re-query `get_mib_view()` on every trap.

---

## 2. What We Are Doing Wrong (Verified Bugs, Security Flaws & Defects)

### Critical Findings (Fix Immediately)

| ID | Domain | File & Symbol | Defect & Production Impact |
| :--- | :--- | :--- | :--- |
| **C1** | Core / DevOps | `tram/daemon/server.py:142-232, 240, 276-293` | **Worker `SIGTERM` bypasses graceful shutdown; manager `workers > 1` broken.** Worker mode runs uvicorn in `daemon=True` threads without a main-thread `SIGTERM` handler—Kubernetes `SIGTERM` kills PID 1 immediately, skipping FastAPI `lifespan` drain, micro-batch flush, final outbox delivery, and `journal.close()`. Manager mode passes an instantiated `FastAPI` object with `workers > 1`, which uvicorn rejects/ignores. |
| **C2** | Core | `tram/pipeline/executor.py:1835-1841`, `tram/transforms/counter_delta.py`, `window_aggregate.py` | **Thread-unsafe shared transforms & `set_runtime_meta` race.** Under `thread_workers > 1`, threads share transform instances and mutate `t._meta` per record (cross-contaminating `source_host` across hosts). Stateful transforms have zero locking, corrupting `_windows`/`_due_heap` and racing `on_persist()`; `WindowAggregateTransform.get_state()` returns a live dict reference. |
| **C3** | Core | `tram/pipeline/executor.py:1835-1841`, `tram/transforms/deduplicate.py`, `limit.py` | **Global batch transforms silently no-op.** `_apply_global_transforms` invokes every top-level transform with a 1-element list `[record]`. Placing `deduplicate`, `limit`, `sort`, or `aggregate` in global `transforms:` silently turns them into no-ops (unlike per-sink transforms at `L1974`, which receive the full batch). |
| **C4** | Core | `tram/pipeline/executor.py:3608, 3849, 3867-3872` | **Deadlock & uninterruptible backpressure in threaded stream shutdown.** `chunk_q.put((raw, meta))` and `finally: chunk_q.put(None)` block indefinitely without timeout or `stop_event` checks; stalled workers cause permanent shutdown deadlock. `flusher_thread.join()` is also unbounded. |
| **C5** | Core | `tram/persistence/db.py:1726-1739`, `tram/transforms/counter_delta.py:116, 292, 325` | **Broken cardinality guard & unbounded `counter_delta` state.** `save_transform_state` checks `len(state)` (outer transform count, ~1–2) instead of inner counter/window cardinality, and checks `str` length instead of UTF-8 byte length. `CounterDeltaTransform._state` never evicts stale keys, growing until `TRAM_TRANSFORM_MAX_STATE_BYTES` fails all writes. |
| **C6** | Security | `tram/pipeline/loader.py:22-36, 91-109` | **Env-var secret exfiltration & YAML injection.** `_substitute_env_vars` expands arbitrary `${VAR}` from `os.environ` via raw text substitution *before* `yaml.safe_load()`. Callers hitting `/api/pipelines/dry-run`, `/api/connectors/test-pipeline`, or `POST /api/pipelines` can inject `${TRAM_API_KEY}` or `${TRAM_DB_URL}` into typed fields and extract secrets from validation/connection errors. |
| **C7** | Security | `tram/api/middleware.py:57-59, 94-95, 116-146` | **DB-only auth bypass & default-open internal API.** `APIKeyMiddleware` bypasses all auth when `api_key` and `auth_users` env vars are empty—even when DB-backed users exist. `TRAM_INTERNAL_AUTH_MODE` defaults to `"warn"`, leaving `/api/internal/*` callable without credentials. No RBAC exists. |
| **C8** | Security | `tram/connectors/prometheus_rw/source.py:39, 163-164`, `tram/api/routers/webhooks.py:133` | **Broken bearer auth on Prometheus Remote-Write.** `PrometheusRWSource` stores `self.secret` but never registers it in `_WEBHOOK_SECRETS[self.path]`, leaving `prometheus_rw` ingress silently unauthenticated. `webhooks.py` also reads `_WEBHOOK_SECRETS` outside `_REGISTRY_LOCK`. |
| **C9** | Security / UI | `tram/api/routers/pipelines.py:141-164, 548-558`, `tram/api/routers/ai.py:1075, 1133`, `tram/ui/src/pages/editor.js:521-534` | **Plaintext secret exposure on read & AI secret clobbering.** `GET /api/pipelines/{name}` and `versions/{ver}` return raw unmasked YAML (and `editor.js` caches it in `localStorage`). Conversely, AI `modify`/`fix` redacts secrets to `***redacted***` before calling the LLM, and `editor.js` overwrites the editor directly—saving clobbers live credentials with literal `"***redacted***"`. |
| **C10** | Plugins | `tram/connectors/mqtt/sink.py:53-64`, `tram/connectors/sql/sink.py:77-81` | **MQTT QoS>0 deadlock & invalid SQL upsert.** `MqttSink.write` calls `wait_for_publish()` without `client.loop_start()` (permanent deadlock on QoS>0) and omits `finally: client.disconnect()`. `SqlSink.write` overwrites `mysql_insert` to emit invalid `INSERT REPLACE INTO ...` and sends unchunked `VALUES`. |
| **C11** | DevOps | `helm/values.yaml:7-10, 52, 67-70, 143-164`, `.github/workflows/release.yml:248` | **Published OCI Helm chart ships local kind dev values.** `release.yml` packages `helm/values.yaml` directly, shipping unpullable `local-20260420-v131` tags, `manager.enabled: true`, hardcoded `existingClaim: "manager-data-trishul-ram-manager-0"`, and fixed `NodePort`s (`30001`/`30002`). |
| **C12** | DevOps | `helm/templates/networkpolicy.yaml:15-40` | **Broken `NetworkPolicy` port key & webhook/probe lockout.** References `.Values.worker.agentPort` (actual key: `worker.port`) and restricts all worker ingress to manager→8766 only, blocking webhooks (`8767`), UDP traps/syslog, metrics, and kubelet probes. |
| **C13** | DevOps | `tram/agent/server.py:1290-2175` | **Worker pods expose no `/metrics` endpoint.** `create_worker_app()` never mounts `metrics_router`, making all worker pipeline throughput, latency, error, DLQ, and Kafka lag Prometheus metrics unscrapable in manager+worker mode. |
| **C14** | DevOps | `helm/templates/worker-statefulset.yaml:121-122, 196-197` | **Worker DLQ spool mounted on ephemeral `emptyDir`.** `TRAM_DLQ_SPOOL_DIR` (`/data/dlq-spool`) sits on `emptyDir: {}`, destroying spooled DLQ envelopes on any pod restart/eviction. |
| **C15** | DevOps / CI | `.github/workflows/ci.yml`, `.github/workflows/release.yml` | **Zero security scanning, image signing, provenance, or SBOMs.** No Trivy, `pip-audit`, `gitleaks`, or SAST; `npm ci --no-audit` suppresses npm audits; multi-arch images and OCI charts ship unsigned with no provenance/SBOM. |

### High-Severity Findings Summary

- **Core Runtime & State:**
  - `CounterDeltaTransform._delta_for` (`tram/transforms/counter_delta.py:170-180, 251-326`): misclassifies Counter64 resets as wraps (and loses float precision above $2^{53}$), corrupts state on out-of-order timestamps (`elapsed < 0`), and partially mutates state on multi-field error.
  - `WindowAggregateTransform` (`tram/transforms/window_aggregate.py:191-198, 234-243, 315-361`): a single future timestamp poisons `_max_ts` permanently; `_group_key` merges `None` with `""` and `1` with `"1"`; `first`/`last` track arrival order instead of event time.
  - `PipelineRunContext.errors` (`tram/core/context.py:44, 86, 97`): unbounded `list[str]` causes worker OOM on error storms.
  - `PipelineController._lock` (`tram/pipeline/controller.py:3423-3742, 4658-4667`): held across blocking worker HTTP I/O (stalling API and reconciler); `redispatch_broadcast_slot` leaks zombie streams on CAS miss.
  - `PipelineExecutor._run_batch_chunks_threaded` (`tram/pipeline/executor.py:3241-3268`): marks `units[-1][3] = True` even on mid-file drain stop, prematurely acking partially read files.
  - `create_worker_app` (`tram/agent/server.py:1495-1561, 1754, 1929`): captures `state.drain_deadline` by value (`None`) at run start; never enforces `_worker_slot_capacity()` in `POST /agent/run`.
- **Plugins, API & Security:**
  - **AI key exfiltration & SSRF** (`tram/api/routers/ai.py:125-149, 315-456, 951-1032`): Changing `base_url` while omitting `api_key` preserves and sends the stored key to an attacker-controlled `https://` endpoint; `_base_url_problem` allows `https://169.254.169.254` / `https://127.0.0.1`; Bedrock `urlopen` follows redirects and interpolates unvalidated `model`.
  - **SSRF bypasses** (`tram/api/routers/_net_checks.py:32-55`, `connectors.py:95-124`, `alerts/evaluator.py:98-131`, `ves/sink.py:115`, `opensearch/sink.py:86`): No DNS resolution check, missing `::/128`, `_iter_target_hosts` misses `endpoint_url`/`connection_url`/`targets`, webhook alerts have zero SSRF validation and log URLs at INFO, `urlopen` follows 3xx redirects.
  - **Path traversal & arbitrary file read** (`tram/connectors/file_sink_common.py:262-298, 453, 527`, `ftp/sink.py:148`, `transforms/enrich.py:18-25`, `api/routers/schemas.py:71-84`): `render_filename` allows `/`, `\`, `..`; `LocalRollingBackend`/`SftpRollingBackend`/`FTPSink` lack containment checks; `schemas._safe_join` uses `normpath` instead of `realpath`.
  - **SSH MITM** (`tram/connectors/sftp/{source,sink}.py`): `hostkey=None` disables host-key verification; hardcoded `RSAKey` breaks Ed25519/ECDSA keys.
  - **Format-string injection** (`tram/transforms/template.py:27`, `alerts/evaluator.py:147`, `elasticsearch/sink.py:86`): `str.format_map()` on YAML templates allows attribute traversal.
  - **Reliability & leaks**: `connectors.py` blocks FastAPI's event loop (`_do_test` + `ThreadPoolExecutor.__exit__`); `OpenSearchSink` silently drops partial batch failures when `total_ok > 0`; `FTPSource`/`S3Source`/`RedisSource` delete/move inputs inside `read()` instead of `finalize()`; `KafkaSink`/`ElasticsearchSink`/`OpenSearchSink`/`Redis*`/`InfluxDbSink`/`S3*`/`GcsSink`/`AzureBlobSink`/`_call_ai` leak clients/sockets; `NatsSink`/`WebSocketSink` call `asyncio.run()` per write; `ProtobufSerializer._compile_proto` mutates `sys.path`/`sys.modules` without a lock.
- **DevOps, SRE & Observability:**
  - `/agent/health` always returns HTTP `200` even when `ingress_alive=False`, journal is corrupt, or worker is draining.
  - Enabling `tls.enabled=true` breaks Kubernetes HTTP probes and Docker `HEALTHCHECK`.
  - Static `WorkerPool` (`0..TRAM_WORKER_REPLICAS-1`) breaks HPA / `kubectl scale`; standalone `replicaCount > 1` has no leader election (split-brain polling).
  - No `PodDisruptionBudget`, `startupProbe`, or container-level `securityContext` (`runAsNonRoot`, `readOnlyRootFilesystem`, `capabilities.drop: ["ALL"]`, `seccompProfile`); workers share manager's ServiceAccount with `services`/`endpoints` write RBAC; plaintext secrets injected via `env[].value`.
  - OTel tracing is broken in published images (`tram[otel]` excluded) and worker mode (`init_tracing()` never called, no `traceparent` propagation, no `force_flush()`).
  - No `contextvars` correlation IDs (`request_id`, `run_id`, `trace_id`) in `JsonFormatter`; Kubernetes ConfigMap `..data` symlink swaps break `PipelineWatcher`; DLQ disk spooling lacks metrics, inspection, and replay.
- **UI/UX, Operator & DX:**
  - Fixed `248px` `#sidebar` breaks mobile/narrow viewports; invalid `<div class="health-card">` nested inside `<button id="health-btn">`.
  - Unguarded `setTimeout(() => init(), ...)` in `detail.js` causes surprise redirects after navigating away.
  - Unescaped `statusBadge`/`schedBadge` `innerHTML` interpolations and missing `'` escape in `esc()` (`tram/ui/src/utils.js:97, 125, 135`).
  - `SECRET_NAME_TOKENS` (`tram/api/config_schema.py:22`) misses `auth_key`, `priv_key`, `community`, `account_key`, `connection_string`, `service_account_json`.
  - Air-gapped local LLMs (Ollama/vLLM) blocked by mandatory `api_key` check; up to 120s synchronous AI calls have no streaming, spinner, or cancel button.
  - `tram/ui/vite.config.mjs` has no `/api` proxy (breaking `npm run dev`); `tram pipeline init` emits legacy wrapped `version: "1"` + `sink:` + hardcoded `./input` paths.

---

## 3. How and What to Optimize (Performance Roadmap)

| Area | Hot-Path Bottleneck | Exact File & Symbol | Concrete Optimization | Expected Impact |
| :--- | :--- | :--- | :--- | :--- |
| **SNMP Walks** | Hardcoded `bulk=False` (`GETNEXT`) | `tram/connectors/snmp/source.py:668-685` (`_do_walk_tsnmp`) | Default `bulk=(version != "1")` with configurable `use_bulk` + `max_repetitions=25` | **9.5× faster** 200-OID walks (`22.58 ms → 2.38 ms`) |
| **SNMP Fleet** | Per-target/per-poll socket + v3 KDF churn | `tram/connectors/snmp/source.py:624-685, 1288-1356` | Shared `SnmpClientPool` (1 UDP socket, cached `UsmModel`) + remove `_read_targets` double JSON round-trip | **3.3× faster** warm v3 GETs; `O(1)` FDs; `18k+ req/s` ceiling |
| **SNMP Traps** | `asyncio.run()` + socket open inside record loop | `tram/connectors/snmp/sink.py:464-476` (`SNMPTrapSink.write`) | Hoist `asyncio.run()` out of loop; reuse 1 notifier + cached `self._mib_view` per batch | **5–20× faster** batched trap delivery |
| **MIB Loading & Compile** | Eager `load_bundle(d)`, `cache_dir=None`, linear enum scan | `tram/connectors/snmp/mib_utils.py:185`, `source.py:1014`, `core/mib_compiler.py:359` | `load_bundle(d, lazy=True)`, `MibBundle.reverse_enum_map()`, persistent `.tsmi-cache` dir, native `async def compile_mibs_async` | **3.2× faster** bundle load; **6.2× faster** warm compiles; `O(1)` enum decode |
| **Core Transforms** | Per-record `[record]` dispatch in global transforms | `tram/pipeline/executor.py:1835-1841` (`_apply_global_transforms`) | Pass full `records` batch once per chunk; bisect/per-record fallback only on error | **5–15× faster** transform stage; fixes batch transforms |
| **Serialization & Logging** | Stdlib `json` + double UTF-8 encode/decode; per-log imports | `tram/serializers/{json,ndjson}_serializer.py`, `tram/core/log_config.py:15-36` | Add optional `orjson` fast path (`bytes` directly); hoist `JsonFormatter` imports & ignore `frozenset` | **3–6× faster** JSON/NDJSON; ~40% less GC allocation |
| **Multi-Sink Fan-Out** | Re-serializing identical payloads per sink | `tram/pipeline/executor.py:2061-2062` (`_write_one_sink`) | Cache serialized bytes per `(id(serializer), template_key)` for unmodified sinks | Cuts serialization CPU by **`(K-1)/K`** |
| **Dotted `counter_delta`** | Full `copy.deepcopy(record)` per record | `tram/transforms/counter_delta.py:230, 312-318` | Copy-on-write ancestor dict cloning + pre-bound Prometheus `.labels()` | **2–4× faster** dotted-path counter transforms |
| **Control-Plane RPC** | Fresh `httpx.Client` per checkpoint/poll + per-poll `ThreadPoolExecutor` | `executor.py:970`, `state_store.py:131`, `worker_pool.py:189, 324`, `agent/server.py:523` | Persistent pooled `httpx.Client` + persistent `ThreadPoolExecutor` in `WorkerPool` | **30–70% lower RPC latency**; zero socket/thread churn |
| **Prometheus RW** | Per-request `protoc` subprocess + temp files | `tram/connectors/prometheus_rw/source.py:73-146` | Static prebuilt `FileDescriptorProto` in Python at module init | Removes `protoc` dependency & **10–50 ms/req** fork overhead |
| **Data-Store Sinks** | Unpooled clients, serial Kafka `future.get()`, unbatched Redis, unchunked SQL | `tram/connectors/{kafka,redis,sql,clickhouse,elasticsearch,opensearch,s3,gcs,azure_blob}/sink.py` | Pool clients with `close()`, pipeline Kafka futures + Redis `pipeline(transaction=False)`, chunk SQL inserts (500–1000 rows), add optional `gzip`/`zstd` | **2–10× higher** sink write throughput |
| **SQLite Manager DB** | Default `DELETE` journal mode | `tram/persistence/db.py:52-63` | Enable `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;` | Eliminates API/scheduler SQLite lock stalls |

---

## 4. Code & Repository Hygiene, Testing & Open Issues Triage

### Repository & Build Hygiene Issues
- **Repo bloat (`scripts/perf/results/` & `docs/reviews/`):** `scripts/` holds **2,862 files (4.45 MB)**—nearly twice `tram/` (241 files, 2.45 MB)—mostly raw benchmark JSON/CSV dumps and duplicated harness trees. `docs/reviews/` adds 70 raw `.log`/`.log.gz`/`.xml`/`.png` files, and `docs/_config.yml:29-32` fails to exclude `reviews/`, `plans/`, `ideas/`, and `archive/` from GitHub Pages publishing.
- **Branch sprawl & zero protection:** 19 merged `release/*` (`v1.4.1`–`v1.8.3`) and `docs/*` branches remain open; `main` has `protected: false`. Only 3 of 17 version tags have published GitHub Releases.
- **Broken repo-rename URLs (`trishul-ram` → `trishul-ram-python`):** `README.md` has 6 broken links (including the one-shot `curl` installer at `README.md:261`), `docs/_config.yml` sets `baseurl: "/trishul-ram"`, and `helm/Chart.yaml` points to `https://github.com/trishul/tram`.
- **`.dockerignore` & `.gitignore` defects:** `.dockerignore:43` ignores `tram-ui/node_modules/` instead of `tram/ui/node_modules/` and omits `scripts/` (shipping 2,862 perf files into Docker build contexts). `.gitignore` duplicates `CLAUDE.md` (while `CLAUDE.md` is tracked and drifted across 6 sections), has a bare `Docker` line (`L59`), and omits `.slim/` and `.mypy_cache/`.
- **Packaging & Dockerfile drift:** Dropped `PyMySQL` remains in `pyproject.toml:49, 76, 174`; dead `libomniorb4-3t64` is installed in all 3 Dockerfiles; `Dockerfile` omits `MALLOC_ARENA_MAX=2`; `Dockerfile.worker` misses `/var/lib/tram/worker` dir creation; `docker-compose.yml:69` builds `tram-manager` from standalone `Dockerfile` and uses `atmoz/sftp:latest`; all 3 Dockerfiles duplicate stages instead of a single multi-target `Dockerfile` with digest-pinned bases and a Python lockfile.
- **CI/CD & Testing gaps:** `ci.yml` installs `.[dev]` instead of `.[dev,all]` (skipping real optional-connector tests until tag time), lacks `ruff format --check`, `mypy`, `shellcheck`, `helm template` matrix, container runtime smoke tests, `permissions:`, `concurrency:`, SHA-pinned Actions, and automated PyPI + GitHub Release publishing. Six modules (`tracing.py`, `_net_checks.py`, `config_utils.py`, `path_patterns.py`, `base_serializer.py`, `base_transform.py`) have zero direct test coverage, and live-broker tests sit in `tests/unit/` instead of `tests/integration/`.

### Triage of All 14 Open GitHub Issues (0 Open PRs)

| Issue | Title / Scope | Current State & Recommended Action |
| :--- | :--- | :--- |
| **#71** | Vendor `treq` `_providers/` layer (tagged `v1.5.0`) | **Stale milestone** (repo at `v1.8.3`). Re-target to `v1.9.x` or close if direct provider layer is retained. |
| **#41** | AI expansion cycle (A6 template-grounded gen, A7 fix loop, B1 triage) | Partially shipped in `v1.8.2` (`0b0ced2`). Split out completed items; merge remaining streaming/staged-diff items with Wave 3 UI/AI work. |
| **#42** | Authoring-UX + data layer (Pydantic descriptions, examples, autocomplete) | Still valid; re-baseline from `1.4.x` to `v1.9.x` alongside CodeMirror 6 upgrade. |
| **#58** | Kafka connector robustness | Partially shipped in `v1.8.0`/`v1.8.3`. Audit completed items; fold `KafkaSink.close()` and pipelined `future.get()` into Wave 2. |
| **#59** | SFTP/FTP/gNMI parity | Valid; fold SSH host-key verification, Ed25519 keys, and `FTPSource.finalize()` into Wave 1/2. |
| **#60** | Data-store connectors (OpenSearch, ClickHouse, InfluxDB, REST, S3) | Partially shipped for ClickHouse. Fold OpenSearch partial-error fix, ClickHouse buffer cap, client pooling, and `RestSource` `max_pages` into Wave 2. |
| **#61** | Messaging connectors (MQTT, AMQP, NATS) | AMQP hardened in `v1.8.0`/`v1.8.3`. Fold MQTT `loop_start()` deadlock fix and persistent NATS sink into Wave 1/2. |
| **#62** | Ops & observability UX (DLQ viewer, WS logs, cluster controls, DAG) | Large 8-item umbrella epic—split into smaller issues (prioritize DLQ browser/replay + Cluster Drain/Resume). |
| **#63** | Security & multi-tenancy (RBAC, per-pipeline keys, audit log) | High-priority enterprise gap—align with Wave 1 auth/middleware fixes. |
| **#64** | New connectors & serializers (SMTP/gRPC/Syslog, 3GPP PM-XML source) | Pure feature backlog (note: `pm_xml` serializer already exists). Keep in backlog. |
| **#66** | Telecom domain hardening (timezone scheduling, backfill, CORBA, KPIs) | Split core `align_timezone`/backfill from telecom-specific items. |
| **#67** | Extensibility: hot-loadable custom logic (Starlark/execd) | Keep as design-gated RFC; add `importlib.metadata.entry_points` plugin discovery first. |
| **#68** | Infra: Manager HA (leader election) + graceful worker drain | Worker drain shipped in `v1.8.0` (fix `SIGTERM` bug in Wave 0); keep Manager HA & dynamic `WorkerPool` open. |
| **#69** | Core design follow-ups (`E.2`, `F.1` state compaction, `align_timezone`, affinity) | Ready to pull `F.1` state compaction/TTL eviction into Wave 1 (`counter_delta` eviction). |

---

## 5. Phased Closure & Execution Plan (Waves 0–4)

### Wave 0 — Immediate Release Blockers & Zero-Risk Upgrade Gate (Days 1–3)
*Goal: Unblock broken releases, stop silent data/credential loss, and land the baseline `trishul-smi`/`trishul-snmp` upgrade.*

1. **PR 0.1 — Downstream Baseline Upgrade (`v0.6.0` / `v0.7.2`)**
   - Files: `pyproject.toml:67-68`, `tests/unit/test_snmp_tsnmp_paths.py:975`, `tram/connectors/snmp/sink.py:338-339`.
   - Action: Bump to `trishul-smi==0.6.0` and `trishul-snmp[v3]==0.7.2`, update SNMPv1 `sysUpTime.0` assertion, run full pytest + cross-stack wire tests.
2. **PR 0.2 — Helm Production Defaults, `NetworkPolicy`, & Worker Shutdown/Observability**
   - Files: `helm/values.yaml`, `helm/values-kind.yaml` (new), `helm/templates/networkpolicy.yaml`, `helm/templates/*statefulset.yaml`, `tram/daemon/server.py`, `tram/agent/server.py`, `tram/api/middleware.py`.
   - Action: Separate prod vs kind Helm values; fix `worker.port` + ingress/probe ports in `NetworkPolicy`; add `scheme: HTTPS` for TLS probes; fix worker-mode `SIGTERM` handler so uvicorn `lifespan` drains cleanly; mount `/metrics` and add `/agent/ready` (503 on drain/corrupt journal/dead ingress) on workers; mount `TRAM_DLQ_SPOOL_DIR` on persistent worker storage with metrics.
3. **PR 0.3 — Critical Security & Secret-Protection Hotfix**
   - Files: `tram/pipeline/loader.py`, `tram/api/middleware.py`, `tram/connectors/prometheus_rw/source.py`, `tram/api/routers/{webhooks,ai,pipelines,_net_checks,connectors}.py`, `tram/api/config_schema.py`, `tram/ui/src/pages/editor.js`.
   - Action: Move `${VAR}` substitution *after* `yaml.safe_load()` with strict allowlist + error redaction; fix DB-only auth bypass and default `TRAM_INTERNAL_AUTH_MODE="enforce"` when auth is active; register `PrometheusRWSource` secret in `_WEBHOOK_SECRETS`; clear stored AI `api_key` on `base_url`/`provider` change + enforce DNS-resolved SSRF checks; expand `SECRET_NAME_TOKENS`; mask secrets on pipeline read and prevent AI `modify`/`fix` from clobbering inline secrets with `***redacted***`.

### Wave 1 — Core Runtime Correctness, Concurrency & Plugin Reliability (Days 4–10)
*Goal: Eliminate data corruption, deadlocks, memory leaks, and connector security bugs.*

4. **PR 1.1 — Core Executor Thread-Safety, Batch Transforms & Shutdown**
   - Files: `tram/pipeline/executor.py`, `tram/transforms/{counter_delta,window_aggregate,stateful}.py`, `tram/persistence/db.py`, `tram/core/context.py`.
   - Action: Pass `meta` as argument/thread-local instead of mutating `t._meta`; lock or serialize stateful transforms; execute global transforms on full batches with per-record error fallback; fix `_stream_run_threaded` queue deadlock and mid-file drain finalization; fix Counter64 reset math, `elapsed <= 0`, atomic multi-field commits, and key TTL/LRU eviction; guard `window_aggregate` future watermark skew, typed `_group_key`, and event-time `first`/`last`; fix `save_transform_state` inner cardinality + UTF-8 byte checks; cap `PipelineRunContext.errors` (`deque(maxlen=500)`).
5. **PR 1.2 — Controller Lock Hygiene, Worker Capacity & SQLite WAL**
   - Files: `tram/pipeline/{controller,manager}.py`, `tram/agent/server.py`, `tram/persistence/db.py`.
   - Action: Move worker HTTP calls outside `PipelineController._lock` with compensating `stop_run` on CAS miss; pass `deadline_fn` callable to executors; enforce `_worker_slot_capacity()` in `POST /agent/run`; add `RLock` to `PipelineManager`; enable SQLite `WAL` mode in `TramDB`; fix `_rate_limit` token bucket and release `flush_lock` during sleeps.
6. **PR 1.3 — Connector Correctness, Path Traversal & SSH Hardening**
   - Files: `tram/connectors/mqtt/sink.py`, `sql/sink.py`, `opensearch/sink.py`, `kafka/sink.py`, `file_sink_common.py`, `sftp/{source,sink}.py`, `ftp/{source,sink}.py`, `s3/source.py`, `redis/source.py`, `transforms/template.py`, `api/routers/{connectors,schemas}.py`, `serializers/{protobuf,asn1}_serializer.py`.
   - Action: Fix `MqttSink` `loop_start()` deadlock and `SqlSink` upsert/chunking; fail `OpenSearchSink` on partial errors; add `KafkaSink.close()` and client cleanup across all sinks; offload `connectors.py` test probes off the event loop; move destructive post-read cleanup into `BaseSource.finalize()`; enforce path containment + `realpath`; require SSH host-key verification + Ed25519 support; replace `str.format_map` in `TemplateTransform`; lock `ProtobufSerializer` / `Asn1Serializer` caches.

### Wave 2 — High-Impact Performance Optimization & SNMP Unlock (Week 3)
*Goal: Capture the 3×–9.5× speedups across SNMP, serialization, RPCs, and sinks.*

7. **PR 2.1 — Unlock `trishul-snmp 0.7.2` & `trishul-smi 0.6.0` Performance**
   - Files: `tram/connectors/snmp/{source,sink,mib_utils}.py`, `tram/models/pipeline.py`, `tram/core/mib_compiler.py`, `tram/api/routers/mibs.py`.
   - Action: Adopt `SnmpClientPool` for fleet polling; enable `GETBULK` (`use_bulk=True`, `max_repetitions=25`); hoist `SNMPTrapSink` batch sends into one loop/notifier; enable `load_bundle(d, lazy=True)` + `reverse_enum_map()`; enable `.tsmi-cache` disk cache, `permissive` upload option, and native `async def compile_mibs_async`.
8. **PR 2.2 — Core & Connector Hot-Path Acceleration**
   - Files: `tram/serializers/{json,ndjson}_serializer.py`, `tram/core/log_config.py`, `tram/pipeline/{executor,state_store}.py`, `tram/agent/worker_pool.py`, `tram/connectors/prometheus_rw/source.py`, `tram/connectors/{kafka,redis,clickhouse,sql,elasticsearch,opensearch,nats,websocket}/sink.py`.
   - Action: Add `orjson` fast path + multi-sink serialization cache + COW `counter_delta`; pool `httpx.Client` and `WorkerPool` `ThreadPoolExecutor`; replace `PrometheusRWSource` per-request `protoc` fork with static `FileDescriptorProto`; pipeline Kafka futures & Redis writes; add `max_buffer_rows` cap to `ClickHouseSink`; pool remaining sink clients with connect/read timeouts.

### Wave 3 — UI/UX Polish, AI Ergonomics & Operator/DX Upgrades (Week 4)
*Goal: Eliminate UX friction, XSS/a11y defects, and Day-2 operator blind spots.*

9. **PR 3.1 — UI Security, Lifecycle, Mobile & A11y Quick Wins**
   - Files: `tram/ui/index.html`, `src/style.css`, `src/{utils,api,page,health,main}.js`, `src/pages/{detail,editor,settings}.js`, `vite.config.mjs`, `tram/api/app.py`.
   - Action: Escape `statusBadge`/`schedBadge` + `'` in `esc()`; add CSP/security headers; fix `detail.js` `setTimeout` route race, button double-click lockup, restart confirmation, and live polling; pause polling on `document.hidden`; add responsive mobile sidebar drawer, `<main>`/`aria-label`/tablist semantics, and un-nest `#health-card` from `<button>`; add `vite.config.mjs` `/api` proxy.
10. **PR 3.2 — AI UX, CodeMirror 6, CLI & Day-2 Operator Controls**
    - Files: `tram/api/routers/ai.py`, `tram/ui/src/pages/{editor,cluster,detail}.js`, `tram/cli/main.py`, `tram/registry/registry.py`.
    - Action: Allow empty `api_key` for local/private LLM `base_url`s (Ollama/vLLM) + Clear buttons in Settings; add SSE streaming (`POST /api/ai/suggest/stream`) with `AbortController` cancel and Accept/Reject staged diff against pre-AI snapshot; replace `<textarea>` with CodeMirror 6; add Cluster Drain/Resume buttons and DLQ browser/replay tab; fix `tram pipeline init` schema, unify `tram validate`, add `--json`/`--yes`, and add `entry_points` plugin discovery.

### Wave 4 — DevOps Hardening, CI/CD Supply Chain & Repo Hygiene (Week 5)
*Goal: Production-grade Kubernetes, hardened containers, clean Git history, and automated security/release gates.*

11. **PR 4.1 — Kubernetes Security, Observability & Scaling Hardening**
    - Files: `helm/templates/{manager,worker}-statefulset.yaml`, `statefulset.yaml`, `role-k8s-services.yaml`, `pdb.yaml` (new), `servicemonitor.yaml` (new), `tram/telemetry/tracing.py`, `tram/core/log_config.py`, `tram/watcher/pipeline_watcher.py`, `tram/agent/worker_pool.py`.
    - Action: Separate zero-RBAC worker `ServiceAccount`; add container `securityContext` (`runAsNonRoot`, `readOnlyRootFilesystem`, `drop: ALL`, `seccompProfile`), `startupProbe`, `PDB`, and Secret-backed auth/DB env vars; wire OTel tracing in worker mode + W3C `traceparent` + `contextvars` log correlation IDs; handle ConfigMap `..data` symlink swaps in `PipelineWatcher`; support dynamic worker discovery (EndpointSlice / heartbeat) for HPA scaling.
12. **PR 4.2 — Container Consolidation, CI/CD Security Gates & Repo Cleanup**
    - Files: `Dockerfile` (consolidated multi-target), `.dockerignore`, `.gitignore`, `docker-compose.yml`, `pyproject.toml`, `.github/workflows/{ci,release,deploy-docs}.yml`, `README.md`, `docs/_config.yml`, `CLAUDE.md`, `helm/Chart.yaml`.
    - Action: Consolidate 3 Dockerfiles with digest-pinned bases, lockfile, split dependency layer, `MALLOC_ARENA_MAX=2`, and no `libomniorb`/`PyMySQL`; fix `.dockerignore`/`docker-compose.yml`; add `permissions:`, `concurrency:`, SHA-pinned actions, `.[dev,all]` test matrix, `mypy`, `ruff format --check`, `pip-audit`, `trivy`, Cosign/SBOM, container smoke test, and automated GitHub Release/PyPI publish; fix all `trishul-ram` → `trishul-ram-python` URLs, exclude `reviews/`/`plans/`/`ideas/`/`archive/` from Jekyll, reconcile `CLAUDE.md`, archive `scripts/perf/results/`, delete 19 stale branches, enable `main` branch protection, and triage the 14 open issues.
