# Audit disposition and next-work queue

[PR #146](https://github.com/tosumitdhaka/trishul-ram/pull/146) addresses a selected part of the performance audit. **All 96 lanes and 158 original recommendation bullets are accounted for; not all were implemented.** This document indexes each recommendation and its remaining acceptance criteria, not 158 incident reports or 158 additive speedups. See [measured results](next-release-performance-results.md), the [candidate plan](next-release-performance-plan.md), and [operator notes](next-release-performance-operator-notes.md).

## Start here

1. **Protect consumer data and receipts before optimizing.** The default Local same-second name collision (G05), uncertain delivery outcomes (G08) and process-sharding contract (G02) have concrete consequences. Add consumer-visible regression fixtures and settle behavior before changing names, retry, checkpointing, or output timing. Triage G03–G10 in the affected component; not all apply to every deployment.
2. **Then reduce duplicated work where the unit is countable.** Prioritize E01/E02 (executor), E07 (coordination), E09 (file workload), E11/E12 (bridge/receipt-safe delivery) after the linked correctness gates. E04/E05/E08/E10/E13 need bounded memory/control-plane fixtures. Optional codec/device E06/E14/E15 require appropriate dependencies and isolated test facilities. Leave workload-specific E16 changes behind ordinary/adverse profile gates.
3. **Do not merge the two rejected designs into a future speed patch.** Full [#139](https://github.com/tosumitdhaka/trishul-ram/issues/139) remains open: an enumeration that fails late or chooses a mixed-source fallback must not have already written or acknowledged earlier records. [#159](https://github.com/tosumitdhaka/trishul-ram/pull/159) released completed references and measured lower sampled memory, not admission or unknown-expanded-result bounds. P13 sort has no child PR or runtime change: two prototypes preserved the checked output but failed their controls. The first lowered measured allocation ~29% while presorted input slowed 36.7% (7/7 pairs); the second slowed presorted 16.36% (16/21 pairs), uniform 18.84% (19/21), and ascending 7.33%. Preserve current sort semantics pending a separate descending-null policy decision.
4. **Watch P09's small staged write before further index work.** The combined four-part run's median paired ratio was 0.933×; earlier child runs were 0.976× and 1.076×. The registration win is not disk throughput; the index also costs memory. Keep all three observations and test representative part counts and storage before expanding it.

### Two separate pre-existing issues found while implementing

- **Default REST → Local naming (G05):** five rows across three REST pages in the same second reported success for all five, but the consumer found only the final page (one row). C04's invalid-size guard does not change names for valid pages. At the [default Local filename and overwrite settings](https://github.com/tosumitdhaka/trishul-ram/blob/dda456a238894e23bb0c3a1d641468cb22b30143/tram/models/pipeline.py#L1061-L1065) and [Local file writer](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/file_sink_common.py#L1028-L1055), specify distinct default part identity without changing explicitly requested overwrite or no-overwrite behavior. Freeze the clock; verify visible files, all five IDs in order, actual receipts, retry/restart, and behavior when a later page fails. Do not infer survivors from `records_out`.
- **All-filtered sources (G02):** on an input with no surviving output, serial execution committed/finalized/committed without a source ACK, while the sharded path committed, acknowledged FILTERED, finalized, then committed. This existed before C02; the CSV header fix did not introduce or adjudicate it. Choose the intended source-consumption contract, then assert ACK count, reason, order, visibility and restart for serial and native workers. Distinguish a fully filtered file from a file whose first shard alone is empty.

## Guard families: what must be proved

| ID / priority | Decision or remaining guard | Acceptance |
|---|---|---|
| G01 / candidate safeguards | C01–C04 correctness and P06/P07 output/receipt safeguards are integrated. Keep these release-candidate regressions when modifying the adjacent paths. | Actual nullable comparison, first-survivor header/quoted and mixed input, cooperative writer failure with no discarded accepted delivery, zero invalid offset I/O, tracker failure isolation, all raw frames before a write. See [evidence](next-release-performance-results.md). |
| G02 / P1 gate before #139 | **Full #139 deferred**: all enumeration before output is observable. Early output/ACK conflicts with late enumeration failure, mixed-byte/unsupported fallback, source group lifecycle/restart/checkpoint behavior. Also immutable local descriptors and C02 pre-existing all-filtered ACK policy difference. | Trusted bounded preflight snapshot/spool or verified capability; mixed/late failing enumeration must produce no earlier write/ACK as baseline, same-length path replacement cannot alter worker bytes; bounded input+result/unknown expansion, slow sink, skew, source mutation, exact ordered manifest/ACK/finalization; measure native Linux workers 1/2/quota-N parent+child memory/first staged and durable output. Narrow completed-reference work landed in #159 and is not #139 closure. Decide all-filtered ACK contract explicitly, differential native serial/sharded test before behavior change. |
| G03 / P1 | Exact worker placement identity w1/w10, lease fencing, unknown dispatch acceptance before reconciliation/concurrency. | Scoped stats updates 11/100/1000 slots, opaque adopted IDs, reordered/stale/late callbacks, persisted restore and worker-10 not duplicated into slot 1; Compare-and-set/fence under promotion/lease loss; no duplicate launch or destructive stale action after failed status. Synthetic worker mocks then disposable actual HA/cluster tests. |
| G04 / P1 | RBAC/scope history correctness before paging/dashboard optimizations. | Reproduce 12k runs with 5 older authorized; exact fnmatchcase auth before pagination; list/count/export parity sparse and ties/offset/queued overlap. Unauthorized patterns and SQL metacharacters never broaden; queue/live/history/filter authorization retained. |
| G05 / P1 | File/object identity, nonpositive Redis list count, late inventory/move, paginated REST→Local overwrite. Same naming problem across Azure/GCS/S3 and pre-existing Local finding; decide intentional fixed overwrite vs default distinct parts. Preserve existing explicit overwrite/overwrite=false caller contract. | Freeze clock; 5 row/3 page REST→default Local pipeline must demonstrate actual surviving consumer data vs reported counters; 4+ same-second objects and repeated explicit names; distinct default targets once policy agreed, explicit replace/nooverwrite behavior unchanged, restart/partial publication and collision safety. Zero/negative Redis count vs legitimate list actions; no premature delete of whole key when returning prefix; empty/missing/large types. Late listing failure yields zero delivery where baseline expects none, move-within-prefix cannot re-read destination or mark failed files. |
| G06 / correctness prerequisite | Connector lifecycle/bounds/configuration: ES scroll cancellation/client cleanup & rotating IDs; CORBA configured timeout/partial init; Influx query close and native timestamp encoding; WS producer clean disconnect; Local close and retained append handles; Influx SDK WritePrecision; MQTT callback heartbeat/stop; SNMP trap event loop stall; staged cleanup ownership & syslog oversized framing policy. | Force actual relevant connector errors using contract-faithful local fixtures, then optional real SDK/broker/device in **authorized disposable** test only. Normal/exception/early-close and full queue drain, stop-before-connect/subscribe, no stale ACK, original exception preservation. Precision NS/US/MS/S and actual SDK keyword/body verified, malformed zero writes. Append reopen/order/fdatasync/close-without-publish under fd limit, crash/restore owner scope, no foreign temp deletion. Timing does not substitute for actual bounded resource/complete receipt. |
| G07 / P1 | Kafka auto-commit unbounded offset/tombstone frontier. | 20% tombstones, 1k–100k auto commit offsets, no extra manual commits, bounded retained bookkeeping and payload order; manual gap/rebalance/retry/offset/ACK unchanged. Real authorized disposable broker before claiming operational throughput. |
| G08 / P1 | Delivery ambiguous outcome and partial receipts across SQL, NATS, MQTT/WS, OpenSearch, and all potentially accepted sends (AMQP/Kafka/Redis/cloud/HTTP/file). A timeout is not evidence of non-delivery. | Inject failure before send, accepted+lost reply/flush/commit, incomplete per-item reply, partially accepted prefix/group, timeout/unresolved coroutine and reconnect. SQL warmed SQLite one committed row then lost commit receipt: no false success+second copy; real supported dialect rollback/default/missing/null and idempotency limits. NATS/WS accepted then lost confirm: one visible frame/message; unknown explicitly surfaced when cannot safely know; MQTT QoS0/1/2 stale reused connection. OpenSearch count/shape/status and item acceptance exact, one-of-500 reply cannot succeed. S3 drain in-flight before abort, no partial complete; preserve honest existing receipt tiers and no invented exactly-once/peer ACK. |
| G09 / P1/compatibility | Serializer contract group: ordinary protobuf entry-module cache sibling schema risk; CSV eager/chunk bare CR discrepancy (not #138); JSON fallback NaN/datetime; malformed tail before output across XML/ASN.1/Avro/MessagePack/Parquet/JSON/Text and ES/OpenSearch bounded decode; Parquet projection unread corrupt page; Confluent ID/evolution contract; sort NULL spec discrepancy. | Both protobuf entry orders in same schema dir, resolver+codec actual schema/unknown fields; old-red/new-green or independently defined compatibility if currently ambiguous; verify actual raw vs ordinary codec separation. CSV bare CR eager/chunk, multiline/quotes, UTF8/BOM/key order, error precedence. Malformed valid-prefix + bad tail must not emit earlier records if baseline rejects whole input, preserve XXE hardening, corrupt unread parquet page behavior, complete schema global type inference. Confluent schema ID unknown/evolved verify existing support, no unearned claim. Sort current descending null LAST vs doc FIRST, explicit maintainer policy/doc correction with ties/mixed types; no semantic change hidden in speed patch. |
| G10 / P1 | Window aggregate escaped/typed composite key: two distinct tuples containing U+001F merge into one count=2. | Typed strings/numbers/missing/null, delimiter in every field and multiple fields, two distinct windows actual apply/close; versioned unambiguous key model and backward compatibility plan for persisted JSON, mixed workers, restore/roll-forward/rollback; ensure no silent migration combining prior state, same ordering/flush, DST/timezone. |

## Optimization families: proposed order, not scheduled work

| ID / suggested tranche | Remaining action and measurement |
|---|---|
| E01 / 1 | Pure-transform sparse-error fallback, actual repeated-call audit 1→12,003 calls, verify DLQ/order/failed row classification; stateful/custom not replayed. |
| E02 / 1 | Executor fanout immutable serialization reuse + capped per-run sibling pool. Measure 1/2/4 sinks and 200 tiny chunks; receipt barrier, same writes and bytes, cap sharing, stateful/per-sink differences. Avoid adding overlapping ratios. |
| E03 / 3 | Two flat partition paths grouping kernel only (measure real CLI); partition shape/default/missing semantics. |
| E04 / 1–2 | Quiet timer/ClickHouse pending timer and byte queue instrumentation/budget; bind metric labels only on profile. Preserve wake/backpressure, bounds, error and flush. |
| E05 / 2 | Native sharding memory/dispatch after G02; design safe bounded snapshots/spooling. Reference retention only was addressed in #159. Real 1/2/N processes, no early writes and ACK, include parent+child PSS/RSS. Reuse per-worker cache, tune threshold only with measurements. |
| E06 / 2–3 | Serializer memory bounds and fast paths after G09, actual codec/extras and complete malformed-tail oracle; preserve one-item/chunk contract, explicit memory-vs-CPU trade-off. Parquet projection separate from serializer memory and C01. |
| E07 / 1 | Worker snapshot/boot/reconciliation convergence, then durable outbox drain, verified asset revisions, indexed scores, bounded sends/K8s owned-field no-op patch; G03 first. Synthetic 8-worker RPC reductions then actual authorized local HA/lease failures; measure tail/storage/API requests and data integrity. |
| E08 / 1–2 | SQL persistence active-history/unique migration/startup last-run; RBAC first G04; database-side dashboard metrics and bounded logs/live health. Validate exact timestamps/parameters/SQLite+PG schema interop, auth, concurrency and cold migration; no stale health. |
| E09 / 1–2 | File I/O P06 file-tracker batching and P09 manifest pair index landed; remaining source enumeration/stability/path filtering/directory prep/stat/handles/stale cleanup separated G05/G06. Preserve full listing/snapshot, symlink/permission, no movement before success, fsync→rename→dir fsync; measure 1k/100k files, real disk and permitted disposable SFTP etc where necessary. |
| E10 / 2 | P12 narrow safe YAML loader landed. Preserve existing generation-scoped registry schema caches; remaining conditional auth-private ETags/version UI endpoint and serialized catalogue/cache/discovery, invalidate late registrations; cold startup only. |
| E11 / 1–2 | Common bridge stop/wakeup and bounded listener/accept/register lifecycle, separate MQTT callback heartbeat and WS producer clean finish, AMQP queue drain, webhook/prom waiters; G06 before speed. Slow/full/empty queues, lost wake/stop/fairness; live broker/device not assumed. |
| E12 / 1–3 | Sink/broker receipt-aware batched writes/SQL plain inserts/window ACK/flush/retries/multipart and AMQP settlement only after G08. SQL promising 10k-row SQLite mapping prototype; actual dialects separately. Throughput/tail/futures/memory, no early success/replay unknown. |
| E13 / 2 | Connector bounded decode/encode/query/body lifetime while preserving one-item/payload/response semantics and malformed-tail gate. Source SQL/Influx/ClickHouse, Elasticsearch, Prom remote write, REST page count, VES, ES/OpenSearch, Redis, webhook; default chunking not silently changed. |
| E14 / 3 | Optional protocol mapping/cache: CORBA fixed IDL plan, gNMI timestamp, SNMP map/OID caches. G06 + real supported optional deps and authorized synthetic device fixtures first. |
| E15 / 2 ongoing | Extend H oracle/workload modules as new changes enter: optional codecs including native MessagePack and skip behavior, RSS/tail, frozen clocks and failure-based survivor count. Same-seed mixed/adverse/control and actual entry points. No harness claim for unrun cases. |
| E16 / 3–4 | Transform and PM JSON kernels, group by shared evaluator lifetime/path/copies, sparse/dense or workload-specific guard (including add_field/filter, cast/counter/value_map, JSON flatten, PM JSON, mask, etc.). P11 large exact-string membership landed; P13 sort deferred after actual control regressions. D3 only after representative profiling, no default blanket cache; N preserve rejected flatten/regex/limit defaults, window memoization unique timestamps regress. Validate exact row identities/errors/state and actual pipeline. |

## Recommendation register

The register preserves discovery order: 10 core paths; 24 sources, 20 sinks, 13 serializers and 29 transforms. Each recommendation has a unique **A-number** derived from the discovery ledger. Source locations refer to the immutable [audited main](https://github.com/tosumitdhaka/trishul-ram/tree/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce), not current line offsets. Registration links locate each built-in. Audit priority denotes scheduling/guard urgency, not incident severity.

**Delivered** means the scoped recommendation is implemented in the draft candidate, not shipped. **Partial** lists what was implemented and what remains. **Deferred** names the evidence or design required: D1 correctness/compatibility, D2 prioritized conditional optimization, D3 lower-priority/profile-dependent. **No change** preserves existing behavior or rejects a blanket change. A single original bullet can have mixed sub-decisions; its leading disposition is the overall decision, and the text specifies the boundaries. Shared work inside another lane does not close a connector-specific recommendation. Acceptance under each heading describes the future or regression guard (including gaps noted at discovery), not a claim that every case has run.

## Core (10)

### Core 01 row executor · P1/P2

- **A0059 · Deferred.** D2 E01: bounded sparse bad-row fallback for proven-pure transforms only; no stateful/custom replay. executor.py:2254–2292.
- **A0060 · Deferred.** D2 E02: immutable identical serialization cache within chunk; retain per-sink conditions, serialization overrides, receipt/order isolation. executor.py:2379–2386,2437,2481–2525,2632–2668.
- **A0061 · Deferred.** D2 E03: direct two-flat-key partition grouping; preserve nested/subclass/default fallback. executor.py:279–287,513–556.

**Acceptance:** 0/1/1%/dense malformed rows incl DLQ parity; 1/2/4 sinks size/Unicode CPU/RSS; partition 1/2/3 paths ×4/128/10k groups true CLI local writes. Tests test_v110_wave1_perf.py:166–211, test_executor_perf_hotpaths.py:315–369,458–509; test_routing.py:166–232. No end-to-end candidate speedup.

### Core 02 stream/pipelined I/O · P1/P2

- **A0069 · Delivered.** [C03 / #150](https://github.com/tosumitdhaka/trishul-ram/pull/150): cooperative writer failure signals stop and wakes internal waits. Preserve prior full-queue end-of-input delivery; no guarantee for arbitrary uncooperative sources.
- **A0070 · Deferred.** D2 E02: capped per-run fanout pool, full sibling receipt/failure barrier (not C03); byte_passthrough.py:270–283, pipelined_io.py:155–174, executor.py:3328–3338.
- **A0071 · Deferred.** D2 E04: zero-interval no timer; positive interval condition/deadline, threshold/broker/drain. executor.py:4127–4152.
- **A0072 · Deferred.** D2 E04: instrument queue bytes/high water, bounded admission opt-in/oversized alone; not covered by C03 or C05. pipelined_io.py:98–111.

**Acceptance:** Full-Q EOF + blocked-reader writer-failure, FIFO/stateful/ack/finalize parity, wide/narrow NDJSON slow writer; throughput, p95/p99 latency and RSS. No live-broker or production throughput claim.

### Core 03 process sharding · P1/P2

- **A0080 · Delivered.** [C02 / #149](https://github.com/tosumitdhaka/trishul-ram/pull/149): first surviving ordered CSV header, logical record boundaries, and common output schema, with conservative captured fallback. The pre-existing all-filtered ACK difference is a separate G02 decision.
- **A0081 · Partial.** [C05 / #159](https://github.com/tosumitdhaka/trishul-ram/pull/159) releases already-completed references without changing planned enumeration. D1 G02 / D2 E05: full #139 bounded input and expanded results remains open; require trustworthy snapshot/spool, cancellation semantics and no earlier write or ACK on a late failure or mixed-source fallback.
- **A0082 · Deferred.** D1 G02: immutable descriptor/content identity including same-length replacement before worker reopen; no unchecked descriptor fast path; local/source.py:110–121, process_sharding.py:177–182,694–710.
- **A0083 · Deferred.** D3 E05: initargs/config cache cost, measured serial bypass threshold and cold/warm pools after actual Linux 1/2/N parity; existing per-worker cache preserved. process_sharding.py:59–121,583–588,717–721.

**Acceptance:** For full #139 use real 1/2/quota-N workers, 4KiB–4MiB ×100/1000 files, skew/slow sink; ≥5 interleaved trials first staged/write+commit, parent/child PSS/RSS, admitted bytes, throughput, exactly-once parity. #138 correctness; #139 bounded dispatch.

### Core 04 columnar and passthrough fast paths · P2

- **A0091 · Delivered.** [P07 / #151](https://github.com/tosumitdhaka/trishul-ram/pull/151): validate/count every raw fixed-length-framed protobuf message; reuse the original immutable payload, preserving unknown fields and malformed-tail atomicity. Ordinary protobuf serializer is separate.
- **A0092 · Delivered.** [P08 / #156](https://github.com/tosumitdhaka/trishul-ram/pull/156): avoid unnecessary whole-input slices in CSV whitespace/header-only preflight, including BOM and fallback parity.
- **A0093 · Deferred.** D1 G09 / D2 E06: narrow Parquet column projection only after corrupt-unread-page and error parity. [C01 / #148](https://github.com/tosumitdhaka/trishul-ram/pull/148) fixes the separate Arrow #137 null-equality gate, not projection pushdown.

**Acceptance:** Exact raw output + invalid frame/tail, schema, all-or-nothing; CSV whitespace/dialect/quoted fallback; narrow/all projections and corrupt page equivalence. Kernel timings not product speed.

### Core 05 scheduler/controller/manager/K8s · P1/P2

- **A0101 · Deferred.** D1 G03: exact worker slot identity/fence, w1 vs w10 repro, legacy opaque IDs/late/reordered updates (controller.py:4376–4411,5269–5301,5324–5335; worker_pool.py:1083–1115).
- **A0102 · Deferred.** D2 E07: shared bounded status snapshot across boot+reconciler with fresh recheck of negative/uncertain and lease renewal, controller.py:689–710,718–758,776–805,474–486,523–555,578–598; worker_pool.py:772–806,845–868.
- **A0103 · Deferred.** D2 E07: skip K8s patches only normalized unchanged owned fields; pod/Svc/endpoints ownership/drift/404/RBAC/429. k8s_service_manager.py:103–142,331–353,394–414; controller.py:5164–5195.
- **A0104 · Deferred.** D2 E08: bulk last-run timestamp/status for startup; deterministic ties, timezone/misfire. manager.py:109–139; controller.py:445–461,724–736,3037–3063.

**Acceptance:** Exact slot persistence and lease CAS; cold/failover 100/1k/10k configs SQLite/PG, slow/unreachable synthetic workers/ownership races, K8s API call counts management p95. No cluster/HA/PG measured end-to-end.

### Core 06 persistence and state store · P1/P2

- **A0112 · Partial.** [P06 / #154](https://github.com/tosumitdhaka/trishul-ram/pull/154) batches the manager HTTP check/mark paths by identity with leader/auth/cap/error semantics and insert-if-absent failure isolation. Standalone and connector-specific batching remain separate E09 work; PostgreSQL was not measured.
- **A0113 · Deferred.** D2 E08: clear active histories only via partial active index/predicate, preserve transaction/unique, legacy anomalies/PG race. db.py:1241–1261,1278–1301.
- **A0114 · Deferred.** D2 E08: avoid repeated legacy duplicate scans only after prove schema unique constraint/migration marker; drift recovery/missing/winner parity. db.py:624–646,688–699,1017–1019.

**Acceptance:** Existing db perf/API tests; fresh/duplicate/mixed caps/leader/DB failure/crash after finalize-before-mark; 100k cold restart/duplicates/constraint drift, concurrent PG writers, WAL/locks/p95 save. P06 measured local disk SQLite; separately validate concurrent PostgreSQL writers and operational latency.

### Core 07 manager-worker transport/reconciliation/journal · P2

- **A0122 · Deferred.** D2 E07: same shared boot/reconcile snapshot as core05, not separate claimed gain; revalidate uncertain/destructive and lease. reconciler.py:493–556,561–571,worker_pool.py:772–813,835–867.
- **A0123 · Deferred.** D2 E07: drain capped successful outbox batch without forced 1s idle; bounded fairness, pending/durable, backoff/idempotency. server.py:107–108,1215–1256,1283–1309.
- **A0124 · Deferred.** D2 E07: material content revisions/conditional manifests and trusted singleflight; same-size changes/prune safety. assets.py:198–229,277–313,schemas.py:186–215,server.py:2286–2296,2467–2476.
- **A0125 · Deferred.** D1 G03 + D2 E07: bounded concurrent slot submits only after identity/fence and unknown accept/retry-safe contract. worker_pool.py:239–252,1073–1120,955–1032.
- **A0126 · Deferred.** D2 E07: score snapshot in one pass; staleness/fairness/removal. worker_pool.py:598–602,641–665,stats_store.py:41–47,54–59.

**Acceptance:** 1/8/32 workers, short batches/reconnects, RPC count+bytes/CPU/PSS and placement/start/ACK p95; malformed/incomplete manifest, concurrent edits, commit-lost callbacks/replay/leader deposed. No real network/HA benchmark or candidate speed claim.

### Core 08 API/daemon health, live stats/logs/runs · P1/P2

- **A0134 · Deferred.** D1 G04: scoped history authorization BEFORE pagination; exact fnmatchcase and deterministic pagination, no wildcard broadening; D2 E08 skip queued YAML on nonqueued filter, skinny bounded queue pages. runs.py:158–202,294–325; db.py:1149–1169,2201–2211.
- **A0135 · Deferred.** D2 E08: active-first IDs, DB bucket sums exact anchor, bounded loop offload/RBAC/timezone. stats.py:70–79,329–362,438–466,480–535.
- **A0136 · Deferred.** D2 E08: one bounded producer drain, individual frame/drop-oldest/filter/order/tail parity; log_config.py:172–205,235–253,pipelines.py:1214–1235.
- **A0137 · Deferred.** D2 E08: bounded readiness DB offload/timeout with live check; already optional uvloop, no blanket flags. health.py:80–118.

**Acceptance:** Scoped runs sparse authorized correctness and pagination, ASGI live/queued stats parity, slow DB concurrent liveness/readiness, 1/10/100 slow WS readers p95/memory/loop delay; no socket/live DB/HA/product speedup.

### Core 09 registry, loader, config, schema, startup · P2/P3

- **A0145 · Partial.** [P12 / #158](https://github.com/tosumitdhaka/trishul-ram/pull/158) enables the safe C-backed parser only for guarded, simple eligible YAML, with fallback on unsupported constructs and unchanged substitution/redaction/invalid behavior. No environment caching. Only 1 of 33 shipped examples qualifies; broader YAML/startup gains are not established.
- **A0146 · Deferred.** D2 E10: auth-private schema ETag/version check, both UI clients fallback and stale save safety. WizardPage.tsx:556–584,854,1084; create.js:213–230,425,1089; schemas.py:48–61.
- **A0147 · Deferred.** D2 E10: serialized metadata per registry generation (not stale cache); existing schema descriptors cached. health.py:169–190,193–250,253–275; config_schema.py:682–760.
- **A0148 · Deferred.** D3 E10: one discovery catalogue snapshot per forced registration scan; preserve broken/duplicate/type handling; retain existing per-process guard. registry.py:87–128.

**Acceptance:** Safe parser equivalence all shipped and invalid/alias/escapes; wizard stale/auth ETag regressions old servers; registry generation/late registration, hundreds of dist cold/warm. Not record throughput.

### Core 10 common connector I/O and benchmark quality · P2

- **A0156 · Partial.** [P09 / #152](https://github.com/tosumitdhaka/trishul-ram/pull/152) indexes exact target pairs while retaining manifest order, receipt and recovery. D1 G06 / D2 E09: stale-temp ownership, per-part directory scans/stats, remote behavior and small-workload tradeoffs remain.
- **A0157 · Deferred.** D2 E11: reusable stop-aware bridge producer wake instead 50/10ms poll; shared MQTT/NATS/WebSocket, nonblocking/lost wake/stop. bridge.py:106–161.
- **A0158 · Partial.** [H1–H3 / #147](https://github.com/tosumitdhaka/trishul-ram/pull/147): exact-tree, per-repetition consumer oracle/negative controls, paired raw samples and hosted Linux artifacts for selected candidate cases. E15: extend to the remaining workloads with their own tail/RSS/first-output/receipt evidence.
- **A0159 · Deferred.** D3 E04: bind metric labels per run (pipelined_io.py:180–188,328,381; process_sharding.py:764–818); already row labels in executor.py:139–177 and HTTP/rolling cache; benchmark before change.

**Acceptance:** Many-part Local/SFTP actual slow transport fixture; partial recovery before durable receipt, concurrent temp ownership; full queue wake and broker stop/order; rigorous consumer output/latency/RSS. For remaining directory/transport changes, require actual storage measurements; P09 already exercised local disk.

## Sources (24)

### Plugin 1 `amqp` (source) · P2/P3

Source: `tram/connectors/amqp/source.py:206–242,291–325`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/amqp/source.py#L17)

- **A0174 · Deferred.** D2 E11: stop/terminal wake and drain admitted AMQP source; C03 executor abort alone does not implement source wake.
- **A0175 · Deferred.** D2 E12: bounded channel-scoped settlement drain, preserve ACK/NACK order/tags/reconnect.

**Acceptance:** Idle/full/stop races heartbeat; prefetch1/10/100 callbacks/delivery, throughput/p99 latency. No live broker.

### Plugin 2 `azure_blob` (source) · P2

Source: `tram/connectors/azure_blob/source.py:84–114`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/azure_blob/source.py#L15)

- **A0186 · Deferred.** D1 G05 + D2 E09: bounded enumeration/filter/tracker prefetch only if late listing and move snapshot semantics safe; P06 shared manager-side batching benefit only, not Azure source algorithm.

**Acceptance:** first yield within batch fully matching, sparse/late-page error changed partial-delivery contract, order/full path IDs, downstream success before move/delete/mark. No real Azure.

### Plugin 3 `clickhouse` (source) · P2

Source: `tram/connectors/clickhouse/source.py:108–123`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/clickhouse/source.py#L15)

- **A0197 · Deferred.** Existing positive chunk_size only if acceptable; D3 E13 streamed one-item memory assembly preserve semantics, no speed forecast.

**Acceptance:** Exact bytes/meta/order/params, empty [] item, final partial/early-close, unsupported type/interruption cleanup; real-driver RSS/time without tracemalloc.

### Plugin 4 `corba` (source) · P2

Source: `tram/connectors/corba/source.py:54–74,88–144,201–217`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/corba/source.py#L77)

- **A0208 · Deferred.** D2 E14: IDL fixed-schema cached field plan and dynamic fallback; no pooling one invoke/read; D1 G06 timeout currently not applied/partial-init cleanup before tuning.

**Acceptance:** Stable/dynamic shapes nested order, exact bytes/mark, timeout/cleanup, real ORB RTT only authorized synthetic later.

### Plugin 5 `elasticsearch` (source) · P1/P2

Source: `tram/connectors/elasticsearch/source.py:64–89; executor.py:94–106`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/elasticsearch/source.py#L16)

- **A0219 · Deferred.** D1 G06: scroll finally cleanup rotation/cancel/page errors/client close original error.
- **A0220 · Deferred.** D2 E13: conditional decoded JSON path, raw metadata/order/bytes/error parity.

**Acceptance:** Normal/cancel/page failure/initial search/ID rotation; end-to-end CPU/RSS/rows/sec mocked then authorized fixtures. No live cluster.

### Plugin 6 `ftp` (source) · P2

Source: `tram/connectors/ftp/source.py:62–92,117–157`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/ftp/source.py#L18)

- **A0231 · Deferred.** D2 E09: confirmed destination directory cache per connection, missing-only invalidation (not permission failure).
- **A0232 · Deferred.** D3 E09: basename during filtering, avoid duplicate list strings.

**Acceptance:** Mock stable dir/rename missing/permission/fail/cleanup, sparse names ordered metadata/tracker. Plain FTP, no live network or change TLS mode.

### Plugin 7 `gcs` (source) · P2/P3

Source: `tram/connectors/gcs/source.py:69–98,97–143`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/gcs/source.py#L14)

- **A0243 · Deferred.** D1 G05 + D2 E09: filter while listing without changing all-before-output; bounded page mode only after late-page/move parity; P06 shared tracker only.
- **A0244 · Deferred.** D3 E09: avoid unnecessary cached handles when no move/delete; preserve failure/retry.

**Acceptance:** First output/memory sparse+full, late page error, move destination prefix, full path IDs/batch, no mark/delete on failure. No cloud throughput.

### Plugin 8 `gnmi` (source) · P3

Source: `tram/connectors/gnmi/source.py:131–139,143–168`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/gnmi/source.py#L19)

- **A0255 · Deferred.** D3 E11: stop-aware Event.wait timeout, nonpositive interval/TLS/consecutive failure reset.
- **A0256 · Deferred.** D3 E14: hoist response timestamp one per update group; exact order/default/empty payload.

**Acceptance:** Idle CPU/stop latency, 500×512 updates p95/bytes/timestamps. Use an authorized synthetic device fixture; no device-level claim.

### Plugin 9 `influxdb` (source) · P2

Source: `tram/connectors/influxdb/source.py:54–67`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/influxdb/source.py#L14)

- **A0267 · Deferred.** D1 G06: finally cleanup + explicit native datetime representation; D2 E13 same one-payload streamed Flux encoding only after guard, no default split.

**Acceptance:** Real-driver disposable multi-table native types/interruption, bytes/meta/RSS/throughput. No live DB.

### Plugin 10 `kafka` (source) · P1/P2

Source: `tram/connectors/kafka/source.py:768–803,676–695`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/kafka/source.py#L18)

- **A0278 · Deferred.** D1 G07: prevent auto-commit-only growing frontier/tombstones; manual gap/rebalance/commit semantics invariant.
- **A0279 · Deferred.** D2 E12: lag telemetry sampling/end_offsets calls with freshness control, no blind interval.

**Acceptance:** Auto 1k–100k tombstones manual ack gap/rebalance tests; sparse/busy poll-to-first-yield p95 and metric age, no live broker/sec.

### Plugin 11 `local` (source) · P2

Source: `tram/connectors/local/source.py:167–192,77–91`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/local/source.py#L21)

- **A0290 · Deferred.** D2 E09: empty stability early return (retain two eligible snapshots).
- **A0291 · Deferred.** D2 E09: suffix filter before stat/sort preserving glob/symlinks metadata; G02 descriptor separate; P06 shared tracker only.

**Acceptance:** Empty/all-too-young, eligible stability, multi-match order; existing file_done_guards.py:82–169. Counts not wall throughput. Dedupe #139 descriptor and core06.

### Plugin 12 `mqtt` (source) · P2/P3

Source: `tram/connectors/mqtt/source.py:110–123,94–108,164–172`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/mqtt/source.py#L18)

- **A0302 · Deferred.** D1 G06 + D2 E11: callback blockage/heartbeat QoS and reconnect correctness before redesign; bridge shared wake alone doesn't solve callback thread.
- **A0303 · Deferred.** D2 E11: robust drain/close stop notification, full/empty races.

**Acceptance:** Sustained slow consumer, heartbeat/reconnect/QoS/ack timing, stop races. No live broker.

### Plugin 13 `nats` (source) · P3

Source: `tram/connectors/nats/source.py:94–119,134–165`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/nats/source.py#L21)

- **A0314 · Deferred.** D2 E11: signal loop stop and full-queue independent close notification/FIFO; shared bridge wake separate; keep current: no batching/reconnect tuning without evidence.

**Acceptance:** 1/100 idle subscriptions CPU/wakeups/p95 shutdown; full queue/stop race.

### Plugin 14 `prometheus_rw` (source) · P2

Source: `tram/connectors/prometheus_rw/source.py:181–241`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/prometheus_rw/source.py#L80)

- **A0325 · Deferred.** D2 E13: release prior request list before next decode; keep current: no split or queue expansion, preserve auth/413/503/202 enqueue and item semantics.

**Acceptance:** Real compressed fixture peak RSS/samples/sec/p95, malformed and bound parity. No wire throughput.

### Plugin 15 `redis` (source) · P2

Source: `tram/models/pipeline.py:431–442; tram/connectors/redis/source.py:59–73,97–106`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/redis/source.py#L14)

- **A0336 · Deferred.** D1 G05 + D2 E13: nonpositive list count validate compatibility and release raw reply; distinct whole-key success deletion vs prefix issue, no early delete or silent split.

**Acceptance:** 0/negative/100/large count ordered/empty, decode error, stream cursor/ack unchanged, memory. No real Redis.

### Plugin 16 `rest` (source) · P1/P2

Source: `tram/connectors/rest/source.py:182–205 + _make_request response_path`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/rest/source.py#L41)

- **A0347 · Delivered.** [C04 / #153](https://github.com/tosumitdhaka/trishul-ram/pull/153): the offset-paginated source fails on nonpositive page size before HTTP client/I/O; direct read and configured executor paths tested, non-paginated behavior unchanged. This is not earlier global model-construction rejection.
- **A0348 · Deferred.** D2 E13: return extracted count without reparse; total_path use changes contract, defer separate G05 design.

**Acceptance:** Exact payload/page metadata/terminal yields/errors/TLS/auth/nonJSON; 0/negative/sparse pages; CPU/RSS, no live endpoint.

### Plugin 17 `s3` (source) · P2/P3

Source: `tram/connectors/s3/source.py:103–133,126–140,179–211`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/s3/source.py#L16)

- **A0359 · Deferred.** D3 E09: skipped key log summary INFO/per-key DEBUG preserve diagnostics.
- **A0360 · Deferred.** D1 G05 + D2 E09: trusted ordered snapshot potentially disk-backed, late paginator error before delivery, full ID and success mark/move/delete; P06 shared tracker only.

**Acceptance:** Skipped scans log volume/CPU, 1k/100k listing peak/first-output; late paginator failure zero delivery, no S3/MinIO.

### Plugin 18 `sftp` (source) · P2

Source: `tram/connectors/sftp/source.py:294–335,129–151`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/sftp/source.py#L19)

- **A0371 · Deferred.** D2 E09: empty stability observation bypass.
- **A0372 · Deferred.** D2 E09: first listing attrs instead stat only complete regular attrs, preserve second full-delay check/symlink fallback.

**Acceptance:** Order/bytes/replay IDs, disappearing/changing/future-dated/symlink files, untouched host verification/retry/post-finalization. No SSH throughput/pytest.

### Plugin 19 `snmp_poll` (source) · P2

Source: `tram/connectors/snmp/source.py:1001–1040,1566–1659`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/snmp/source.py#L461)

- **A0383 · Deferred.** D2 E14: choose flat/resolved/row-classification map before allocation; preserve symbols/unresolved-index/partial target; keep current: no device concurrency tuning.

**Acceptance:** Resolved/classified/multi-target, attribution/order/partial failure; no changes to device concurrency/bulk/auth/retry/SMI; no actual device.

### Plugin 20 `snmp_trap` (source) · P2/P3

Source: `tram/connectors/snmp/source.py:278–350,397–422`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/snmp/source.py#L97)

- **A0394 · Deferred.** D1 G06 + D2 E11: nonblocking equivalent bounded 1s listener offer, trap loss vs queue/drop separation/stop order.
- **A0395 · Deferred.** D2 E14: per-MIB view successful bounded translation cache; already MIB view cached, no failure cache.

**Acceptance:** Slow consumers heartbeat/drop counts/FIFO and repeated/high-cardinality translations identical payload/meta/fallback/both stacks. No UDP/device.

### Plugin 21 `sql` (source) · P2

Source: `tram/connectors/sql/source.py:59–79; tests/unit/test_sql_connectors.py:15–97`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/sql/source.py#L14)

- **A0406 · Deferred.** D2 E13: bounded fetch/encode without default item split; keep existing positive chunk size opt-in only, transaction/type/empty/cleanup parity.

**Acceptance:** Actual SQLite parity + real-driver buffering separate; RSS/throughput and interrupted/unsupported types, no PG/prod claim.

### Plugin 22 `syslog` (source) · P2/P3

Source: `tram/connectors/syslog/source.py:398–429,201–225`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/syslog/source.py#L267)

- **A0417 · Deferred.** D2 E11: decouple bounded fair accept/delivery stop backpressure/order.
- **A0418 · Deferred.** D3 E11: resume delimiter scan with CRLF/EOF exact; separate G06 oversize framing policy if changing.

**Acceptance:** Established idle/saturated connections p95/start/stop/fairness, various fragment sizes CPU identical frames. Mock sockets only.

### Plugin 23 `webhook` (source) · P2

Source: `tram/api/routers/webhooks.py:143–164,67–90`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/webhook/source.py#L18)

- **A0429 · Deferred.** D2 E13: retain immutable first body chunk; caps/auth/FIFO/full response/202 enqueue unchanged.
- **A0430 · Deferred.** D2 E11: wake registration waiters (shared webhook/prometheus); placement/cancel/zero404.

**Acceptance:** Single/fragmented body RSS,p95/413/503; concurrent late registration and cancel; not established-throughput claim.

### Plugin 24 `websocket` (source) · P1

Source: `tram/connectors/websocket/source.py:163–176,223–245`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/websocket/source.py#L20)

- **A0441 · Deferred.** D1 G06: independent producer-finished notification on clean/failed WS regardless full bridge; drain FIFO before finish/reconnect semantics; C03 not source-level completion.

**Acceptance:** Empty/full bridge, normal/exception close,reconnect modes/stop during reconnect, completion latency/idle wakes; no live socket/TLS/throughput.

## Sinks (20)

### Plugin 25 `amqp` (sink) · P3 conditional

Source: `tram/connectors/amqp/sink.py:138–209; tests/unit/test_sink_pooling_perf.py:70–117`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/amqp/sink.py#L42)

- **A0454 · Deferred.** D3 E12: confirm-bound opt-in bounded one-channel batch only after G08 uncertainty handling, no writer pool/durability compromise.

**Acceptance:** Window1/8/32, confirm delays/throughput/p99/memory; nack/unroutable/lost confirm mid-batch and receipts. No live broker.

### Plugin 26 `azure_blob` (sink) · P1 correctness guard/P3

Source: `tram/models/pipeline.py:1317–1325; tram/connectors/file_sink_common.py:166–179; tram/connectors/azure_blob/sink.py:124–147`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/azure_blob/sink.py#L19)

- **A0465 · Deferred.** D1 G05: same-second default Azure object names survive only last write; explicit intentional overwrite design/test before changing.
- **A0466 · Deferred.** D3 E12: bounded SDK concurrency within one transfer only after collision guard, no cross-write parallelism.

**Acceptance:** Small/large payload, names/bytes/collisions, retry/auth/receipt parity, p95/RSS; no Azure throughput.

### Plugin 27 `clickhouse` (sink) · P2

Source: `tram/connectors/clickhouse/sink.py:229–253,91–109`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/clickhouse/sink.py#L24)

- **A0477 · Deferred.** D2 E12: retry exact payload/instance guard before reparse for matched case only; preserve unknown/malformed/commit; distinct G08 ambiguity policy.
- **A0478 · Deferred.** D2 E04: first pending row arms flush timer; sparse deadline/failure/shutdown.

**Acceptance:** Existing retry tests491–584, malformed/unmatched/receipt & order, idle timer starts and sparse flush latency. No DB throughput.

### Plugin 28 `elasticsearch` (sink) · P2

Source: `tram/connectors/elasticsearch/sink.py:88–129`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/elasticsearch/sink.py#L28)

- **A0489 · Deferred.** D1 G09 + D2 E13: bounded full JSON decode only with malformed-tail no-partial publication; existing bulk size/action laziness retained.

**Acceptance:** 500/5k/50k docs CPU/RSS, malformed tail, mixed item failures/repeated/generated IDs/index routing/chunk boundaries; don't replay success/change auth/refresh/none-receipt. No ES throughput.

### Plugin 29 `ftp` (sink) · P2

Source: `tram/connectors/ftp/sink.py:136–164`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/ftp/sink.py#L23)

- **A0500 · Deferred.** D2 E09: cache successful absolute destination preparation per connection, invalidate reconnect; G08 lost replies and direct-final durability not silently improved.

**Acceptance:** Ordered small files simulated RTT, destination deletion/recreation/permission/interrupt/lost reply, exact names/bytes, one-reconnect cap/no blind replay. No real FTP speed.

### Plugin 30 `gcs` (sink) · P1 correctness guard/P3

Source: `tram/connectors/gcs/sink.py:94–125; tram/connectors/file_sink_common.py:163–178,279–317`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/gcs/sink.py#L19)

- **A0511 · Deferred.** D1 G05: same-second default GCS collision vs intentional overwrite, generation conditions later.
- **A0512 · Deferred.** D3 E09: preparse naming template with current renderer; exact names/bytes/errors/receipts.

**Acceptance:** Unique small-object simulated RTT/failures and collision contract; no cloud throughput.

### Plugin 31 `influxdb` (sink) · P1/P2

Source: `tram/connectors/influxdb/sink.py:89–114`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/influxdb/sink.py#L15)

- **A0523 · Deferred.** D1 G06: fix actual SDK precision constants/keyword and real transport precision contract; D2 E13 replace private row entries with Points only preserving prepare-before-write/sync receipt/type/error.

**Acceptance:** SDK versions, native timestamps/fields/types, malformed errors zero partial write, RSS/CPU; no real server throughput.

### Plugin 32 `kafka` (sink) · P2

Source: `tram/connectors/kafka/sink.py:309–383,438–460`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/kafka/sink.py#L211)

- **A0534 · Deferred.** D1 G08 + D2 E12: bound bytes/future windows/stream chunks with partition order+acks=all, unknown timeout no replay.
- **A0535 · Deferred.** D3 E12: valid missing/null key distinguish malformed parse and avoid retry decode.

**Acceptance:** Window byte count/memory/future counts, ack fail/ambiguous/order, key present/missing/malformed CPU. No broker.

### Plugin 33 `local` (sink) · P1/P2

Source: `tram/connectors/file_sink_common.py:526–568; tram/connectors/local/sink.py:133–148`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/local/sink.py#L26)

- **A0546 · Deferred.** D1 G06 + D2 E09: bound append handles/reopen append and release on close without publish, flush failure/descriptor exhaustion; P09 manifest lookup related only, doesn't solve handles.

**Acceptance:** Skew vs round-robin partitions low fd limit, peak handles/reopen/throughput, exact bytes/order and durable fsync/rename/recovery. Mock only disk/crash unmeasured.

### Plugin 34 `mqtt` (sink) · P1 guard/P3 conditional

Source: `tram/connectors/mqtt/sink.py:75–137; tests/unit/test_mqtt_connectors.py:213–265`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/mqtt/sink.py#L14)

- **A0557 · Deferred.** D1 G08: stale reused connection unknown send/QoS ack, no blind replay; D3 E12 opt-in ordered bounded batch when confirm-bound after guard.

**Acceptance:** QoS0/1/2 throughput p95/RSS with disconnect/lost ack, preserve TLS/ordering/timeouts/per-message confirmations. No live MQTT.

### Plugin 35 `nats` (sink) · P1/P2

Source: `tram/connectors/nats/sink.py:75–99; tram/interfaces/base_sink.py:73–85`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/nats/sink.py#L15)

- **A0568 · Deferred.** D1 G08: definite pre-send vs timeout unknown delivery, safe settlement/no replay.
- **A0569 · Deferred.** D3 E12: explicit bounded ordered batch+flush/group only when proven, legacy receipt tier no JetStream claim.

**Acceptance:** Order/bounds/timeout/close/lost flush/partial send, no premature success/duplicate. No broker throughput.

### Plugin 36 `opensearch` (sink) · P1/P2

Source: `tram/connectors/opensearch/sink.py:284–321,239–282`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/opensearch/sink.py#L117)

- **A0580 · Deferred.** D1 G08: incomplete/malformed bulk receipt is unknown not success; no replay accepted items.
- **A0581 · Deferred.** D2 E12: retry encode reuse only definite whole rejection or explicit rejected items; D2 E13 whole JSON decode shares ES, malformed-tail guard.

**Acceptance:** Zero/partial/whole rejection CPU/RSS/latency, IDs/order/pipeline/refresh/TLS/auth/backoff/error non-replay; no live cluster.

### Plugin 37 `redis` (sink) · P2

Source: `tram/connectors/redis/sink.py:15–34,100–152`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/redis/sink.py#L37)

- **A0592 · Deferred.** D3 E12: direct RPUSH eliminates wrapper only, no RTT/atomicity claim.
- **A0593 · Deferred.** D1 G08 + D2 E12: bounded opt-in PubSub/Stream commands/bytes; partial prefix unknown and no blind replay.

**Acceptance:** 1/100/10k exact bytes/key/type/TTL/order/MAXLEN, malformed/partial disconnect; p95 throughput/RSS no live.

### Plugin 38 `rest` (sink) · P2

Source: `tram/connectors/rest/sink.py:76–98`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/rest/sink.py#L18)

- **A0604 · Deferred.** D2 E13: stream/drain response to EOF and retain limited error chars with charset correctness; G08 uncertain response no POST replay; keep current: pooling unchanged.

**Acceptance:** Large success/error, split Unicode/truncated body/read failure/status/pool reuse, CPU/RSS/latency; no network throughput.

### Plugin 39 `s3` (sink) · P2/P1 guard

Source: `tram/connectors/s3/sink.py:176–214`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/s3/sink.py#L22)

- **A0615 · Deferred.** D2 E12: bounded seekable multipart reader/checksum/rewind.
- **A0616 · Deferred.** D1 G08 + D2 E12: observe failure promptly, drain before abort/no partial complete/ordered ETags.
- **A0617 · Deferred.** D1 G05: same default naming collision across cloud stores.

**Acceptance:** Multipart seek/checksum/rewind, delayed failure/abort and no partial complete, RSS/time, collision; no AWS/MinIO.

### Plugin 40 `sftp` (sink) · P2

Source: `tram/connectors/file_sink_common.py:631–636,1052–1055`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/sftp/sink.py#L26)

- **A0628 · Deferred.** D3 E09: avoid redundant exists when overwrite=true nonstaged only; P09 ordered manifest related, preserve overwrite=false/recovery stat path.

**Acceptance:** Same paths/bytes new/existing dest; local no-overwrite and partial-publication recovery; no network speed.

### Plugin 41 `snmp_trap` (sink) · P2

Source: `tram/connectors/snmp/sink.py:243–282`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/snmp/sink.py#L58)

- **A0639 · Deferred.** D2 E14: per-sink successful name→numeric OID cache scoped MIB view, no failure suppression; already loop/notifier/batching reused, not receiver ACK.

**Acceptance:** Cold/warm bare/qualified/numeric/fail/view change, ordered PDU parity CPU. No live device.

### Plugin 42 `sql` (sink) · P1/P2

Source: `tram/connectors/sql/sink.py:69–125,143–170`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/sql/sink.py#L26)

- **A0650 · Deferred.** D1 G08: lost commit reply ambiguous and duplicate, definite pre-write distinction; no automatic replay unknown.
- **A0651 · Deferred.** D2 E12: plain homogeneous parameterized insert mappings after guard, missing/null/defaults/binding/order/rollback; upserts/dialects separately.

**Acceptance:** Full row equivalence, late constraint rollback/lost receipt duplicate guard; per dialect SQLite/Postgres/MySQL before cross-dialect claim.

### Plugin 43 `ves` (sink) · P2

Source: `tram/connectors/ves/sink.py:124–150; tests/unit/test_ves_sink.py:44–151`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/ves/sink.py#L17)

- **A0662 · Deferred.** D2 E13: incremental one-POST VES encoding, distinct IDs/timestamps/order/all-before-send/error/receipt and G08 unknown no retry.

**Acceptance:** Batch sizes, parallel writers, peak RSS and exact bodies/errors/receipt; no collector.

### Plugin 44 `websocket` (sink) · P1/P2

Source: `tram/connectors/websocket/sink.py:94–115`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/connectors/websocket/sink.py#L16)

- **A0673 · Deferred.** D1 G08: unknown WS send outcome explicit, no replay/overtake, no peer ACK claim.
- **A0674 · Deferred.** D3 E12: opt-in multiple ordered distinct frames per loop crossing only after guard; retain auth/TLS/cleanup.

**Acceptance:** Frame boundary/order, lost send/timeout/reconnect/cancel, bounded cleanup and CPU/throughput/p95; no live socket.

## Serializers (13)

### Plugin 45 `asn1` (serializer) · P2

Source: `tram/serializers/asn1_serializer.py:201–214,312–325,73–93,343–359`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/asn1_serializer.py#L217)

- **A0687 · Deferred.** D1 G09 + D2 E06: sequential ASN.1 TLV/offset preflight preserves malformed-tail/error precedence, optional codec needed.
- **A0688 · Deferred.** D2 E06: normalize only emitted split-path rows, typed context/CHOICE/unknown semantics.

**Acceptance:** Actual optional codec not installed; real schemas definite/indefinite, malformed tail vs first decoder error, bounds, nested context/output parity. Content LRU already present.

### Plugin 46 `avro` (serializer) · P2/P3

Source: `tram/serializers/avro_serializer.py:90–106; interfaces/base_serializer.py:27–39; schema_registry/client.py:15–22`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/avro_serializer.py#L12)

- **A0699 · Deferred.** D1 G09 + D2 E06: bounded iterator only validate late corruption before publish.
- **A0700 · Deferred.** D3 E06: seek prefix without copy, G09 Confluent schema ID currently discarded (test unknown/evolved IDs; no validation claim).

**Acceptance:** Real codec framed/unframed, late corruption/order/types/ID/evolution, first-output/RSS/throughput. No codec speed.

### Plugin 47 `bytes` (serializer) · P2

Source: `tram/serializers/bytes_serializer.py:73; pipeline/byte_passthrough.py:92–94`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/bytes_serializer.py#L12)

- **A0711 · Deferred.** D3 E06: exact str binascii fast path only with prior permissiveness/errors; keep current: preserve existing raw eligible passthrough.

**Acceptance:** Transformed pipelines payload size, invalid str/types/wrapped errors, _size/first-record/ordered JSON fallback, tests bytes_serializer:220–259. No pipeline gain.

### Plugin 48 `csv` (serializer) · P2/P1 guard

Source: `tram/serializers/csv_serializer.py:151–158,25–85`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/csv_serializer.py#L15)

- **A0722 · Deferred.** D2 E06: writer tuples, avoid full redo incomplete row; D1 G09 eager vs chunk newline mismatch separate, C02/#138 quoted boundary/header and P08 preflight related only.

**Acceptance:** Dialect/quotes multiline/CRLF/BOM/headers duplicates/empty/jagged/UTF8/order exact parity, actual CLI/RSS before throughput claim.

### Plugin 49 `json` (serializer) · P2

Source: `tram/serializers/json_serializer.py:44–49; interfaces/base_serializer.py:27–39`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/json_serializer.py#L17)

- **A0733 · Deferred.** D2 E06: release UTF8 before stdlib ensure_ascii fallback; G09 NaN/datetime behavior protect, no fallback replacement or late-invalid partial output.

**Acceptance:** Spacing/key order/indent/Unicode/NaN/datetime/errors and malformed tail, local pipeline/RSS, no throughput claim.

### Plugin 50 `msgpack` (serializer) · P3 conditional

Source: `tram/serializers/msgpack_serializer.py:13–36; interfaces/base_serializer.py:27–39; scripts/perf/microbench/bench_serializers.py:294–297`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/msgpack_serializer.py#L9)

- **A0744 · Deferred.** D1 G09 + D3 E06: conditional array decode only prevalidate complete malformed tail, native msgpack not measured; D3 E15 condition existing microbench skip, H harness does not imply msgpack coverage.

**Acceptance:** 1/1k/100k rows byte equality/order/wrapping/binary keys/extensions/zero writes invalid input RSS/throughput. No native speed claim.

### Plugin 51 `ndjson` (serializer) · P2 workload-specific

Source: `tram/serializers/ndjson_serializer.py:106–117,144–155`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/ndjson_serializer.py#L18)

- **A0755 · Delivered.** [P10 / #155](https://github.com/tosumitdhaka/trishul-ram/pull/155): large array-line chunk draining retains emitted sequence/chunk boundaries, malformed errors and both JSON backends. No bound on the decoded array or gain on ordinary object streams.

**Acceptance:** Arrays across partial chunk, empty, blanks CRLF Unicode, malformed line numbers/strict both fallback paths; no pipeline-wide gain.

### Plugin 52 `parquet` (serializer) · P2 memory

Source: `tram/serializers/parquet_serializer.py:19–47,49–61`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/parquet_serializer.py#L12)

- **A0766 · Deferred.** Existing positive parse chunks opt-in memory not speed; D2 E06 global schema writer bounds only proven late non-null type/schema; core04 projection/C01 null gate separate.

**Acceptance:** Narrow/wide/nested RSS/throughput, schema/metadata/order/count/timestamps/null/corrupt-page parity. Core04 projection separate.

### Plugin 53 `pm_json` (serializer) · P2

Source: `tram/serializers/pm_json_serializer.py:310–335,230–260; tests/unit/test_pm_json_serializer.py:47–184`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/pm_json_serializer.py#L120)

- **A0777 · Deferred.** D2 E16: sparse present counters in original group order, adaptive dense crossover.
- **A0778 · Deferred.** D3 E16: format fallback name lazily; keep current: eager decode already chunks output.

**Acceptance:** Mixed group, sparse/reordered/dense crossover, unknown positions/null/wrapper malformed/chunk parity, CLI no pipeline gain claim.

### Plugin 54 `pm_xml` (serializer) · P2

Source: `tram/serializers/pm_xml_serializer.py:290–333`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/pm_xml_serializer.py#L51)

- **A0789 · Deferred.** D2 E06: batch detach completed XML measurements with less scanning, preserve malformed-tail/XXE/namespaces/order/meta; keep existing parser streaming.

**Acceptance:** One massive group vs many small, CPU/RSS, exact records and error/tail parity. No speed projection.

### Plugin 55 `protobuf` (serializer) · P2/P1 guard

Source: `tram/serializers/protobuf_serializer.py:218–247,27–45,103–155`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/protobuf_serializer.py#L47)

- **A0800 · Deferred.** D1 G09 + D2 E06: one-pass frame offset scan only preserving truncation-before-decode precedence, P07 raw passthrough NOT ordinary serializer.
- **A0801 · Deferred.** D1 G09: entry module sibling cache collision test both entry orders before tuning; actual schema and dict conversions.

**Acceptance:** Real codec nested/optional/oneof/bytes/enums/64bit/key modes/unknown/registry IDs, malformed mixed errors, no real codec perf claimed.

### Plugin 56 `text` (serializer) · P2 memory

Source: `tram/serializers/text_serializer.py:42–58; interfaces/base_serializer.py:27–39`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/text_serializer.py#L10)

- **A0812 · Deferred.** Default existing full-list layout faster typical; D3 E06 optional bounded memory path only after actual constrained workload and all-input decode before yield.

**Acceptance:** Large logs under memory limit, RSS/time, exact counts/line numbers/encoding/errors. Memory tradeoff not speed.

### Plugin 57 `xml` (serializer) · P2

Source: `tram/serializers/xml_serializer.py:35–60,73–108; interfaces/base_serializer.py:27–39`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/serializers/xml_serializer.py#L21)

- **A0823 · Deferred.** D1 G09 + D2 E06: harden incremental XML parse with all-before-output malformed tail (validation cost), namespace/attrs/entity protection unchanged.
- **A0824 · Deferred.** D2 E06: incremental encoder fewer simultaneous fragments/full text/bytes, exact BOM/tag errors/escaping/order.

**Acceptance:** RSS/time validation pass vs full tree, malformed/XXE/namespace parity, output exact. No projected speedup.

## Transforms (29)

### Plugin 58 `add_field` (transform) · P2

Source: `tram/transforms/add_field.py:228–250,269–297,206–215,276–296`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/add_field.py#L218)

- **A0837 · Deferred.** D2 E16: mixed compiled plan direct present names/literals only with reserved/missing/complex fallback and sequential eval semantics.
- **A0838 · Deferred.** D2 E16: finally clear thread-local names (shared filter lifetime family), preserve errors/copy.

**Acceptance:** Mixed/all-simple/complex, deps and reserved collisions/null/exact exception/copy isolation, weakref success/failure RSS, no pipeline speed claim.

### Plugin 59 `aggregate` (transform) · P2 high-cardinality

Source: `tram/transforms/aggregate.py:68–97,128–145`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/aggregate.py#L15)

- **A0849 · Deferred.** D2 E16: build final group row directly using stored keys, preserve equality/key types/insertion/collision and accumulator sum order; keep current: streaming accumulators already present.

**Acceptance:** No/single/duplicate keys, missing None, first/last null, distinct consecutive batches, high/low cardinality RSS/time pipeline.

### Plugin 60 `cast` (transform) · P2

Source: `tram/transforms/cast.py:81–95`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/cast.py#L43)

- **A0860 · Deferred.** D2 E16: resolve dotted parent once while preserving deepcopy/converter/order and fallback; keep current: flat prebinding already present.

**Acceptance:** Field depths/sparse through tram run, input isolation/shared alias/exact errors/overlapping parent-child, not end-to-end speed.

### Plugin 61 `coalesce_fields` (transform) · P2

Source: `tram/transforms/coalesce_fields.py:27–33,57–60`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/coalesce_fields.py#L17)

- **A0871 · Deferred.** D2 E16: default empty tuple fast path retain list/dict/False/0 and custom fallback; no path/copy rewrite.

**Acceptance:** Container mixed/scalar, custom unhashable empties/sibling mutation/chained missing & nested, actual pipeline.

### Plugin 62 `counter_delta` (transform) · P2

Source: `tram/transforms/counter_delta.py:304–308; path_utils.py:42–62; tests/unit/test_counter_delta.py:227–243,330–433`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/counter_delta.py#L62)

- **A0882 · Deferred.** D2 E16: precompute output leaf names and single already-COW parent resolution, no state/lock/TTL/durability shortcut.

**Acceptance:** Deep/overlap, partial-record errors/rollback, out-of-order timestamps/wrap/reset metrics, persist restore TTL/LRU, flat workload control.

### Plugin 63 `deduplicate` (transform) · P2

Source: `tram/transforms/deduplicate.py:45–52`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/deduplicate.py#L10)

- **A0893 · Deferred.** D3 E16: forward keep-last delete/reinsert order candidate only if memory/CPU tradeoff real, retain keep-first and whole-batch semantics.

**Acceptance:** Composite keys, missing/null equality, first unhashable error, whole-batch semantics/identity/order, no probabilistic eviction or chunk dedup. Pipeline measure.

### Plugin 64 `drop` (transform) · P2 conditional

Source: `tram/transforms/drop.py:26–52; tests/unit/test_transform_mutation_safety.py:137–159`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/drop.py#L10)

- **A0904 · Delivered.** [P11 / #157](https://github.com/tosumitdhaka/trishul-ram/pull/157): guarded large ordinary-string membership with small, mixed, unhashable, sparse, nested, fused, and adverse controls; do not replace the general drop path.

**Acceptance:** 2/16/64/256 values, direct/fused, overlap both orders/literal dotted keys/order/aliases/downstream mutation.

### Plugin 65 `enrich` (transform) · P2 memory

Source: `tram/transforms/enrich.py:25–42`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/enrich.py#L51)

- **A0915 · Deferred.** D2 E16: stream DictReader into lookup index, preserve last row wins/order/errors/quoted newline; keep current: optimized join loop retain.

**Acceptance:** Cold/warm disk startup RSS/time, unique/repeated/small/quoted and exact end-to-end outputs. Memory tradeoff.

### Plugin 66 `explode` (transform) · P2 conditional

Source: `tram/transforms/explode.py:112–154; tests/unit/test_transform_mutation_safety.py:393–405`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/explode.py#L51)

- **A0926 · Deferred.** D3 E16: singleton path token reuse and ancestor clone only representative crossover, retain high-fanout path and isolation.

**Acceptance:** Empty/missing/scalar/array order, nested mutable sibling/field collision/index/source retention, shape-specific crossover and actual pipeline.

### Plugin 67 `filter` (transform) · P2

Source: `tram/transforms/filter_rows.py:101–114,237–250`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/filter_rows.py#L201)

- **A0937 · Deferred.** D2 E16: pre-bind a known row predicate only after fused/unfused/reference parity. [C01 / #148](https://github.com/tosumitdhaka/trishul-ram/pull/148) fixes the distinct columnar both-null comparison, not the row predicate kernel.
- **A0938 · Deferred.** D2 E16: finally clear thread-local names same family add_field.

**Acceptance:** Success/error/concurrent workers and fused/unfused/reference parity; rerun real pipeline before claiming a gain.

### Plugin 68 `flatten` (transform) · P3/no default change

Source: `tram/transforms/flatten.py:17–29; tests/unit/test_new_transforms.py:21–60`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/flatten.py#L32)

- **A0949 · Deferred.** Current flatten default unchanged, cache prototype slower; D3 E16 adaptive repeated-schema only if real memory pressure+CPU gate and collision/identity parity.

**Acceptance:** Mixed repeated/unique keys depths, actual pipeline RSS/CPU, collision/nonstring/depth parity. No general speedup.

### Plugin 69 `hex_decode` (transform) · P3

Source: `tram/transforms/hex_decode.py:45–61; tests/unit/test_hex_decode.py`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/hex_decode.py#L175)

- **A0960 · Deferred.** D3 E16: common heuristic ASCII scan once, explicit codecs/bitfield/errors/copy unchanged.

**Acceptance:** Long/short mixed, nested/shadow order, explicit nonASCII and existing codec tests/representative CLI. Modest plugin-only.

### Plugin 70 `inject_meta` (transform) · P2

Source: `tram/transforms/inject_meta.py:52–69`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/inject_meta.py#L12)

- **A0971 · Deferred.** D2 E16: ordered one overlay per nonempty batch, shallow copy/explicit precedence, no cross-call caching; control 1-row.

**Acceptance:** Missing-skip/null, empty explicit, nested aliases distinct rows, representative chunk sizes. Single-row control.

### Plugin 71 `jmespath` (transform) · P3

Source: `tram/transforms/jmespath_extract.py:84–133; tests/unit/test_v110_wave3_perf.py:135–177`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/jmespath_extract.py#L62)

- **A0982 · Deferred.** D3 E16: one output direct dict only, preserve existing optimized getter and complex expressions.

**Acceptance:** Real-library single projection+error/null/alias parity, complex untouched, actual pipeline; no complex speed claim.

### Plugin 72 `json_flatten` (transform) · P2 repeated-schema

Source: `tram/transforms/json_flatten.py:378–384`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/json_flatten.py#L63)

- **A0993 · Deferred.** D2 E16: bounded leaf-path decision cache repeated-schema, validate leaf/list errors first; no value cache or wildcard compiler rewrite.

**Acceptance:** Actual CLI/high-cardinality memory, dotted-key collision/custom separators/depth/list errors/order; no pipeline speed claim.

### Plugin 73 `limit` (transform) · No change

Source: `tram/transforms/limit.py:18–32; tests/unit/test_transforms_v3.py:122–138`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/limit.py#L10)

- **A1004 · No change.** Intentionally unchanged O(returned) slice and independent container, no early stop/offset.

**Acceptance:** Retain trimming/oversize/zero/negative/invalid/per-batch and independent container identity tests.

### Plugin 74 `mask` (transform) · P2 conditional

Source: `tram/transforms/mask.py:46–60,62–99`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/mask.py#L14)

- **A1015 · Deferred.** D2 E16: sparse wide literal redaction via set and row keys, short lists original; preserve privacy/alias, keep existing hash cache and partial/hash modes.

**Acceptance:** Threshold mixed field widths/rows, null/missing/alias and privacy parity; no speed claim production.

### Plugin 75 `melt` (transform) · P2

Source: `tram/transforms/melt.py:79–152`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/melt.py#L10)

- **A1026 · Deferred.** D2 E16: base.copy then ordered assignments, exact collision/order and independent output.
- **A1027 · Deferred.** D2 E16: skip exact empty metrics before copy, hoist labels, retain non-dict/subclass semantics.

**Acceptance:** CLI realistic fanout/serializers, filters, colliding output fields, per-output isolation/order. No pipeline gain.

### Plugin 76 `project` (transform) · P3 conditional

Source: `tram/transforms/project.py:21–61`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/project.py#L11)

- **A1038 · Deferred.** D3 E16: normalize only undotted ordinary single-source expanded null-default rule, fusion/columnar eligibility verify separately; otherwise local fallback.

**Acceptance:** Expanded-rule prevalence/mixed dotted/source_any/default/required and fusion/reference equivalence, no pipeline gain claim.

### Plugin 77 `regex_extract` (transform) · P3/no default change

Source: `tram/transforms/regex_extract.py:31–63`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/regex_extract.py#L12)

- **A1049 · Deferred.** Regex default unchanged no evidence, D3 E16 only cache group names for profiled top-level null tiny batches; errors/optional groups/key order/identity.

**Acceptance:** Representative batch distro/all no-match modes/destinations; run both existing and new cases.

### Plugin 78 `rename` (transform) · P3 startup

Source: `tram/transforms/rename.py:17–31,33–55`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/rename.py#L13)

- **A1060 · Deferred.** D3 E16: index named sources conflict-check dotted prefixes preserving exact first error; keep current row fast paths unchanged.

**Acceptance:** Wide config repeated instantiation cold CLI; overlapping parent-child both orders/dest/missing/order/input isolation. Startup only.

### Plugin 79 `select_from_list` (transform) · P2 conditional

Source: `tram/transforms/select_from_list.py:85–106; path_utils.py:29–39`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/select_from_list.py#L13)

- **A1071 · Deferred.** D2 E16: shared-key selector single scan first matching items; small/general/malformed and output order controls; D3 dotted precompile unmeasured.

**Acceptance:** Crossover list length/selector count/position memory, duplicate-first/exceptions and shallow alias parity. Not pipeline.

### Plugin 80 `sort` (transform) · P2/P1 contract clarification

Source: `tram/transforms/sort.py:18–46; tests/unit/test_transforms_v3.py:82–116`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/sort.py#L10)

- **A1082 · Deferred.** D3 E16: both single-field sort variants failed presorted/uniform controls despite lower allocation; no runtime change. D1 G09: decide and document descending-null placement separately, not for speed.

**Acceptance:** Already sorted/skewed/mixed sizes and ascending/descending null regression, ties/errors/nonmutation/pipeline.

### Plugin 81 `template` (transform) · P2 conditional

Source: `tram/transforms/template.py:24–32,44–77; tests/unit/test_transforms_v2.py:211–232`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/template.py#L14)

- **A1093 · Deferred.** D3 E16: 3-placeholder explicit str specialization if prevalent, retain existing 0/1/2 and format/missing/error semantics.

**Acceptance:** Mixed 1/2/3/4+ fields, wide records, exact error and output, actual pipeline.

### Plugin 82 `timestamp_normalize` (transform) · P2 conditional

Source: `tram/transforms/timestamp_normalize.py:114–159,265–290`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/timestamp_normalize.py#L207)

- **A1104 · Deferred.** D2 E16: bounded batch-local failure cache only exact strings null mode, no log/raise suppression, DST/timezone/precision parity.

**Acceptance:** 0/1/100% repeated vs unique malformed, cache bound and clean throughput; 176 parsing+14 format golden cases/DST folds/locale/fallback/precision.

### Plugin 83 `unnest` (transform) · P3

Source: `tram/transforms/unnest.py:48–74; path_utils.py:10–39`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/unnest.py#L13)

- **A1115 · Deferred.** D3 E16: pre-split dotted tokens preserving flat/deepcopy guards, lists still non-dict not expanded.

**Acceptance:** Successful varied widths/drop_source, order/prefix collision/source retain/input+sibling isolation/missing vs present None, no pipeline speed.

### Plugin 84 `validate` (transform) · P2 high reject workload

Source: `tram/transforms/validate.py:157–179`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/validate.py#L29)

- **A1126 · Deferred.** D2 E16: silent-drop failure sentinel only, avoid formatting unused huge error, exact first raise text/exception/order and actual validation.

**Acceptance:** 0/1/100% rejects and cardinality, multiple invalid fields, parity and memory/CPU. No claimed prototype speed.

### Plugin 85 `value_map` (transform) · P2 conditional

Source: `tram/transforms/value_map.py:49–61`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/value_map.py#L15)

- **A1137 · Deferred.** D3 E16: nested path leaf resolve once, deepcopy/default/missing/scalar fallback, wider controls; keep existing flat normalization/lookup.

**Acceptance:** Wide/narrow hits/mixed/default/null/missing/alias isolation, actual pipeline. No blanket speed.

### Plugin 86 `window_aggregate` (transform) · P1 correctness / P2 conditional

Source: `tram/transforms/window_aggregate.py:52–66,266–291,407–448,609–614`; [registration](https://github.com/tosumitdhaka/trishul-ram/blob/d245811f754d62e2b69b4bd6698c09e2c7ebe1ce/tram/transforms/window_aggregate.py#L69)

- **A1148 · Deferred.** D1 G10: window group key delimiter collision, typed unambiguous key with mixed-worker/persisted state migration and restore; no silent migration.
- **A1149 · Deferred.** Reject blanket bounds memoization (unique 235.65→347.02ms); D3 E16 conditional guarded repeated timestamp workload with unique controls; retain incremental accumulators/heap/order and no approximate eviction.

**Acceptance:** Typed strings containing separator, numbers/nulls/missing, persisted prior state and restore/mixed workers; DST fallback, repeated and unique timestamps, sparse/dense groups, complete output+state+flush parity. Existing ordering tests :215–307. Isolated microbenchmark, no full pipeline claims.

**Coverage check:** 96/96 review assignments; 158/158 recommendations in discovery order, each with one disposition and acceptance owner (lane/family). At the recommendation level: 7 delivered, 5 partial, 145 deferred, 1 no change. The additional shared C01 null-equality guard and the later all-filtered ACK / REST→Local findings are not counted twice. Twelve scoped product lanes and one harness were integrated; that is not a claim to have implemented twelve entire audit assignments.
