# TRAM Performance Benchmarks — `v1.9.0` (`1.8.3 → 1.9.0` Container A/B + Microbench)

Latest release: `trishul-ram` **v1.9.0** (`95c01a3`). All microbench artifacts live under `scripts/perf/microbench/results/` with per-version snapshots (`v1.5.1/`, `v1.8.3/`, `v1.9.0/`).

## `v1.9.0` Container A/B (`1.8.3` vs `1.9.0`, `2 vCPU / 2 GB`)

Measured using the official published container images (`ghcr.io/tosumitdhaka/trishul-ram:1.8.3` vs `:1.9.0`) pinned to `--cpus=2 --memory=2g` on the same host (Intel Core Ultra 9 275HX, Python 3.13.18):

- **End-to-end pipelines**: 50,000 deterministic canonical CDR records (`scripts/perf/generators/gen_corpus.py --seed 42 --n 50000`), executed in-process via `PipelineExecutor().batch_run()` against the repo templates in `scripts/perf/templates/` (1 warmup + median of 3 timed reps).
- **Microbenchmarks**: `bench_serializers.py` and `bench_transforms.py` (`n=10,000`, 1,000-record warmup, median of 5 reps; 3 reps for 10k→100k scaling).

### End-to-End Pipelines (50,000 CDRs, `2 vCPU / 2 GB` container)

| Pipeline (`scripts/perf/templates/`) | In → Out | `1.8.3` median | `1.8.3` rec/s | `1.9.0` median | `1.9.0` rec/s | Delta |
|---|---:|---:|---:|---:|---:|---:|
| `fsweep_json.yaml` (JSON → JSON) | 50k → 50k | 0.284 s | 176,151 | **0.155 s** | **322,287** | **1.83× (+83.0%)** |
| `t3_deduplicate.yaml` (JSON → dedup → JSON) | 50k → 50k | 0.330 s | 151,567 | **0.177 s** | **282,361** | **1.86× (+86.3%)** |
| `t1_project_filter.yaml` (JSON → filter+project → JSON) | 50k → 39.8k | 0.347 s | 144,286 | **0.273 s** | **183,149** | **1.27× (+26.9%)** |
| `fsweep_ndjson.yaml` (NDJSON → NDJSON) | 50k → 50k | 0.415 s | 120,353 | **0.330 s** | **151,501** | **1.26× (+25.9%)** |
| `t5_chain.yaml` (5 transforms: rename→cast→add→filter→project) | 50k → 50k | 0.539 s | 92,722 | **0.473 s** | **105,677** | **1.14× (+14.0%)** |
| `t4_counter_delta_window.yaml` (stateful delta + 60s window) | 50k → 9 | 0.502 s | 99,670 | **0.483 s** | **103,481** | **+3.8%** |
| `s2_local_local_csv.yaml` (CSV → CSV) | 50k → 50k | 0.348 s | 143,828 | 0.358 s | 139,594 | -2.9% (flat) |

### Serializer Microbench (`1.8.3` → `1.9.0`, `2 vCPU / 2 GB` container, `n=10,000`)

| Serializer | `1.8.3` parse rec/s | `1.9.0` parse rec/s | Parse Δ | `1.8.3` ser rec/s | `1.9.0` ser rec/s | `1.9.0` ser MB/s | Ser Δ |
|---|---:|---:|---:|---:|---:|---:|---:|
| `json` | 572,353 | **645,985** | **1.13×** | 488,018 | **4,005,574** | **1,862.9** | **8.21×** |
| `ndjson` | 333,852 | **676,599** | **2.03×** | 294,792 | **1,405,170** | **653.5** | **4.77×** |
| `csv` | 344,909 | **383,504** | **1.11×** | 464,366 | 457,049 | 103.2 | -1.6% |
| `xml` | 53,001 | **58,778** | **1.11×** | 68,941 | 71,471 | 52.0 | +3.7% |
| `text` | 2,812,201 | 2,832,947 | +0.7% | 11,261,692 | 11,269,714 | 5,241.4 | +0.1% |
| `pm_xml` | 140,578 | 144,685 | +2.9% | 147,567 | **167,602** | 39.3 | **+13.6%** |
| `bytes` | 1,542,319 | 1,574,500 | +2.1% | 2,092,285 | 2,164,960 | 1,004.8 | +3.5% |
| `asn1` | 72,325 | 71,849 | -0.7% | n/a (decode-only) | n/a | — | — |

### Notable Transform Deltas & Stateful Scaling (`1.8.3` → `1.9.0`, `2 vCPU / 2 GB` container)

