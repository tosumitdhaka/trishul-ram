# What changed in the performance candidate

[Draft integration #146](https://github.com/tosumitdhaka/trishul-ram/pull/146) contains twelve product changes and one evidence-harness change. This is a measurement of the **combined code**, not a release or a promise about live throughput. For behavior changes, see the [operator notes](next-release-performance-operator-notes.md); for what did not land, see the [audit disposition](next-release-performance-backlog.md).

## Combined result against stable runtime

Baseline: [audited main `d245811f`](https://github.com/tosumitdhaka/trishul-ram/commit/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce), runtime-identical to [v1.14.1](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.14.1).
Candidate: [PR head `dda456a2`](https://github.com/tosumitdhaka/trishul-ram/commit/dda456a238894e23bb0c3a1d641468cb22b30143), checked as synthetic merge `dc2fc0cb5d912802c854f529580ad11924205b10`, **tree `5780399dc4fa0fb9dc9a655258ed1a5c41bd24e7`**. [Hosted paired run](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52972090269); [ordinary CI: 8/8](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52972090245). Five independent reviews of this exact code covered correctness, failure/recovery, performance, CI/packaging, and integration; these are not formal GitHub approvals from five accounts.

- **47 profiles, 752 fresh-process receipts.** Each side had one warmup and seven measured runs per profile. All 376 candidate results passed their consumer oracle. All 328 baseline results on the 41 valid profiles matched the candidate's observables. The remaining 48 had one of six predeclared, exact baseline-only defect witnesses: two nullable, one header, one blocked abort, and two invalid offset sizes. No speed ratios for those six.
- **270 mandatory tests** across the 95 harness and 175 focused product tests; no skips, failures or errors. Separate ordinary CI is not included in that count.
- Ratios below are the **median of seven paired baseline/candidate entry-point times**. Parentheses show median absolute deviation (MAD) of those seven ratios. Above 1 is faster; the quotient of the two displayed medians need not equal the paired result. Absolute times are median milliseconds per **entire timed invocation**, not per row, request or individual config load. C01 shows the 32,768-row profile; C04 shows invalid-zero. For the second profile in each example, see the complete table below.

| Lane | Workload and hard result (baseline → candidate) | Baseline → candidate ms | Paired ratio (MAD) |
|---|---|---:|---:|
| [C01 · nullable equality / #148](https://github.com/tosumitdhaka/trishul-ram/pull/148) | Ordered rows: 205 → 410 of 1,024 and 6,554 → 13,108 of 32,768; baseline omitted both-null matches. Schema/types/order and sink digest checked. | 84.565 → 86.033 | — (unequal work) |
| [C02 · sharded CSV / #149](https://github.com/tosumitdhaka/trishul-ram/pull/149) | Consumer CSV 2,840 → 2,852 B: the missing 12-byte header is present. Both reported 120 in/30 out; counters alone missed the defect. | 620.209 → 621.382 | — (unequal work) |
| [C03 · abort / #150](https://github.com/tosumitdhaka/trishul-ram/pull/150) | Cooperative stop calls 0 → 1; forced fixture watchdog → no watchdog; original sink failure and prior delivery receipt retained. Not steady-state throughput. | 1,037.111 → 36.431 | — (unequal work) |
| [C04 · offset pagination / #153](https://github.com/tosumitdhaka/trishul-ram/pull/153) | Invalid offset sizes (0 and −3): baseline made two mock requests before the fixture stopped it; candidate rejected before any request (2 → 0). Valid 131 rows/2 calls and 4,103 rows/17 calls preserved. | 1.171 → 0.021 | — (unequal work) |
| [C05 · narrow retention / #159](https://github.com/tosumitdhaka/trishul-ram/pull/159) | 64 × 1 MiB, two native workers, slowed staged sink. Sampled peak parent PSS 186,065 → 117,840 KiB; observed family 258,693 → 184,989 KiB. | 1,141.521 → 1,133.453 | 1.005× (0.007) |
| [P06 · file tracking / #154](https://github.com/tosumitdhaka/trishul-ram/pull/154) | Two real in-process HTTP check/mark pairs, 500 files each, disk SQLite. SELECTs 1,000 → 2, INSERT executions 1,000 → 2, commits 1,000 → 2. Rows/keys and historical timestamps verified. | 166.003 → 20.288 | 8.260× (0.091) |
| [P07 · raw protobuf / #151](https://github.com/tosumitdhaka/trishul-ram/pull/151) | 16,384 validated raw protobuf frames, byte-identical output; separate batch-run traced Python peak 11,061,785 → 2,144,894 B; whole-runner peak RSS 85,044 → 75,612 KiB. | 45.292 → 38.302 | 1.179× (0.012) |
| [P08 · CSV preflight / #156](https://github.com/tosumitdhaka/trishul-ram/pull/156) | 9.76 MB CSV, 24,576 typed rows; CSV-read traced Python peak 19,514,035 → 6,293,939 B. Padded header-only 1,050,660 → 66,800 B. | 96.143 → 88.121 | 1.081× (0.009) |
| [P09 · staged manifest / #152](https://github.com/tosumitdhaka/trishul-ram/pull/152) | 4,400 target-registration attempts, 4,000 recording-backend publication calls, preserved order. Index/list container bytes 33,048 → 371,544. Registration kernel only, not disk delivery. | 192.737 → 0.894 | 215.478× (1.387) |
| [P10 · NDJSON arrays / #155](https://github.com/tosumitdhaka/trishul-ram/pull/155) | Single 60,000-row NDJSON array line → same 1,875 chunks of 32, same digest; object, short-line and actual normal pipeline controls separate. | 202.377 → 16.124 | 12.440× (0.082) |
| [P11 · drop / #157](https://github.com/tosumitdhaka/trishul-ram/pull/157) | 32,768 records through actual drop pipeline; identical sink records/digest. Narrowed sampling guard protects early hits, sparse fields, late or scattered misses. | 221.768 → 62.760 | 3.512× (0.048) |
| [P12 · config loader / #158](https://github.com/tosumitdhaka/trishul-ram/pull/158) | Three eligible 100-transform config loads per timed invocation. Exact model/raw YAML or error checked. Only 1 of 33 shipped examples eligible; no startup or record-throughput claim. | 43.022 → 10.761 | 4.014× (0.002) |

### Interpreting the results

- **Most of the gain is specific to work avoided.** The file tracker did 500 → 1 database operations of each measured kind per 500-file request pair. It did not make an arbitrary pipeline 8× faster. P10 improved oversized array lines, not the normal 2,048-row pipeline. For P12, three eligible loads took 43.022 → 10.761 ms in aggregate. First-load time, including loader/module imports but not interpreter startup, was 165.513 → 166.249 ms. Advanced and invalid YAML take the compatibility path.
- **P09 is a time/memory trade.** The list/index containers cost 33,048 → 371,544 B; this is neither total retained heap nor RSS. The real small four-part staged write measured **2.775 → 3.047 ms, paired 0.933× (MAD 0.111)**, with 4/7 candidate times more than 5% slower. The [original child run](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52961737987) measured 1.076× (MAD 0.066), the [refreshed child](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52967273054) 0.976× (MAD 0.029), each with 1/7 more than 5% slower. Different exact baselines, not 21 independent pairs from one experiment. Keep the adverse run; monitor on the same small-part fixture rather than claiming zero regressions or rerunning for a pass. The 256-file staged workflow was 127.148 → 123.063 ms, paired 1.003×: **no demonstrated disk-throughput gain**.
- **Memory metrics measure different things.** P07/P08 Python tracing excludes native allocations and comes from a separate measurement, not an RSS delta. Linux whole-runner peak RSS includes interpreter and harness, not children. C05 samples concurrent proportional set size (PSS) of the runner and observed family; both real forkserver workers were observed at first write and at sampled peak. Sampling is not a theoretical peak or bound. Earlier release of completed references is not bounded admission, a byte cap, a fix for arbitrary result expansion, or closure of [#139](https://github.com/tosumitdhaka/trishul-ram/issues/139).
- **Read receipts, not just durations.** The sharded CSV test verifies the resulting bytes and file visibility; both sides reported the same row counts despite the broken header. The abort profile measures a cooperative source against a synthetic watchdog: no arbitrary-source termination or throughput promise. File tracking checks durable keys/original timestamps in SQLite. P07 checks raw frame bytes, P08 checks typed Parquet rows, P09 checks publication order, and P10/P11 check actual output digests. P12 checks the exact parsed model and original config text or error. Scope and fixtures are in the [case adapters](../../scripts/perf/candidate/).
- These are synthetic, hosted Linux x86-64 measurements, **not** production, deployed, arm64, PostgreSQL, real broker/device, fleet, or human acceptance. No version bump, tag, release or deployment is evidenced here. Gains cannot be added across overlapping paths. Ordinary cases not marked as failures are observations, not blanket proof of equivalence for untested workloads.

## What each child contributed

Below each child is compared with **its own then-current integration base**. That is how to attribute the change. The combined table above instead uses one immutable main baseline, so figures can differ. Both retain the original raw observations.

| Child | Workload and hard result (baseline → candidate) | Child baseline → candidate ms | Child paired ratio (MAD) |
|---|---|---:|---:|
| [H1–H3 / #147](https://github.com/tosumitdhaka/trishul-ram/pull/147) | 95 mandatory tests; four ordinary/large CSV/JSON profiles, 64 comparison receipts and 64 A/A receipts. Same-tree A/A ratio range 1.000–1.006 (rounded). Six negative oracle controls: corruption, drop, duplication, stale output, failed and skipped work. | Not a product optimization | No speed claim |
| [C01 · nullable equality / #148](https://github.com/tosumitdhaka/trishul-ram/pull/148) | Ordered rows: 205 → 410 of 1,024 and 6,554 → 13,108 of 32,768; baseline omitted both-null matches. Schema/types/order and sink digest checked. | 85.452 → 87.367 | — (unequal work) |
| [C02 · sharded CSV / #149](https://github.com/tosumitdhaka/trishul-ram/pull/149) | Consumer CSV 2,840 → 2,852 B: the missing 12-byte header is present. Both reported 120 in/30 out; counters alone missed the defect. | 940.357 → 940.499 | — (unequal work) |
| [C03 · abort / #150](https://github.com/tosumitdhaka/trishul-ram/pull/150) | Cooperative stop calls 0 → 1; forced fixture watchdog → no watchdog; original sink failure and prior delivery receipt retained. Not steady-state throughput. | 1,054.218 → 53.660 | — (unequal work) |
| [C04 · offset pagination / #153](https://github.com/tosumitdhaka/trishul-ram/pull/153) | Invalid offset sizes (0 and −3): baseline made two mock requests before the fixture stopped it; candidate rejected before any request (2 → 0). Valid 131 rows/2 calls and 4,103 rows/17 calls preserved. | 1.020 → 0.022 | — (unequal work) |
| [C05 · narrow retention / #159](https://github.com/tosumitdhaka/trishul-ram/pull/159) | 64 × 1 MiB, two native workers, slowed staged sink. Sampled peak parent PSS 186,934 → 117,996 KiB; observed family 259,061 → 187,718 KiB. | 1,151.281 → 1,141.250 | 1.009× (0.005) |
| [P06 · file tracking / #154](https://github.com/tosumitdhaka/trishul-ram/pull/154) | Two real in-process HTTP check/mark pairs, 500 files each, disk SQLite. SELECTs 1,000 → 2, INSERT executions 1,000 → 2, commits 1,000 → 2. Rows/keys and historical timestamps verified. | 206.349 → 22.785 | 8.980× (0.678) |
| [P07 · raw protobuf / #151](https://github.com/tosumitdhaka/trishul-ram/pull/151) | 16,384 validated raw protobuf frames, byte-identical output; separate batch-run traced Python peak 11,061,785 → 2,144,902 B; whole-runner peak RSS 84,796 → 75,820 KiB. | 55.855 → 45.921 | 1.226× (0.018) |
| [P08 · CSV preflight / #156](https://github.com/tosumitdhaka/trishul-ram/pull/156) | 9.76 MB CSV, 24,576 typed rows; CSV-read traced Python peak 19,514,035 → 6,293,887 B. Padded header-only 1,050,660 → 66,800 B. | 98.263 → 90.086 | 1.092× (0.020) |
| [P09 · staged manifest / #152](https://github.com/tosumitdhaka/trishul-ram/pull/152) | 4,400 target-registration attempts, 4,000 recording-backend publication calls, preserved order. Index/list container bytes 33,048 → 371,544. Registration kernel only, not disk delivery. | 216.118 → 1.402 | 153.504× (1.466) |
| [P10 · NDJSON arrays / #155](https://github.com/tosumitdhaka/trishul-ram/pull/155) | Single 60,000-row NDJSON array line → same 1,875 chunks of 32, same digest; object, short-line and actual normal pipeline controls separate. | 125.493 → 20.343 | 6.184× (0.041) |
| [P11 · drop / #157](https://github.com/tosumitdhaka/trishul-ram/pull/157) | 32,768 records through actual drop pipeline; identical sink records/digest. Narrowed sampling guard protects early hits, sparse fields, late or scattered misses. | 238.818 → 79.378 | 3.013× (0.044) |
| [P12 · config loader / #158](https://github.com/tosumitdhaka/trishul-ram/pull/158) | Three eligible 100-transform config loads per timed invocation. Exact model/raw YAML or error checked. Only 1 of 33 shipped examples eligible; no startup or record-throughput claim. | 42.729 → 10.680 | 4.010× (0.022) |

## Every combined profile, including controls

Each row contains seven timed runs per side. Absolute columns show median (MAD) in milliseconds. Dashes in the ratio column mean the baseline did **different or incorrect useful work**, not missing data. For raw observations and memory/call counters use the matching artifact below.

| Case / profile | Baseline ms (MAD) | Candidate ms (MAD) | Paired ratio (MAD) |
|---|---:|---:|---:|
| `pipeline-csv / ordinary` | 30.402 (0.324) | 30.571 (0.078) | 0.994× (0.005) |
| `pipeline-csv / large` | 32.684 (0.191) | 32.762 (0.049) | 0.998× (0.006) |
| `pipeline-json / ordinary` | 34.853 (0.196) | 35.172 (0.122) | 0.991× (0.009) |
| `pipeline-json / large` | 35.967 (0.162) | 36.338 (0.264) | 0.993× (0.006) |
| `c01 / nullable-small` | 81.919 (5.086) | 80.619 (1.582) | — (unequal work) |
| `c01 / nullable-large` | 84.565 (1.220) | 86.033 (0.890) | — (unequal work) |
| `c01 / nonnull-small` | 79.482 (0.827) | 78.749 (0.672) | 1.007× (0.007) |
| `c01 / nonnull-large` | 87.580 (0.670) | 87.318 (0.544) | 1.009× (0.009) |
| `c02 / header` | 620.209 (1.285) | 621.382 (1.646) | — (unequal work) |
| `c02 / control` | 622.232 (1.670) | 622.518 (1.166) | 0.999× (0.005) |
| `c03-writer-abort / blocked` | 1,037.111 (0.296) | 36.431 (0.182) | — (unequal work) |
| `c03-writer-abort / ordinary` | 41.050 (0.206) | 40.961 (0.113) | 1.003× (0.011) |
| `c03-writer-abort / large` | 78.444 (2.146) | 79.091 (2.676) | 0.985× (0.028) |
| `c04-rest-offset / ordinary` | 1.130 (0.020) | 1.120 (0.044) | 0.995× (0.039) |
| `c04-rest-offset / large` | 5.388 (0.014) | 5.368 (0.020) | 0.997× (0.009) |
| `c04-rest-offset / invalid-zero` | 1.171 (0.019) | 0.021 (0.001) | — (unequal work) |
| `c04-rest-offset / invalid-negative` | 1.072 (0.015) | 0.020 (0.001) | — (unequal work) |
| `c05 / ordinary` | 448.293 (2.956) | 447.655 (4.356) | 0.995× (0.016) |
| `c05 / retained` | 1,141.521 (1.315) | 1,133.453 (3.808) | 1.005× (0.007) |
| `p06 / single` | 53.681 (1.756) | 50.832 (1.508) | 1.026× (0.035) |
| `p06 / ten` | 39.008 (0.874) | 28.755 (1.405) | 1.360× (0.097) |
| `p06 / large` | 166.003 (0.559) | 20.288 (0.279) | 8.260× (0.091) |
| `p07 / ordinary` | 28.441 (0.219) | 28.171 (0.080) | 1.002× (0.007) |
| `p07 / large` | 45.292 (0.238) | 38.302 (0.221) | 1.179× (0.012) |
| `p08 / ordinary` | 72.330 (0.390) | 72.133 (0.438) | 1.006× (0.008) |
| `p08 / large` | 96.143 (0.659) | 88.121 (1.206) | 1.081× (0.009) |
| `p08 / padded-header-only` | 72.335 (0.098) | 71.139 (0.270) | 1.018× (0.003) |
| `p09 / registration` | 192.737 (0.301) | 0.894 (0.004) | 215.478× (1.387) |
| `p09 / ordinary` | 2.775 (0.203) | 3.047 (0.085) | 0.933× (0.111) |
| `p09 / many-parts` | 127.148 (3.952) | 123.063 (1.711) | 1.003× (0.015) |
| `p10-ndjson / array` | 202.377 (0.987) | 16.124 (0.030) | 12.440× (0.082) |
| `p10-ndjson / object` | 3.778 (0.017) | 3.791 (0.021) | 0.995× (0.007) |
| `p10-ndjson / small-lines` | 6.635 (0.009) | 6.617 (0.030) | 1.003× (0.004) |
| `p10-ndjson / pipeline` | 36.864 (0.164) | 36.449 (0.204) | 1.009× (0.009) |
| `p11-drop / ordinary` | 45.148 (0.400) | 45.566 (0.539) | 0.997× (0.013) |
| `p11-drop / large` | 221.768 (1.690) | 62.760 (0.198) | 3.512× (0.048) |
| `p11-drop / early-hits` | 44.840 (0.120) | 45.140 (0.226) | 0.993× (0.006) |
| `p11-drop / nested` | 55.801 (0.190) | 55.951 (0.119) | 0.999× (0.004) |
| `p11-drop / first12` | 57.297 (0.243) | 57.728 (0.134) | 0.998× (0.011) |
| `p11-drop / random-1pct-miss` | 56.210 (0.234) | 55.974 (0.472) | 0.994× (0.010) |
| `p11-drop / sparse-missing-fields` | 51.625 (0.370) | 51.912 (0.199) | 0.991× (0.004) |
| `p12-loader / first-load` | 165.513 (0.461) | 166.249 (0.152) | 1.001× (0.003) |
| `p12-loader / small` | 19.764 (0.116) | 8.864 (0.108) | 2.250× (0.027) |
| `p12-loader / typical` | 20.992 (0.084) | 7.829 (0.075) | 2.668× (0.021) |
| `p12-loader / large` | 43.022 (0.062) | 10.761 (0.059) | 4.014× (0.002) |
| `p12-loader / advanced` | 20.793 (0.055) | 20.976 (0.076) | 0.993× (0.005) |
| `p12-loader / invalid` | 13.659 (0.032) | 14.050 (0.070) | 0.977× (0.006) |

## Evidence index and reproduction

All SHA-256 values below are hashes of the **original ZIP bytes**, not of extracted JSON. Every archive's `context.json` contains the full PR head, event base, measurement baseline, synthetic merge commit and tree. `comparison.json` holds the raw pairs, import provenance, stable observables, process-only and case-specific metrics; the XMLs and `dependencies.json` identify the exercised tests and installed packages. Artifact links require GitHub access and have a 14-day retention window. The evidence index and digests survive that window; maintainers have a separate archive-retention handoff.

| PR | Exact benchmark run | Baseline commit → candidate tree (prefixes) | Mandatory tests / receipts | Original ZIP and SHA-256 |
|---|---|---|---:|---|
| [#147](https://github.com/tosumitdhaka/trishul-ram/pull/147) | [run 52958686117](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52958686117) | `bafe38d3ec06` → `44ca9432db7d` | 95 / 64 + 64 A/A | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52958686117/artifacts/18327796361) · `916d59ef030c51722c56fa1c06f448998a79dda3402158fcec25214a6b64ff25` |
| [#148](https://github.com/tosumitdhaka/trishul-ram/pull/148) | [run 52959970465](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52959970465) | `2acd485cd6b4` → `d7861512c6c8` | 120 / 128 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52959970465/artifacts/18327354768) · `f941f84624ccbc5e981ff6289e5e470ad9a14039f7e9fc1cf9253e9727d4e828` |
| [#149](https://github.com/tosumitdhaka/trishul-ram/pull/149) | [run 52962168398](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52962168398) | `c7c023688064` → `df7e14ec6085` | 115 / 96 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52962168398/artifacts/18327419856) · `cc37d1c7c5eb1e44ffe621bc543177c362c55840b06c4b116392ffbd03e132bd` |
| [#150](https://github.com/tosumitdhaka/trishul-ram/pull/150) | [run 52961122017](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52961122017) | `e00f7dc27a93` → `a54b8962eed1` | 99 / 112 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52961122017/artifacts/18328506166) · `2d272f72acc6d6d88846a2022c046a0396d90763295069b40ab5df2bc9086780` |
| [#153](https://github.com/tosumitdhaka/trishul-ram/pull/153) | [run 52963116929](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52963116929) | `2ef9d3e1bd61` → `2dbe268ea55f` | 109 / 128 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52963116929/artifacts/18329800537) · `b0bbf315365f663884f63283201749387d14245d6f389b0224fc971a93a8808d` |
| [#159](https://github.com/tosumitdhaka/trishul-ram/pull/159) | [run 52968278756](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52968278756) | `5204e46f5ab4` → `5621265878a1` | 107 / 96 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52968278756/artifacts/18330876892) · `cd05280856aa3e472020eb5a0d5020fa7eda41c9419f0d9b377bccd7da8bbc3b` |
| [#154](https://github.com/tosumitdhaka/trishul-ram/pull/154) | [run 52964023721](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52964023721) | `bb0d37424c1d` → `4620b59dcee8` | 107 / 112 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52964023721/artifacts/18329321784) · `2e690779240f553204f01e1ffa81da30afb94aad574488d5ca545e8ff9619708` |
| [#151](https://github.com/tosumitdhaka/trishul-ram/pull/151) | [run 52964840214](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52964840214) | `3aaf5127d947` → `8246ec6c7508` | 104 / 96 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52964840214/artifacts/18329813310) · `78a3462455744df6b1bcf4c2b8d4081138853670452a7f6664f4d67f30a6261b` |
| [#156](https://github.com/tosumitdhaka/trishul-ram/pull/156) | [run 52966285287](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52966285287) | `aed6fb90cd94` → `c1a1e4b5f031` | 113 / 112 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52966285287/artifacts/18331000312) · `8b8562476e4ab9bc9fc458f3b9be6bc5111eec3965e06026cfec2daa8d18d64f` |
| [#152](https://github.com/tosumitdhaka/trishul-ram/pull/152) | [run 52967273054](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52967273054) | `2504a475bf85` → `42b4f6486691` | 98 / 112 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52967273054/artifacts/18329209718) · `a8c837cd8a693c9298850a090142d2927d275e9cfcbc6e9672ac2fbfc0e9000b` |
| [#155](https://github.com/tosumitdhaka/trishul-ram/pull/155) | [run 52969250331](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52969250331) | `d30ee97ed393` → `882c009be99d` | 117 / 128 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52969250331/artifacts/18331872622) · `83a64aae265b8cc78d455835887247915dde0589bb1877a3589589cbda78a275` |
| [#157](https://github.com/tosumitdhaka/trishul-ram/pull/157) | [run 52970232882](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52970232882) | `92880044733b` → `0911907a686d` | 107 / 176 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52970232882/artifacts/18330794089) · `01ea82dae55b3f606c6a2effbbfa56df96c1263e5f2c8942ebeb4bd919f10db6` |
| [#158](https://github.com/tosumitdhaka/trishul-ram/pull/158) | [run 52971443387](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52971443387) | `8f5ee4d758e2` → `5780399dc4fa` | 119 / 160 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52971443387/artifacts/18333001751) · `fa80459860451f8da94f4be1c577abb625e07438c94b28bca526216b15c307ca` |
| [#146](https://github.com/tosumitdhaka/trishul-ram/pull/146) | [run 52972090269](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52972090269) | `d245811f754d` → `5780399dc4fa` | 270 / 752 | [ZIP](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52972090269/artifacts/18333840800) · `94faffbbce81a2872dbb20206404bafe8e58f9074807185cc94dfa1811ab64d7` |

The [candidate harness runbook](../../scripts/perf/README.md#candidate-pr-comparisons-no-cluster) gives a local command. Hosted configuration here: Ubuntu 24.04 Linux x86-64, 4 reported CPUs, CPython 3.13.18, seed 42, fixed locale/time zone/hash seed, single-thread BLAS/OMP. Warmups warm filesystem caches, not an interpreter. Each fresh process imports the explicitly chosen product tree; both sides use the same harness and dependency environment. Alternating baseline/candidate order mitigates time drift; it does not remove shared-runner noise. Required work and output must pass on every trial. Use the original run and a new identity-labelled comparison for future tuning; never replace an adverse observation with a favorable rerun.
