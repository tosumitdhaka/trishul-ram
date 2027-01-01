# TRAM Performance Engineering & Release Log

Version-by-version record of **what changed**, **how much throughput/latency improved**, and **why it worked** — maintained alongside the raw JSON snapshots in `scripts/perf/microbench/results/v<version>/` as a reproducible engineering record and technical blog reference.

## v1.14.2 — paired correctness and workload measurements

The [release benchmark report](v1.14.2-performance-report.md) compares the reviewed pre-packaging and versioned candidate implementations against the v1.14.1 runtime on Linux x86-64. Disk-backed SQLite file tracking (two 500-file check/mark request pairs) took 195.437 → 22.282 ms; one 60,000-row NDJSON array line took 210.646 → 19.124 ms. Normal CSV/JSON pipeline controls stayed near baseline. Four correctness fixes are reported separately from speedups. This is not a new run of the historical capacity benchmarks below. The tagged v1.14.2 artifacts were published on 2026-12-31 UTC and [passed deployed smoke](https://github.com/tosumitdhaka/trishul-ram/actions/runs/53013729394); the paired workload measurements are not timings of those published artifacts.

## `v1.14.0` — Isolated 4-Version Regression & Throughput Verification (`v1.8.3` → `v1.14.0`)

Apples-to-apples verification across four releases (`v1.8.3` @ `2751401`, `v1.9.3` @ `474fcd6`, `v1.10.0` @ `2bc4425`, `v1.14.0` @ `83e5802`) confirming zero data-plane regression through the `v1.11`–`v1.14` UI, HA, and security hardening releases — with continued gains on CSV passthrough (**1.21M rec/s, 13.32×**), NDJSON sweep (**321.4k rec/s, 3.97×**), and 5-stage stateless chains (**235.1k rec/s, 3.72×**).

### Isolated Benchmark (`1 vCPU · 2 GiB cap · CPython 3.13.18`)
Measured as median of 5 interleaved rounds (rotating tag order each round, 1 discarded warmup per isolated subprocess from a minimal-RSS parent) pinned to 1 vCPU (`taskset -c 0`) with a 2 GiB cap (`prlimit --as=2147483648`) on Intel Xeon Platinum 8481C (Linux 6.12), CPython 3.13.18, `orjson` 3.13.0, and `pydantic` 2.14.4 using deterministic CDR datasets (`seed=42`, `scripts/perf/microbench/corpus.py`). Peak RSS is `resource.getrusage(RUSAGE_SELF).ru_maxrss` (MiB).

#### End-to-End Pipelines (50,000 CDRs · rec/s · Peak RSS)

| Workload | `v1.8.3` (Baseline) | `v1.9.3` (vs `v1.8.3`) | `v1.10.0` (vs `v1.8.3`) | `v1.14.0` (vs `v1.8.3`) |
|---|---:|---:|---:|---:|
| `s2_local_local_csv` (CSV → CSV passthrough) | 91.1k · 193 MB | 98.9k (1.09×) · 193 MB | 1.10M (12.03×) · 72 MB | **1.21M (13.32×) · 72 MB** |
| `fsweep_ndjson` (NDJSON → NDJSON) | 81.0k · 278 MB | 104.0k (1.28×) · 570 MB | 263.7k (3.25×) · 176 MB | **321.4k (3.97×) · 177 MB** |
| `t5_chain` (5-stage stateless chain) | 63.3k · 175 MB | 116.5k (1.84×) · 245 MB | 223.6k (3.53×) · 205 MB | **235.1k (3.72×) · 206 MB** |
| `fsweep_json` (JSON → JSON) | 103.1k · 214 MB | 221.9k (2.15×) · 204 MB | 333.7k (3.24×) · 205 MB | **337.1k (3.27×) · 205 MB** |
| `t1_project_filter` (JSON → filter + project) | 107.9k · 175 MB | 211.0k (1.96×) · 204 MB | 274.9k (2.55×) · 205 MB | **279.3k (2.59×) · 206 MB** |
| `t3_deduplicate` (JSON → dedup → JSON)\* | 102.5k · 215 MB | 189.1k (1.85×) · 204 MB | 277.5k (2.71×) · 205 MB | **258.8k (2.53×) · 206 MB** |
| `t4_counter_delta_window` (stateful delta + window) | 74.2k · 78 MB | 115.6k (1.56×) · 93 MB | 169.4k (2.28×) · 94 MB | **170.3k (2.30×) · 94 MB** |

*\*In `v1.8.3`, `t3_deduplicate` applied transforms per record (50,000 out); `v1.9.3+` batches transforms and outputs 45,001 deduplicated records. All other pipelines produced identical output counts across all four tags (`50,000`, `50,000`, `50,000`, `50,000`, `40,122`, `8`).*

#### All 14 Transformations (10,000 CDRs · rec/s)

| Transform | `v1.8.3` (Baseline) | `v1.9.3` (vs `v1.8.3`) | `v1.10.0` (vs `v1.8.3`) | `v1.14.0` (vs `v1.8.3`) |
|---|---:|---:|---:|---:|
| `jmespath` (nested/dotted extraction) | 106.8k | 102.8k (0.96×) | 1.69M (15.78×) | **1.71M (16.03×)** |
| `filter` (expression predicate) | 438.1k | 3.48M (7.95×) | 3.69M (8.42×) | **3.73M (8.51×)** |
| `hex_decode` (packed IPv4 hex) | 84.0k | 84.5k (1.01×) | 490.4k (5.84×) | **483.0k (5.75×)** |
| `add_field` (derived expressions) | 205.9k | 812.0k (3.94×) | 809.1k (3.93×) | **781.9k (3.80×)** |
| `deduplicate` (10% duplicates, stateful) | 1.84M | 6.10M (3.32×) | 6.15M (3.35×) | **5.58M (3.04×)** |
| `project` (6-field projection) | 925.0k | 2.70M (2.92×) | 2.76M (2.98×) | **2.67M (2.89×)** |
| `explode` (2-element list fan-out) | 195.3k | 177.6k (0.91×) | 430.9k (2.21×) | **431.9k (2.21×)** |
| `cast` (string → float/int/bool) | 837.4k | 1.50M (1.79×) | 1.47M (1.76×) | **1.39M (1.66×)** |
| `counter_delta` (500 cell series × 2 counters) | 191.7k | 285.4k (1.49×) | 292.5k (1.53×) | **313.6k (1.64×)** |
| `window_aggregate` (500 groups, 900s window) | 121.1k | 184.3k (1.52×) | 180.8k (1.49×) | **181.0k (1.49×)** |
| `select_from_list` (serving cell match) | 650.5k | 498.0k (0.77×) | 947.9k (1.46×) | **948.9k (1.46×)** |
| `rename` (3-field rename) | 841.3k | 1.12M (1.33×) | 1.20M (1.43×) | **1.15M (1.36×)** |
| `json_flatten` (nested session object) | 349.4k | 354.0k (1.01×) | 484.8k (1.39×) | **456.7k (1.31×)** |
| `aggregate` (group by `cell_id`, `rat`) | 406.1k | 509.3k (1.25×) | 486.4k (1.20×) | **501.4k (1.23×)** |

## `v1.10.0` — Backend Data-Plane Optimization (AST Fusion, Byte Passthrough, Core `orjson`, Micro-Optimizations & Arrow Columnar Lane)

Four optimization waves (`v1.10.0`–`v1.10.3`, merged in PR #120) targeting executor overhead, serialization, transform hot paths, and zero-dict columnar execution. See [`docs/benchmarks/v1.10-performance-report.md`](v1.10-performance-report.md) for full wave-by-wave attribution and [`docs/reviews/v1.10-full-diff-independent-review.md`](../reviews/v1.10-full-diff-independent-review.md) for the independent security/correctness audit.

### What Changed
1. **Wave 1 — Executor Core (`transform_fusion.py`, `byte_passthrough.py`, `counter_delta.py`, `window_aggregate.py`)**: AST-compiled stateless transform fusion, single-lock `apply_batch()` stateful protocol with gated eviction, and zero-parse/validate-only same-serializer byte passthrough.
2. **Wave 2 — Core `orjson` & Runtime Hygiene (`pyproject.toml`, `ndjson_serializer.py`, `prometheus_rw/source.py`, `local/source.py`, `executor.py`)**: Promoted `orjson` to a core dependency (`ensure_ascii=False` default on NDJSON), `DecodedBatch` bypass for Prometheus Remote Write, lazy `LocalSource` SHA-256 when `skip_processed=False`, pre-parsed `RollingWriter` templates, `TRAM_HTTP_ACCELERATED=1` in Dockerfiles, and gated `post_batch_cleanup()` GC + `malloc_trim(0)` (`TRAM_POST_BATCH_TRIM_BYTES` / `TRAM_POST_BATCH_TRIM_RSS_MB`).
3. **Wave 3 — Transform & Serializer Micro-Optimizations**: Targeted hot-loop rewrites across 17 transforms (`jmespath` flat/dotted fast path, `hex_decode` TBCD table + `socket.inet_ntop`, `explode` hoisted shallow clone, `select_from_list` specialized matchers, `json_flatten` in-place accumulator, etc.), direct validated string builders for `xml`/`pm_xml` (retaining `defusedxml` parsing), uniform-schema `csv.writer` + `itemgetter`, and streaming `parse_chunks()` across CSV, NDJSON, and Parquet.
4. **Wave 4 — Arrow Columnar Lane, `mmap` Chunking, Pipelined I/O & Process Sharding (`columnar_lane.py`, `pipelined_io.py`, `process_sharding.py`, `local/source.py`)**: Zero-dict `pyarrow.compute` columnar lane for eligible CSV/Parquet pipelines, `LocalSource.mmap_chunk_bytes` + `hashlib.file_digest`, opt-in `pipelined_io: true` 3-stage thread overlap, and opt-in `process_workers: 2..32` forkserver sharding.

### Container Benchmark (`v1.9.3 → v1.10.0`, 50k E2E & Feature Benchmarks)
Measured on Python 3.11.2, Intel Xeon Platinum 8481C (2 vCPU container), tmpfs, PyArrow 26.0.1 (1 warmup + median of 3 reps):

> **Benchmark Environment Note:** These historical `v1.10.0` Wave 1–4 figures were measured on Python 3.11.2 / 2 vCPU. For the current apples-to-apples isolated CPython 3.13.18 (`1 vCPU + 2 GiB`) benchmark table with E2E Peak RSS across `v1.8.3` → `v1.10.0`, see [`README.md`](../../README.md#benchmarks).

| Workload | `v1.9.3` Baseline | `v1.10.0` (Wave 4) | Speedup |
|---|---:|---:|---:|
| `s2_local_local_csv` (50k CSV→CSV passthrough) | 0.4478 s (111,657/s) | **0.0243 s (2,057,613/s)** | **18.43×** |
| `t5_chain` (50k 5-stage stateless chain) | 0.4996 s (100,080/s) | **0.1962 s (254,842/s)** | **2.55×** |
| `t4_counter_delta_window` (50k stateful) | 0.3829 s (130,582/s) | **0.2225 s (224,719/s)** | **1.72×** |
| `fsweep_json` (50k JSON→JSON sweep) | 0.2427 s (206,016/s) | **0.1462 s (341,997/s)** | **1.66×** |
| `t3_deduplicate` (50k dedupe) | 0.2607 s (191,791/s) | **0.1788 s (279,642/s)** | **1.46×** |
| `t1_project_filter` (50k project + filter) | 0.2386 s (209,556/s) | **0.1711 s (292,227/s)** | **1.39×** |
| `columnar_csv_50k` (50k in → 40,122 out) | 0.3034 s (164,799/s) | **0.0779 s (641,849/s)** | **3.89×** |
| `columnar_parquet_50k` (50k in → 40,122 out) | 0.2133 s (234,412/s) | **0.0607 s (823,723/s)** | **3.51×** |

Top microbenchmark gains (`v1.9.3 → v1.10.0`): `jmespath` **14.31×** (`1.58M rec/s`), `hex_decode` **6.80×** (`540.6k rec/s`), `xml` serialize **5.34×** (`208.0k rec/s`), `pm_xml` serialize **4.43×** (`443.9k rec/s`), `explode` **3.29×** (`599.8k rec/s`), `select_from_list` **1.99×** (`1.21M rec/s`), `ndjson` serialize **1.60×** (`1.24M rec/s`).

## `v1.9.3` — Async Event-Loop Offloading, Atomic DLQ Replay, OTel Lifecycle, Helm/Ops & UI/CLI Hardening

### What Changed
1. **Non-Blocking Event-Loop Offloading (`tram/api/routers/auth.py`, `tram/api/routers/dlq.py`)**: Offloaded synchronous `scrypt` password hashing/verification and synchronous DLQ spool disk/sink I/O onto `asyncio.to_thread()` so concurrent login bursts or slow DLQ replays cannot stall the FastAPI event loop.
2. **Atomic DLQ Replay Claiming (`tram/api/routers/dlq.py`)**: Replaced read-then-unlink replay with an atomic `os.replace(path, .<name>.claiming-<id>)` claim (returning `409 Conflict` on concurrent replay and restoring the original file on sink write failure).
3. **API Validation, Upload Bounds & Rate-Limit Hard Cap (`tram/api/routers/pipelines.py`, `mibs.py`, `schemas.py`, `tram/api/middleware.py`)**:
   - Enforced `lint(config)` error-severity checks on `PUT /api/pipelines/{name}` (matching `POST /api/pipelines` Issue #85).
   - Bounded MIB and schema upload reads via `TRAM_MAX_UPLOAD_BYTES` (10 MiB default), returning `413 Payload Too Large` before unbounded allocation.
   - Added a hard `max_tracked_ips=10_000` upper bound to `RateLimitMiddleware._evict_if_large()` evicting oldest non-inflight entries under high-cardinality IP floods.
4. **Signal-Handler Deadlock Fix & OTel Tracing Lifecycle (`tram/daemon/server.py`, `tram/api/app.py`)**: Removed `logger.info()` calls from POSIX `SIGTERM`/`SIGINT` handlers (preventing `logging._lock` re-entrancy deadlocks), added `shutdown_tracing()` to manager lifespan shutdown, and wired `init_tracing()`/`shutdown_tracing()` into worker lifespan startup/shutdown.
5. **Helm, Compose, Demo Pipeline, UI & CLI (`helm/templates/servicemonitor.yaml`, `helm/values.yaml`, `docker-compose.yml`, `pipelines/kafka-to-clickhouse-demo.yaml`, `tram/ui/src/api.js`, `tram/ui/src/pages/detail.js`, `tram/cli/main.py`)**:
   - Added TLS `scheme: https` + `tlsConfig` and optional distributed worker `ServiceMonitor` scrape support.
   - Removed shared SQLite journal volume across scaled `tram-worker` replicas in `docker-compose.yml`.
   - Fixed unbound `record.get(...)` and `last_run_status == 'error'` expressions in `pipelines/kafka-to-clickhouse-demo.yaml`.
   - Passed `{ revealSecrets: true }` in `detail.js:_detailTestConnectors()` and formatted FastAPI 422 array `detail` payloads cleanly in `api.js`.
   - Fixed `tram/cli/main.py`: `soft_wrap=True, markup=False, highlight=False` on `--json`, `.rstrip("/")` on `TRAM_API_URL`, and clean `httpx.TimeoutException` handling.

### Bare-Metal WSL A/B Benchmark (`v1.9.0 → v1.9.3`, Cumulative Patch Train)
Measured back-to-back on the same WSL2 host (`Ghaatak`, Python 3.13, `v1.9.0` @ `95c01a3` vs `v1.9.3` @ `474fcd6`, 1 warmup + median of 3 reps; `fsweep_json` untouched control at **0.99× / -1.0%**):

#### End-to-End Pipelines (50,000 CDRs)

| Pipeline | `v1.9.0` rec/s | `v1.9.3` rec/s | `v1.9.3` median | Speedup |
|---|---:|---:|---:|---:|
| `t5_chain` | 128,469 | **197,707** | 0.253 s | **1.54× (+53.9%)** |
| `t4_counter_delta_window` | 139,978 | **210,970** | 0.237 s | **1.51× (+50.7%)** |
| `t1_project_filter` | 264,971 | **360,750** | 0.139 s | **1.36× (+36.1%)** |
| `t3_deduplicate` | 341,763 | **377,358** | 0.133 s | **1.10× (+10.4%)** |
| `s2_local_local_csv` | 176,741 | **194,856** | 0.257 s | **1.10× (+10.2%)** |
| `fsweep_json` (control) | 380,518 | **376,790** | 0.133 s | 0.99× (-1.0%) |

#### Serializers (10,000 CDRs)

| Serializer | `v1.9.0` parse | `v1.9.3` parse | Parse Δ | `v1.9.0` ser | `v1.9.3` ser | Ser Δ |
|---|---:|---:|---:|---:|---:|---:|
| `csv` | 393,056 | **469,812** | **1.20× (+19.5%)** | 504,177 | **585,873** | **1.16× (+16.2%)** |
| `json` | 668,058 | **676,445** | 1.01× (+1.3%) | 4,044,210 | **4,018,212** | 0.99× (-0.6%) |
| `ndjson` | 773,043 | **787,783** | 1.02× (+1.9%) | 1,366,026 | **1,380,837** | 1.01× (+1.1%) |
| `bytes` | 1,371,936 | **1,446,021** | 1.05× (+5.4%) | 1,848,966 | **1,911,721** | 1.03× (+3.4%) |
| `xml` | 62,200 | **61,983** | 1.00× (-0.3%) | 101,936 | **101,457** | 1.00× (-0.5%) |
| `pm_xml` | 161,511 | **153,358** | 0.95× (-5.0%) | 219,438 | **219,996** | 1.00× (+0.3%) |
| `asn1` | 79,339 | **77,412** | 0.98× (-2.4%) | n/a | n/a | — |

#### Optimized Transforms (10,000 CDRs)

| Transform | `v1.9.0` rec/s | `v1.9.3` rec/s | `v1.9.3` µs/rec | Speedup |
|---|---:|---:|---:|---:|
| `filter` | 808,424 | **5,181,745** | 0.193 | **6.41× (+541.0%)** |
| `deduplicate` | 3,787,065 | **15,678,306** | 0.064 | **4.14× (+314.0%)** |
| `add_field` | 361,692 | **1,462,062** | 0.684 | **4.04× (+304.2%)** |
| `project` | 1,409,812 | **3,872,467** | 0.258 | **2.75× (+174.7%)** |
| `rename` | 1,306,534 | **2,296,085** | 0.436 | **1.76× (+75.7%)** |
| `template` | 675,026 | **1,170,643** | 0.854 | **1.73× (+73.4%)** |
| `window_aggregate` | 198,820 | **320,641** | 3.119 | **1.61× (+61.3%)** |
| `drop` | 2,688,554 | **4,266,355** | 0.234 | **1.59× (+58.7%)** |
| `counter_delta` | 307,565 | **482,626** | 2.072 | **1.57× (+56.9%)** |
| `cast` | 1,486,676 | **2,291,721** | 0.436 | **1.54× (+54.2%)** |
| `timestamp_normalize` | 434,145 | **583,002** | 1.715 | **1.34× (+34.3%)** |
| `value_map` | 3,587,544 | **4,524,041** | 0.221 | **1.26× (+26.1%)** |
| `aggregate` | 940,059 | **1,003,156** | 0.997 | **1.07× (+6.7%)** |

### Regression Check (`v1.9.2 → v1.9.3`)
No transform, serializer, or executor hot-path files were modified in `v1.9.3`. The full unit + integration suite passes (**3,850 passed, 78 skipped, 0 failed**, **85.69% coverage** vs. 75% gate, including 7 new Wave C hardening tests).

## `v1.9.2` — Transform Hot-Path Compilation, Serializer Zero-Copy & Sink Client Pooling

### What Changed
1. **Safe AST Fast-Path Compilation (`tram/transforms/filter_rows.py`, `tram/transforms/add_field.py`)**: Compiled common safe expressions (comparisons, boolean ops, arithmetic, ternary `if/else`, and pure whitelisted built-ins like `round`/`abs`/`min`/`max`) directly into Python callables on the record dict — bypassing `simpleeval` per-record AST interpretation and eliminating per-record `names = {**new_record, "record": ..., "pipeline": ...}` dict allocations in `add_field`. Expressions referencing `record`, `pipeline`, `now()`, attribute access, or unsupported AST nodes transparently fall back to `simpleeval`.
2. **Compiled Flat-Key Fast Paths (`tram/transforms/path_utils.py`, `project.py`, `deduplicate.py`, `template.py`, `rename.py`, `cast.py`, `drop.py`, `value_map.py`, `aggregate.py`)**:
   - `path_utils.py`: Single-lookup `_MISSING` sentinel in `get_path()`/`set_path()`/`delete_path()`/`rename_path()` (1 dict hash instead of 2) plus pre-split `get_path_tokens()`.
   - `project.py`: Precompiled flat `(out, src)` tuple plan at `__init__` avoiding per-field `_resolve_rule` + `get_path` dispatch.
   - `deduplicate.py`: Single-pass `set` membership check for `keep="first"` and direct key lookup (no tuple allocation) for single-field keys.
   - `template.py`: Pre-split template literals and field keys at `__init__` eliminating per-record regex execution.
   - `aggregate.py`: Replaced value-list materialization (`defaultdict(list)` + post-pass comprehensions) with streaming $O(1)$-memory accumulators per group.
   - `rename.py`, `cast.py`, `drop.py`, `value_map.py`: Direct dict fast paths when no dotted paths are configured.
3. **Stateful PM Transform & Timestamp Hot Paths (`tram/transforms/timestamp_normalize.py`, `counter_delta.py`, `window_aggregate.py`)**:
   - `timestamp_normalize.py`: Precompiled `_NUMERIC_RE`, ISO-8601 fast path skipping regex on standard `YYYY-...` strings, direct formatter binding, and `_parse_timestamp_epoch()` avoiding `datetime.fromtimestamp(...).timestamp()` round-trips on numeric timestamps.
   - `counter_delta.py`: Hoisted per-record identity prefix across fields, precomputed field specs (`base_field`, `delta_key`, `rate_key`, `is_flat`), eliminated per-field `_snmp_widths` empty-dict allocation and `rsplit(".")`, and bypassed `set_path` on flat fields.
   - `window_aggregate.py`: Hoisted `time.time()` wall-clock skew check per batch, guarded `_finalize_due_windows()` with an inline heap peek (skipping function calls and metric imports on non-due records), added single-field `group_by` fast path, and inlined hot accumulators (`sum`/`avg`/`min`/`max`/`count`).
4. **Serializer & File-Sink I/O (`tram/serializers/csv_serializer.py`, `ndjson_serializer.py`, `xml_serializer.py`, `protobuf_serializer.py`, `tram/connectors/file_sink_common.py`)**:
   - `file_sink_common.py`: $O(1)$ CSV header stripping via `data.find(b"\n")` instead of splitting and re-joining every row in `prepare_payload_for_append()`.
   - `csv_serializer.py`: Direct `csv.reader`/`csv.writer` fast paths eliminating `DictReader`/`DictWriter` pure-Python per-row overhead.
   - `protobuf_serializer.py`: Cached compiled `_module` and `_msg_class` on the serializer instance (avoiding per-batch `.proto` directory glob + SHA-256 hashing).
   - `ndjson_serializer.py` & `xml_serializer.py`: Inline dict fast path and eliminated redundant `list(element)` allocations.
5. **Cloud & TSDB Sink Client Pooling (`tram/connectors/{s3,gcs,azure_blob,influxdb}/sink.py`)**: Added thread-safe lazy client caching, configurable timeouts (`connect_timeout`/`read_timeout` for S3, `timeout_ms` for InfluxDB), and explicit `close()` lifecycle methods so multi-chunk runs reuse HTTP/TLS connection pools instead of re-initializing SDK clients on every `write()`.

### Measured Improvement (`v1.9.1 → v1.9.2`, Same Container, Python 3.13.18)

#### End-to-End Pipelines (50,000 CDRs, 1 warmup + median of 3 reps)

| Pipeline | `v1.9.1` rec/s | `v1.9.2` rec/s | `v1.9.2` median | Speedup | Primary Driver |
|---|---:|---:|---:|---:|---|
| `t5_chain` | 75,586 | **130,719** | 0.383 s | **1.73× (+72.9%)** | Compiled `add_field` + `project` + `filter` + `rename` + `timestamp_normalize` |
| `t4_counter_delta_window` | 88,826 | **141,044** | 0.354 s | **1.59× (+58.8%)** | Hoisted identity/time/heap-peek in `counter_delta` + `window_aggregate` + `_parse_timestamp_epoch` |
| `t1_project_filter` | 143,431 | **218,055** | 0.229 s | **1.52× (+52.0%)** | Compiled `ProjectTransform` + AST fast-path `FilterRowsTransform` |
| `t3_deduplicate` | 156,152 | **234,302** | 0.213 s | **1.50× (+50.0%)** | Single-pass single-key `set` dedup (no tuple alloc) |
| `s2_local_local_csv` | 102,606 | **122,609** | 0.408 s | **1.19× (+19.5%)** | Direct `csv.reader`/`csv.writer` + $O(1)$ CSV header strip |
| `fsweep_json` | 179,921 | **185,117** | 0.270 s | **1.03× (+2.9%)** | Baseline JSON pass-through (already `orjson`-bound) |

#### Transform Microbenchmarks (10,000 CDRs)

| Transform | `v1.9.1` rec/s | `v1.9.2` rec/s | `v1.9.2` µs/rec | Speedup | Why It Worked |
|---|---:|---:|---:|---:|---|
| `filter` | 578,077 | **4,815,409** | 0.208 | **8.33× (+733.0%)** | Compiled safe AST (`ast.Expr`) directly to Python closures; bypassed `simpleeval` |
| `deduplicate` | 2,065,434 | **7,404,511** | 0.135 | **3.58× (+258.5%)** | Single-pass `set` comprehension on single key; zero tuple allocation |
| `add_field` | 264,812 | **949,112** | 1.054 | **3.58× (+258.4%)** | Compiled safe AST closures; eliminated per-record `names` merge dict + `simpleeval` |
| `project` | 1,100,340 | **2,754,509** | 0.363 | **2.50× (+150.3%)** | Precompiled flat `(out, src)` dict comprehension; eliminated `_resolve_rule` + `get_path` |
| `template` | 431,125 | **890,523** | 1.123 | **2.07× (+106.6%)** | Pre-split literal/key segments at `__init__`; zero per-record regex execution |
| `rename` | 935,628 | **1,785,108** | 0.560 | **1.91× (+90.8%)** | Flat-key direct dict move bypassing `rename_path` |
| `drop` | 1,667,468 | **3,052,820** | 0.328 | **1.83× (+83.1%)** | Flat-key direct `dict.pop` bypassing `delete_path` |
| `cast` | 872,270 | **1,582,388** | 0.632 | **1.81× (+81.4%)** | Pre-bound caster callables + flat-key direct lookup |
| `counter_delta` | 180,293 | **312,043** | 3.205 | **1.73× (+73.1%)** | Hoisted identity prefix, precomputed field specs, flat dict writes, `_parse_timestamp_epoch` |
| `window_aggregate` | 122,988 | **205,519** | 4.866 | **1.67× (+67.1%)** | Hoisted `time.time()`, inline due-heap guard, single-key group fast path, inlined accumulators |
| `value_map` | 2,011,293 | **2,769,449** | 0.361 | **1.38× (+37.7%)** | Flat-key single lookup avoiding `str()` when already `str` |
| `timestamp_normalize` | 271,455 | **371,324** | 2.693 | **1.37× (+36.8%)** | ISO fast path skipping regex + pre-bound formatter callable |
| `aggregate` | 437,222 | **537,845** | 1.859 | **1.23× (+23.0%)** | Streaming $O(1)$ accumulators replacing per-group value list materialization |

## `v1.9.1` — Security, Data-Loss Hardening & `CounterDelta` O(1) TTL Eviction

### What Changed
1. **`CounterDeltaTransform` lazy min-heap TTL eviction (`#112`, PR #114)**: Replaced the full-state $O(N)$ dict scan on every record in `_evict_state_locked()` with a lazy min-heap (`self._ttl_heap: list[tuple[float, str]]`) with periodic compaction (`len(heap) > max(len(state) * 2, 1024)`) and heap rebuild on `set_state()`.
2. **Wave A Security & Reliability Hardening (PR #115)**:
   - Strict MIB module-name validation + resolved-path confinement (`tram/core/mib_compiler.py`, `tram/api/routers/mibs.py`).
   - Snappy varint uncompressed-length pre-check + post-decompress cap (32 MiB default) in `PrometheusRWSource`.
   - Worker asset sync path confinement + atomic temp-file writes (`tram/agent/assets.py`), Schema Registry proxy traversal guard + `follow_redirects=False` (`tram/api/routers/schemas.py`), and AI provider `_path_allowed` normalization + redirect disabling (`tram/api/routers/ai.py`).
   - `BoundedBridgeQueue` single-oversized-payload deadlock fix + `stop_event` support (`tram/connectors/bridge.py`).
   - Atomic POSIX `replace()` / `write_bytes()` in `LocalRollingBackend`, deferred `finalize()` in `GcsSource` and `AzureBlobSource` with async copy-status polling.
   - Helm `worker-statefulset.yaml` `terminationGracePeriodSeconds: 45` moved into `spec.template.spec` and TLS-aware `TRAM_MANAGER_URL`.
3. **Versioned Benchmark Harness**: Added `scripts/perf/microbench/bench_e2e.py` (canonical 50k-record E2E suite) and `scripts/perf/microbench/compare_versions.py` (Markdown version-over-version delta generator).

### Measured Improvement (`CounterDelta` with `state_ttl_seconds=3600`)
Measured on 10,000 records (1,000 series × 2 fields, `max_keys=5000`, `output="both"`, Python 3.13.18):

| Mode | `v1.9.0` (`eafdc9c`) | `v1.9.1` (`ca6f364`) | Speedup |
|---|---:|---:|---:|
| `state_ttl_seconds=None` | 73.3 ms (136,512 rec/s) | 78.5 ms (127,436 rec/s) | ~0.93× |
| `state_ttl_seconds=3600` | 1,389.1 ms (7,199 rec/s) | **85.6 ms (116,804 rec/s)** | **16.2× faster** |

### Why It Worked
Previously, enabling `state_ttl_seconds` scanned every active key in `self._state` on *every incoming record* (`for k, e in self._state.items()`), turning steady-state ingestion into $O(N \cdot K)$ quadratic work as series cardinality $K$ grew. Pushing `(timestamp, identity)` onto a lazy min-heap reduces expiration checks to $O(1)$ amortized (peeking only the oldest timestamp at `heap[0]`), skipping stale entries lazily when keys are refreshed and compacting only when stale entries exceed `max(2 * len(state), 1024)`.

## `v1.9.0` — `orjson` Fast Path, Copy-on-Write Cloning & Pipelined Sinks (`1.8.3 → 1.9.0`)

Measured on `ghcr.io/tosumitdhaka/trishul-ram:1.8.3` vs `:1.9.0` pinned to `2 vCPU / 2 GB` (50,000 CDRs, 1 warmup + median of 3 reps):

| E2E Pipeline (50k CDRs) | `v1.8.3` rec/s | `v1.9.0` rec/s | Speedup | Primary Driver |
|---|---:|---:|---:|---|
| `fsweep_json` | 176,151 | **322,287** | **1.83× (+83.0%)** | `orjson` C-extension parse/serialize (JSON serialize **8.21×**, 4.0M rec/s) |
| `t3_deduplicate` | 151,567 | **282,361** | **1.86× (+86.3%)** | `orjson` I/O + lean dict membership check |
| `t1_project_filter` | 144,286 | **183,149** | **1.27× (+26.9%)** | `orjson` I/O; remaining bottleneck is `ProjectTransform` + `simpleeval` (addressed in `v1.9.2`) |
| `t5_chain` | 92,722 | **105,677** | **1.14× (+14.0%)** | `orjson` I/O; 5-stage transform chain dominated by per-stage copies & `simpleeval` (addressed in `v1.9.2`) |
| `t4_counter_delta_window` | 99,670 | **103,481** | **1.04× (+3.8%)** | Copy-on-write cloning + pre-bound Prometheus counters offset thread-safe `RLock` & Counter64 accuracy |