- **`enrich`**: `1,542,659` → **`2,002,644 rec/s`** (**+29.8%**)
- **`explode`**: `301,692` → **`327,577 rec/s`** (**+8.6%**)
- **`window_aggregate`**: `186,368` → **`186,645 rec/s`** (flat `+0.1%`, zero regression despite typed group keys + watermark skew guard)
- **`counter_delta`**: `331,019` → `288,202 rec/s` (`-12.9%`, `+0.45 µs/rec` for thread-safe `RLock` + Counter64 wraparound + LRU guard)
- **`template`**: `1,143,170` → `585,881 rec/s` (`-48.7%`, `+0.83 µs/rec` for replacing unsafe `str.format` with SSTI-safe key lookup)

**Stateful per-record cost scaling (`v1.9.0`, `10k → 50k → 100k`, where `1.00×` = ideal linear $O(N)$ scaling):**

| Transform | 10k µs/rec | 50k µs/rec | 100k µs/rec | 10k→100k per-record cost growth |
|---|---:|---:|---:|---:|
| `aggregate` | 1.270 | 1.148 | 1.170 | **0.92×** (flat/linear) |
| `window_aggregate` | 5.511 | 5.695 | 5.786 | **1.05×** (near-linear) |
| `counter_delta` | 3.589 | 3.756 | 3.847 | **1.07×** (near-linear) |
| `deduplicate` | 0.313 | 0.401 | 0.481 | **1.54×** (dict growth / cache pressure) |

`window_aggregate` group-cardinality probe (`n=10k`, 3 reps): `10` groups `2.73 µs/rec` → `100` groups `3.35 µs/rec` → `500` groups `6.12 µs/rec` → `1,000` groups `8.72 µs/rec` → `5,000` groups `8.74 µs/rec` (`3.20×` cost growth across 500× more groups).

