# TRAM Performance Engineering & Release Log

Version-by-version record of **what changed**, **how much throughput/latency improved**, and **why it worked** — maintained alongside the raw JSON snapshots in `scripts/perf/microbench/results/v<version>/` as a reproducible engineering record and technical blog reference.

## `v1.9.1` — Security, Data-Loss Hardening & `CounterDelta` O(1) TTL Eviction

### What Changed
1. **`CounterDeltaTransform` lazy min-heap TTL eviction (`#112`, PR #114)**: Replaced the full-state $O(N)$ dict scan on every record in `_evict_state_locked()` with a lazy min-heap (`self._ttl_heap: list[tuple[float, str]]`) with periodic compaction (`len(heap) > max(len(state) * 2, 1024)`) and heap rebuild on `set_state()`.
2. **Wave A Security & Reliability Hardening**:
   - Strict MIB module-name validation + resolved-path confinement (`tram/core/mib_compiler.py`, `tram/api/routers/mibs.py`).
   - Snappy varint uncompressed-length pre-check + post-decompress cap (32 MiB default) in `PrometheusRWSource`.
   - Worker asset sync path confinement + atomic temp-file writes (`tram/agent/assets.py`), Schema Registry proxy traversal guard + `follow_redirects=False` (`tram/api/routers/schemas.py`), and AI provider `_path_allowed` normalization + redirect disabling (`tram/api/routers/ai.py`).
   - `BoundedBridgeQueue` single-oversized-payload deadlock fix + `stop_event` support (`tram/connectors/bridge.py`).
   - Stream interval-flusher exception propagation + contributor failure completion (`tram/pipeline/executor.py`).
   - Atomic POSIX `replace()` / `write_bytes()` in `LocalRollingBackend`, deferred `finalize()` in `GcsSource` and `AzureBlobSource` with async copy-status polling.
   - Helm `worker-statefulset.yaml` `terminationGracePeriodSeconds: 45` moved into `spec.template.spec` and TLS-aware `TRAM_MANAGER_URL`.
3. **Automated WSL Benchmark CI**: Added `.github/workflows/benchmark.yml` (opt-in via `run-bench` label, `[bench]` commit flag, or `workflow_dispatch`), `scripts/perf/microbench/bench_e2e.py`, and `compare_versions.py`.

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
| `t1_project_filter` | 144,286 | **183,149** | **1.27× (+26.9%)** | `orjson` I/O; remaining bottleneck is `ProjectTransform` + `simpleeval` (targeted in `v1.9.2`) |
| `t5_chain` | 92,722 | **105,677** | **1.14× (+14.0%)** | `orjson` I/O; 5-stage transform chain dominated by per-stage copies & `simpleeval` (targeted in `v1.9.2`) |
| `t4_counter_delta_window` | 99,670 | **103,481** | **1.04× (+3.8%)** | Copy-on-write cloning + pre-bound Prometheus counters offset thread-safe `RLock` & Counter64 accuracy |