> **Known follow-up**: `CounterDeltaTransform` with `state_ttl_seconds` enabled is tracked in [Issue #112](https://github.com/tosumitdhaka/trishul-ram-python/issues/112) for `v1.9.1`.

---

## Historical Baseline — Phase 1c (`v1.5.1 @ 326d9dd`, Ultra 7 155H, Python 3.12.3)

Repo: `trishul-ram` v1.5.1 @ 326d9dd. Archived verbatim under `scripts/perf/microbench/results/v1.5.1/`.

## Methodology

- Canonical telecom CDR corpus: flat, 20 fields, ~488–528 B as JSON, deterministic
  (seeded); documented variants (nested / cast / hex / explode / melt / select /
  dedup / counter-polls) constructed only where a plugin's input shape demands it.
- `time.perf_counter_ns`, warmup on 1,000 records, **median of 5 reps** (3 reps for
  scaling runs), single process, one thread.
- n = 10,000 records per rep; stateful transforms get a fresh instance per timed
  rep (only `apply()` is timed) so state accumulates over the batch exactly as in
  one pipeline run.
- CPU: Intel(R) Core(TM) Ultra 7 155H (host WSL2, 12 logical CPUs visible).
  **Numbers are comparative, not absolute.**
- Interpreter: repo `.venv` (Python 3.12.x).

## Serializer results (n=10,000, median of 5)

| serializer | parse rec/s | parse µs/rec | parse MB/s | ser rec/s | ser µs/rec | ser MB/s | B/rec |
|---|---:|---:|---:|---:|---:|---:|---:|
| text    | 1,933,958 | 0.52 | 899.5 | 4,899,826 | 0.20 | 2,278.8 | 488 |
| bytes   | 1,004,395 | 1.00 | 466.2 | 1,053,258 | 0.95 | 488.9 | 487 |
| json    | 388,017 | 2.58 | 195.3 | 465,961 | 2.15 | 234.5 | 528 |
| csv     | 282,126 | 3.55 | 63.7 | 355,145 | 2.82 | 80.2 | 237 |
| ndjson  | 235,510 | 4.25 | 109.5 | 272,420 | 3.67 | 136.8 | 488 |
| pm_xml  | 97,255 | 10.28 | 16.8 | 119,351 | 8.38 | 28.0 | 181 |
| asn1    | 50,557 | 19.78 | 11.9 | n/a (decode-only by design) | | | 248 |
| xml     | 37,780 | 26.47 | 27.5 | 53,162 | 18.81 | 38.7 | 763 |

Payload construction (honest inputs, see `bench_serializers.py` docstring):
json/ndjson/csv/xml use the serializer's own output over the canonical corpus;
text = one compact-JSON CDR per line (lines opaque); bytes = 10,000 × ~500 B
payloads (envelope semantics — one record per payload, records/s = payloads/s);
pm_xml = constructed 3GPP TS 32.432 measData (10 measInfo × 1,000 measValue ×
6 Nokia-style counters); asn1 = concatenated BER `CdrRecord` TLVs
(`data/cdr.asn`, `split_records: true`), encode side intentionally unsupported.

## Transform cost ranking (n=10,000, µs per INPUT record)

| # | transform | µs/rec | rec/s | out recs | note |
|---|---|---:|---:|---:|---|
| 1 | window_aggregate | 56.6 | 17.7k | 4,591 | 500 cell groups, 900 s windows |
| 2 | add_field | 30.8 | 32.5k | 10,000 | 2 simpleeval expressions |
| 3 | explode | 22.7 | 44.1k | 20,000 | 2 components → deepcopy×2 |
| 4 | timestamp_normalize | 20.5 | 48.7k | 10,000 | 2 ISO fields |
| 5 | filter | 16.6 | 60.2k | 2,018 | simpleeval condition |
| 6 | counter_delta | 15.2 | 65.9k | 10,000 | 2 counter fields, 500 series |
| 7 | select_from_list | 11.6 | 86.1k | 10,000 | |
| 8 | json_flatten | 11.1 | 90.3k | 10,000 | nested → flat |
| 9 | hex_decode | 10.8 | 93.0k | 10,000 | 2 packed-IPv4 fields |
| 10 | unnest | 7.8 | 127.8k | 10,000 | |
| 11 | cast | 7.5 | 132.5k | 10,000 | 3 fields |
| 12 | rename | 7.4 | 134.9k | 10,000 | 3 fields |
| 13 | coalesce_fields | 7.4 | 135.8k | 10,000 | |
| 14 | jmespath | 7.2 | 138.5k | 10,000 | 4 expressions |
| 15 | drop | 7.1 | 141.0k | 10,000 | 4 fields |
| 16 | value_map | 7.0 | 142.1k | 10,000 | |
| 17 | melt | 2.1 | 468.7k | 30,000 | 3 metrics/record |
| 18 | mask | 1.8 | 554.7k | 10,000 | 3× sha256 |
| 19 | aggregate | 1.7 | 579.3k | 2,450 | 4 ops, 2,450 groups |
| 20 | template | 1.1 | 876.1k | 10,000 | 2 templates |
| 21 | regex_extract | 1.0 | 1,010k | 10,000 | msisdn split |
| 22 | project | 0.9 | 1,098k | 10,000 | 6 fields |
| 23 | validate | 0.9 | 1,130k | 10,000 | 4 rule fields |
| 24 | enrich | 0.8 | 1,196k | 10,000 | dict join |
| 25 | deduplicate | 0.4 | 2,418k | 9,001 | 10% dupes |
| 26 | limit | ~0.0 | n/a | 100 | batch slice |

## Stateful scaling (10k → 50k → 100k records)

| transform | 10k µs/rec | 50k | 100k | growth 100k/10k |
|---|---:|---:|---:|---:|
| deduplicate | 0.538 | 0.562 | 0.627 | **1.17×** |
| aggregate | 1.853 | 1.803 | 1.758 | 0.95× |
| window_aggregate | 60.5 | 58.8 | 56.2 | 0.93× |
| counter_delta | 15.6 | 15.4 | 16.1 | 1.03× |

No super-linear growth **in n** at fixed group cardinality. But:

**window_aggregate group-cardinality probe** (n=10k, group_by = cell_id with
K distinct cells):

| groups | µs/record |
|---:|---:|
| 10 | 12.4 |
| 100 | 26.9 |
| 500 | 71.5 |
| 1000 | 99.0 |
| 5000 | 102.7 |

Per-record cost scales ~linearly with group count (10→1000 groups: 8× cost).
Root cause: `apply()` calls `_finalize_due_windows()` after **every record**
(`tram/transforms/window_aggregate.py:297`), which iterates *all* groups ×
open windows (`window_aggregate.py:251-269`). Total work is O(n × groups) —
a quadratic cliff for high-cardinality group_by (e.g. per-subscriber windows).
With bounded group cardinality (500 cells) the per-record cost is flat in n
because windows finalize and are evicted.

## Top-5 cost centers

1. **window_aggregate (56.6 µs/rec)** — the per-record finalize scan over all
   groups (above). Dominates every other transform by 2-4×; worst at scale with
   high-cardinality group_by.
2. **add_field (30.8 µs/rec)** — constructs a fresh
   `simpleeval.EvalWithCompoundTypes` (+ names dict merge) **per field per
   record** (`tram/transforms/add_field.py:87-91`). Interpreter setup, not the
   expression itself.
3. **explode (22.7 µs/rec)** — `copy.deepcopy(record)` per emitted element
   (`tram/transforms/explode.py:36`); fan-out multiplies it.
4. **timestamp_normalize (20.5 µs/rec)** — tries a 7-format `strptime` chain
   per field before falling back to `fromisoformat`
   (`tram/transforms/timestamp_normalize.py:59-83`), plus `astimezone` +
   `strftime` per field.
5. **filter (16.6 µs/rec)** — same per-record `simpleeval` evaluator
   construction as add_field (`tram/transforms/filter_rows.py:42`).

## Findings & observations

- **The deepcopy-per-record pattern is the structural floor**: 10 of 26
  transforms (rename, cast, value_map, coalesce_fields, drop, unnest, explode,
  json_flatten, select_from_list, counter_delta) all deepcopy each record, and
  they all cluster at 7-11 µs/record — that is essentially the cost of
  `copy.deepcopy` of a 20-field flat dict. A cheaper copy strategy (or
  documented in-place mutation) would cut the mid-tier transforms by ~2-3×.
- **counter_delta (15.2 µs/rec)**: state is O(series) — 1,000 entries here,
  constant across 10k-100k (1.03× growth). Cost is dominated by the per-record
  `copy.deepcopy` (`tram/transforms/counter_delta.py:221`), not state math.
- **aggregate materializes samples, not accumulators**: every value is appended
  to a per-group list (`tram/transforms/aggregate.py:82-84`), so batch memory
  is O(n × ops). Per-record time stayed flat (bounded 2,450 groups) but the
  allocation profile is heavy; window_aggregate's running-accumulator design is
  the better pattern.
- **deduplicate** shows mild super-linear growth (1.17× 10k→100k): the `seen`
  dict grows to ~90% of n with tuple keys — hash-table growth + cache misses,
  plus O(n) memory. Linear-ish, documented as expected.
- **mask is cheap (1.8 µs/rec for 3 sha256 fields)** — short-input hashing is
  not a bottleneck.
- **Serializers**: text (line split, 0.52 µs/rec) and bytes (base64 envelope)
  are near-free; json ~2.6 µs/rec is the structured baseline; XML is the
  slowest parse (26.5 µs/rec, defusedxml) and serialize (18.8 µs/rec, lxml
  pretty-print); asn1 BER decode (19.8 µs/rec) and pm_xml (10.3 µs/rec) sit in
  the middle. XML's payload is also ~50% larger than JSON.
- **pm_xml serialize caveat**: emits one `measInfo` per record and drops the
  `measType` p-index mapping — output shape diverges from input; parse-side is
  the realistic direction.

## Skipped serializers (deps missing from venv — nothing pip-installed)

| serializer | missing dependency |
|---|---|
| avro | fastavro (`tram[avro]`) |
| msgpack | msgpack (`tram[msgpack_ser]`) |
| parquet | pyarrow (`tram[parquet]`) |
| protobuf | protobuf + grpcio-tools (`tram[protobuf_ser]`) |

asn1 was benched (asn1tools present) but **serialize is unsupported by design**
(decode-only serializer).

## Where the results live

Versioned per-release snapshots for historical comparison:

- `scripts/perf/microbench/results/v1.5.1/{serializers.json,transforms.json}` — Phase 1c baseline (Ultra 7 155H, Python 3.12.3)
- `scripts/perf/microbench/results/v1.8.3/container_2vcpu_2gb.json` — Published `1.8.3` container microbench + E2E (`2 vCPU / 2 GB`, Ultra 9 275HX, Python 3.13.18)
- `scripts/perf/microbench/results/v1.9.0/{serializers.json,transforms.json,container_2vcpu_2gb.json}` — `v1.9.0` host microbench + published `1.9.0` container microbench & E2E
- `scripts/perf/microbench/results/{serializers.json,transforms.json}` — Latest release (`v1.9.0`)
- `scripts/perf/microbench/results/summary.md` (this file)

Reproduce: `.venv/bin/python scripts/perf/microbench/bench_serializers.py` and
`.venv/bin/python scripts/perf/microbench/bench_transforms.py` (run from the
repo root).
