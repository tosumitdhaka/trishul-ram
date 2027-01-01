# TRAM Roadmap

Planned features and known issues. Items are assigned to a version once scope is confirmed;
unconfirmed work lives in the backlog at the bottom.

This page is the current version index and backlog. Detailed release plans live
under `docs/plans/`; the [consolidated roadmap](ideas/consolidated-roadmap.md)
preserves earlier grouping decisions and links to the current release scope.

## Current priority — Post-`v1.14.2` & `v2.0` backlog

**[`v1.14.2`](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.14.2) tagged and artifacts published 2026-12-31** (targeted pipeline correctness and workload-specific performance; [benchmark report](benchmarks/v1.14.2-performance-report.md)). The [audit disposition](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/docs/reviews/next-release-performance-backlog.md) maps 158 recommendations across 96 audit lanes, including partial and deferred work. Prioritize data integrity and receipt/recovery contracts before further optimizations. Full bounded process-shard admission [#139](https://github.com/tosumitdhaka/trishul-ram/issues/139), sort optimization, REST-to-Local filename collisions and all-filtered acknowledgement parity remain open.

**[`v1.14.1`](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.14.1) shipped 2026-12-30** (Classic/Next editor and request safety, pipelined batch reliability, container non-root deployment, and release gate fixes; see [changelog](changelog.md)). The [UI follow-up backlog](reviews/v1.14.1-ui-follow-up.md#remaining-work-in-implementation-order) remains open, including the separately tracked human validation follow-up.

**`v1.14.0` shipped 2026-12-12** (comprehensive 9-phase remediation resolving all 92 audit findings across Performance, Code Quality/Bugs/Security, Manager–Worker HA/Journal, and Web UI Functional/Accessibility/Visual Polish; see [`docs/changelog.md`](changelog.md)). Earlier milestones — `v1.8.x` hardening, `v1.9.x` security/SNMP/CLI/Kubernetes hardening, `v1.10.0` backend data-plane optimization, `v1.11.0` connector/HA/RBAC/Ops release, `v1.12.x` React 19 + TypeScript Web UI overhaul, and `v1.13.0` messaging/telecom hardening — are complete and shipped.

Active post-`v1.14.2` / `v2.0` backlog priorities tracked in GitHub Issues:

| Issue | Track | Remaining Scope |
|---|---|---|
| [#61](https://github.com/tosumitdhaka/trishul-ram/issues/61) | Messaging connectors | NATS JetStream *(MQTT v2/QoS/reconnect/persistent sink, AMQP topology declaration, and NATS `stop()` shipped in `v1.13.0`)* |
| [#64](https://github.com/tosumitdhaka/trishul-ram/issues/64) | New connectors & serializers | SMTP sink, gRPC sink, Syslog sink, Kafka schema registry, 3GPP PM-XML source |
| [#66](https://github.com/tosumitdhaka/trishul-ram/issues/66) | Telecom scheduling & data-model hardening | Missed-window backfill, CORBA NotificationService, KPI library, FM lifecycle, CDR benchmarks *(timezone scheduling shipped in `v1.11.0`; `pm_json` & RF math helpers shipped in `v1.13.0`)* |
| [#67](https://github.com/tosumitdhaka/trishul-ram/issues/67) | Extensibility (G1) | Hot-loadable custom logic (Starlark / `execd`-equivalent) |
| [#69](https://github.com/tosumitdhaka/trishul-ram/issues/69) | Core design follow-ups | E.2 queue depth >1, F.1 state-blob compaction, `max_gap_seconds` tuning *(`align_timezone` shipped in `v1.11.0`; single-worker pinning & `window_aggregate` `max_groups` cap shipped in `v1.13.0`)* |

Each release continues to require self-review, independent full-diff review, and green release-gate checks before tagging. Historical planning records remain below and under `docs/plans/` and `docs/ideas/`.

---

## v1.2.3 — SNMP Poll v3 Validation & ASN.1 Decode Hardening

> Historical planning section — v1.2.3 shipped 2026-04-10 and the released-version table below is authoritative. All four items below are closed (two shipped, two deferred and superseded).

- [x] SNMP poll source — validate SNMPv3 USM on real-device GET and WALK; keep existing walk / yield_rows coverage green
- [x] ASN.1 serializer — decode-path coverage and wording updated for explicit decode-only behavior
- [x] SNMP trap source — deferred at v1.2.3; blocked by push-source architecture gap (issue #11, resolved in v1.3.0) and shipped via the v1.3.x UDP multi-worker work
- [x] SNMP trap sink — deferred at v1.2.3 (no reachable real receiver/test target); never re-scoped — see the backlog

---

## v1.3.0 — Broadcast Streams & Push-Source Scaling

> Full design: [`docs/archive/v1.3.0-plan.md`](archive/v1.3.0-plan.md)
> Skips v1.2.4–v1.2.7 due to severity of push-source architecture gap (issue #11).
> Scope is intentionally limited to HTTP push sources (`webhook`, `prometheus_rw`).
> UDP sources (`syslog`, `snmp_trap`) and dynamic K8s service provisioning are v1.3.1.

### A — `workers:` block & multi-dispatch (issue #11)
- [x] `WorkersConfig` Pydantic model — `count: 1|all` (v1.3.0 runtime) + `count:N` and `list:` forward-compatible in schema; validators: mutual exclusion, `count >= 1`, `list` non-empty + no duplicates; source-type defaults at validation (`count: all` for push HTTP, `count: 1` for all others)
- [x] `BroadcastResult` dataclass — accepted/rejected worker URLs, `running | degraded | error` status
- [x] Linter rules L006–L010 — manager mode only; suppressed entirely in standalone; L007 fires on any multi-worker spec (`count > 1`, `count: all`, or `list:`) for poll/batch sources; no double-warning on queue sources (L009 for queue, L010 for non-queue); `tram validate` reads `TRAM_MODE` from env or `--mode`
- [x] `WorkerPool._worker_ids` — worker_id → URL mapping from health poll
- [x] `WorkerPool.resolve()` — v1.3.0: `count:1` and `count:all`; `count:N` and `list:` raise `NotImplementedError`
- [x] `WorkerPool.multi_dispatch()` — v1.3.0: `count:1` and `count:all` paths
- [x] `WorkerPool.dispatch()` — thin wrapper around `multi_dispatch(count=1)` for backwards compat
- [x] Controller: `_broadcast_placements`, `_active_placement_group`, `_make_placement_group_id()`; `degraded` pipeline status value

### B — Worker Public Ingress Security
- [x] `create_worker_ingress_app()` — minimal FastAPI on `:8767`; webhooks only, no `/agent/*`
- [x] Coupled shutdown: either listener thread exits → `SIGTERM` self → K8s restarts pod
- [x] Composite `GET /agent/health` returns `ok: false` when ingress thread is dead
- [x] `TRAM_WORKER_INGRESS_PORT` (default `8767`); readiness probe stays on `:8766` (composite)
- [x] Worker StatefulSet: `ingress` containerPort `8767`
- [x] `middleware.py` import isolation contract enforced by `test_worker_import_isolation.py`

### C — Unified Pipeline Stats & Load-Aware Dispatch
- [x] `PipelineStats` dataclass (`tram/agent/metrics.py`) — thread-safe; records + bytes (`bytes_in`, `bytes_out`) + rolling error window; covers both stream and batch runs; replaces `StreamMetrics`
- [x] `ActiveRun.stats: PipelineStats` for all run types
- [x] `executor.stream_run()` and `executor.batch_run()` — `stats` param; `bytes_in` from source read, `bytes_out` from sink write; batch emits `is_final: true` stats report immediately before `_post_run_complete`
- [x] `RunCompletePayload` gains `bytes_in: int = 0` and `bytes_out: int = 0`; `on_worker_run_complete` writes them to `run_history` — this is the authoritative final total path
- [x] Worker stats reporting thread (`_stats_loop`) — periodic reports `is_final: false`; batch completion emits `is_final: true`; posts every `TRAM_STATS_INTERVAL` (default 30s; replaces `TRAM_HEARTBEAT_INTERVAL`)
- [x] `POST /api/internal/pipeline-stats` — `is_final: true` → `StatsStore.remove(run_id)` (load eviction only, not the bytes persistence path); otherwise `StatsStore.update()`
- [x] `StatsStore` (`tram/agent/stats_store.py`) — keyed by `run_id`; staleness contract: `get_by_run_id()` stale-aware (reconciler + placement API per-slot); `for_worker()`, `for_pipeline()`, `all_active()` exclude stale (load-scoring and aggregate views); explicit `remove(run_id)`; replaces `HeartbeatStore`
- [x] `on_worker_run_complete` — writes `bytes_in`/`bytes_out` to `run_history`; calls `StatsStore.remove(run_id)` as fallback for crashed runs
- [x] `WorkerPool.load_score()` — resolves `worker_url → worker_id` via `_worker_ids` before `StatsStore.for_worker()`; fallback to `active_runs × 1 MB proxy`

### D — PlacementReconciler
- [x] `PlacementReconciler` background thread (`tram/agent/reconciler.py`) — runs every `min(TRAM_STATS_INTERVAL, 10)s`; owns all stale detection, re-dispatch, and reconciling-window timeout; stats endpoint is write-only
- [x] Stale slot detection — `StatsStore.get_by_run_id(slot.current_run_id)`; age > `3 × interval` → mark stale → re-dispatch same worker; updates `slot.current_run_id` in slots_json + DB (count:all only in v1.3.0)
- [x] Reconciling-window timeout — after `2 × interval`: matched → `running`; partial → `degraded`; none → re-dispatch
- [x] Unit tests: stale → re-dispatch, reconciling timeout, partial recovery → degraded

### E — Manager Restart Reconciliation
- [x] DB table `broadcast_placements` — `slots_json` entries carry `run_id_prefix` (immutable) and `current_run_id` (mutable, updated on each re-dispatch)
- [x] `TramDB`: `save_broadcast_placement()`, `get_active_broadcast_placements()`, `update_broadcast_placement_status()`, `update_slot_run_id()`
- [x] `_boot_load()` seeds `_broadcast_placements` from DB; sets `reconciling` status
- [x] Stats receiver matches incoming stats by `run_id_prefix` → resolves reconciling slot; updates `current_run_id`
- [x] Unit tests: cold restart, partial recovery → degraded, unmatched → re-dispatch; `current_run_id` updated after re-dispatch

### F — Placement API
- [x] `GET /api/pipelines/{name}/placement` — iterates `slots_json` as source of truth; per-slot stats via `StatsStore.get_by_run_id(slot.current_run_id)`; per-sec fields zeroed for stale; stale slots visible
- [x] `GET /api/cluster/streams` — aggregate totals from `StatsStore.for_pipeline()` (non-stale) + group status/counts from `broadcast_placements`

### G — Manager StatefulSet
- [x] Replace `manager-deployment.yaml` with `manager-statefulset.yaml` + `volumeClaimTemplates`
- [x] `manager-headless-service.yaml` for stable pod DNS
- [x] Remove separate manager PVC from `pvc.yaml`; `existingClaim` migration path in `values.yaml`
- [x] `helm/NOTES.txt` upgrade migration note

### H — Alert cooldown on confirmed delivery only (issue #3)
- [x] `_fire_webhook()` / `_fire_email()` return `True`/`False`
- [x] `_set_cooldown()` called only on `True`
- [x] Tests: HTTP 500, connection error, SMTP failure → no cooldown

---

## v1.3.1 — Placement Completion & Targeted Backend Follow-ups

> Depends on v1.3.0 TCP path being validated end-to-end.

- [x] **`workers.count: N` runtime** — logical slot model (slot number ≠ worker assignment); `PlacementReconciler` spare-worker gap fill; slot reassignment on failover; `WorkerPool.resolve()` + `multi_dispatch()` N-worker paths *(shipped v1.3.1)*
- [x] **`workers.list: [...]` runtime** — named-worker placement; per-slot pinned re-dispatch on recovery *(shipped v1.3.1, incl. dedicated-Services Endpoints repatching on scale-down)*
- [x] **Dynamic K8s Service provisioning** — `kubernetes:` pipeline block; manager creates/deletes NodePort Services via K8s API; RBAC Role + RoleBinding; `tram[k8s]` optional extra *(shipped v1.3.1 for push streams; UDP sources via v1.3.2)*
- [x] **`source_stem` / `source_suffix` filename tokens** (issue #9) — added to all 6 file-based sinks
- [x] **Migrate SNMP to pysnmp 7.x** (issue #10) — update import paths; `pysmi` migration *(shipped v1.3.1 — `pysnmp>=7,<8` with 7.x HLAPI compatibility helpers)*

---

## v1.3.2 — Metrics/Stats Parity & UDP Multi-Worker Streams

> Follows v1.3.1 runtime stabilization. Scope is observability model cleanup plus UDP push-source validation.

- [x] **Standalone live stats parity** — feed local active runs into `StatsStore` so standalone exposes the same live stream/placement-style stats model as manager mode instead of only history + process-local Prometheus metrics
- [x] **Manager operational metrics** — add manager-side Prometheus series for dispatch/re-dispatch attempts, placement status counts, reconcile actions, worker health, and callback receipt (not direct failure counts — failures are inferred from the dispatch/receipt delta); document that `/metrics` is process-local and worker scraping is still required for cluster-wide execution metrics
- [x] **UDP multi-worker streams** — `syslog` and `snmp_trap` sources; per-pipeline NodePort Service via `kubernetes: enabled: true` (shared selector for `count: all`, manual Endpoints for `count: N` / `workers.list`); `kubernetes: enabled: true` required in manager mode
- [x] **ASN.1 structured decode flattening** — BER multi-record split for concatenated files; ordered `message_classes` fallback; generic `json_flatten` and `hex_decode` transforms with configurable ASN.1-oriented options and docs
- [x] **CDR record shaping** — dotted-path support on `unnest`, `explode`, `drop`, `rename`, `value_map`, `cast`; shared `path_utils` helpers; `select_from_list`, `coalesce_fields`, and `project` primitives; conditional `drop`; and narrow single-segment wildcard support on `hex_decode` / `json_flatten` for explicit row-semantic CDR pipelines (LTE/SGW/PGW)
- [x] **Batch reconciliation** — dedicated `BatchReconciler`, active batch lease tracking, worker-scan adoption after manager restart, and lost-run synthesis through the existing run-finalization path
- [x] **Incremental large-record batch processing** — pipeline-level `record_chunk_size`, serializer `parse_chunks(...)` hook, and incremental ASN.1 BER decode for bounded-memory serial batch processing
- [x] **Safe staged batch file output** — record-safe serial batch sinks (`csv`, `ndjson`) finalize output per source file, delete staged temp artifacts on failure, and support optional `post_batch_cleanup` heap trimming per pipeline

---

## v1.3.3 — UI Revalidation & Backend Contract Sync

> Follows v1.3.2 backend work. Scope is intentionally UI-heavy: revalidate every page against the shipped API and remove contract drift.

- [x] **Full UI/backend contract audit** — verify every page, action, filter, export, and status badge against current API fields and route behavior
- [x] **Cluster and placement UX** — finalize stream placement, slot health, stale/degraded/reconciling states, and manager-vs-standalone presentation
- [x] **Metrics/stats UX sync** — align dashboard, cluster streams, run history, and Prometheus guidance with the actual manager/worker vs standalone stats model
- [x] **Pipeline detail completeness** — schedule, alert, run-history, versioning, placement, and error-policy views all reflect current backend fields without fallback mismatches
- [x] **Plugin/templates/settings pages revalidation** — remove stale assumptions, ensure live API-backed rendering, and verify empty/error states
- [x] **Responsive/browser pass** — light/dark mode, mobile/tablet layout, console-clean build, and page-level smoke checks
---

## v1.4.0 — Implementation Waves A–F (GH #16–#22)

> Full plan: [`docs/plans/issue-implementation-plan.md`](plans/issue-implementation-plan.md) · release record: [`v1.4.0_plan.md`](plans/v1.4.0_plan.md) · verification: [`reviews/kind-verification.md`](reviews/kind-verification.md)

- [x] **A — stopgaps (#16 mitigation, #21 labeling)**: `MALLOC_ARENA_MAX=2` + `post_batch_cleanup` default on + schema-cache LRU + asset-sync skip + sink close; `no_capacity` vs `dispatch_failed` run-history labeling with health hysteresis; dead-code removal
- [x] **B — correctness core**: alert CRUD persistence, watcher delete lifecycle, threaded batch-path rework (deferred source finalize + bounded in-flight cap), syslog RFC 6587 + concurrent TCP, controller lifecycle RLock, manager-restart adopt guard, Kafka `enable_auto_commit=false` default
- [x] **C — security rollout (phase 1, warn-only)**: `TRAM_INTERNAL_AUTH_MODE`, bidirectional `X-API-Key` on worker↔manager traffic, probe exemptions, constant-time compares, webhook body-size limit, ClickHouse identifier validation, chart defaults rotated out
- [x] **D — visibility/stats (#17, #22, #18)**: durable count=1 stream placements with worker-death recovery + manager-restart adoption + config-drift redispatch; live mid-run dashboard stats; `json_flatten`/explode linear-time fix; per-slot placement CAS
- [x] **E — enhancements (#19, #21, #20)**: ASN.1 `split_path`/`split_path_context`; queued manual runs (durable queue, auto-dispatch, TTL, six metrics); templates-page shared action contract
- [x] **F — domain gaps**: `counter_delta` + `window_aggregate` stateful transforms with durable per-pipeline state (manager-mediated in worker mode); local/SFTP file-done guards; gNMI subscription modes + reconnect; Kafka stop + lag; CORBA dedupe window; `source_timezone` for timestamp normalization

---

## v1.5.0 — SNMP Library Swap (pysnmp/pysmi → trishul-snmp/tsmp)

> Scope-defining decision 2026-09-25 (option C); gate MET 2026-09-28 (tsmi 0.5.2 / tsnmp 0.6.1 wire-proven, trishul-snmp #28 + #29 resolved — addenda §12–13 in `docs/ideas/trishul-smi-snmp-migration-feasibility.md`); re-scoped 2026-09-28 after the independent plan review: swap only, the AI layer becomes a post-v1.5.0 design question. Known limitation: 3DES-EDE interop with draft-reeder-compliant peers pending upstream #31 — moot for TRAM, which drops 3DES entirely (below). [3DES restored in v1.5.1 after upstream #31 was wire-fixed in tsnmp 0.6.2.]

> Historical scope completed in v1.5.0 (GH #72 closed). v1.5.1 refreshed
> the pins and restored 3DES; v1.8.0 enabled the new stack by default.
> These original criteria are retained for provenance.

- [x] **Packaging & pins (GH #72)** — both stacks in `tram[snmp]` during the flag period; dev extras install both; pin `trishul-smi==0.5.2` / `trishul-snmp==0.6.1` (the wire-validated versions); Docker image implications written down
- [x] **DES + 3DES rejection at validation (GH #72)** — Pydantic validators on the three config classes + lint rule + migration note naming AES128 (DES obsoleted, RFC 8996 lineage; 3DES never standardized — expired draft — and upstream #31 makes it a silent-data-loss trap on the target stack; zero in-repo usage)
- [x] **Swap core behind a feature flag, default off (GH #72)** — poll + trap paths + sink, v3 USM crypto matrix via tsmp; MIB compile/resolve via tsmi JSON IR incl. the full serving/sync chain: dual-format corpus, `routers/mibs` JSON serving, `agent/assets` worker JSON sync, Docker `/mibs` layout
- [x] **Worker-mode flag consistency (GH #72)** — helm values on manager + worker planes, startup mismatch warning, deployment.md note
- [x] **Test hardening (GH #72)** — existing SNMP suite green unmodified (the flag-off proof); dual-stack decode fixtures (same BER bytes both stacks); env-gated in-process pysnmp-peer wire suite (catches the #28 defect class in CI); live kind verification incl. worker MIB sync → `docs/reviews/`

## v1.6.0 — Performance & Integrity (capacity-study follow-up)

> Decided 2026-09-30: all 2026-10 capacity-study product findings + improvement candidates go into v1.6.0 (`docs/ideas/perf-capacity-analysis-2026-10.md`, `docs/ideas/perf-improvement-candidates.md`, sizing model in `docs/ideas/perf-sizing-calculator-2026-10.md`; raw data + re-runnable harness in `scripts/perf/`). After it ships, re-measure with the harness and **reevaluate**. Full plan in `docs/plans/next-versions-plan.md`.

- [x] **Wave 1 — integrity (GH #76, #77, #81, #82, #84, #85)** — kafka sink bounded-batch sends (silent 100% loss on >1MB batches); local-sink part-cap fail-loud/rollover (silent skip past 99,999/placement); single-topology observability (`TRAM_MANAGER_URL` default + stream run-history); webhook placement race; counter hygiene (`records_skipped` double-count + misleading no-sink error); registration-time filter-condition validation
- [x] **Wave 2 — performance (GH #78, #80, #83, #86)** — stream micro-batching (webhook ~360 → 1,000+ rps, kafka ~1,000 → 2,500+ msg/s per 500m worker; at-least-once across flush boundaries); transform engine (window_aggregate O(log g), simpleeval compile-once, deepcopy elimination); protobuf E2E amplification; mw-vs-single many-small-batch gap (investigation-first)
- [x] **Wave 3 — packaging + re-measure (GH #79)** — serializer extras in worker/standalone images; harness re-run on v1.6.0 (same matrices); sizing-calculator doc refreshed with measured numbers
- [x] Independent full-diff review + release gate + tag

## v1.6.1 — Targeted Performance Follow-up (locked scope)

> Decided 2026-10-07 after the corrected v1.6.0 capacity review and local paired experiments. Scope is locked to the three changes below plus their compatibility checks and affected-pipeline re-measurement. Operation-level gains are not whole-pipeline forecasts. Evidence: [`perf-followup-assessment-2026-10-07.md`](ideas/perf-followup-assessment-2026-10-07.md); release scope and proposed subsequent work: [`perf-v161-v170-plan.md`](plans/perf-v161-v170-plan.md).

- [x] **Timestamp handling** — ISO-first fast path with numeric-epoch and explicit-format precedence retained ahead of it and the interpretation of all currently accepted inputs preserved; faster default ISO formatting with byte-identical default output strings; shared benefits for timestamp normalization, counter delta, and window aggregation
- [x] **Compile-once sink conditions** — reuse parsed expressions and thread-local evaluators for conditional routing, preserving names isolation and the existing routing error type and message
- [x] **Bounded Kafka sink fast path** — use executor-supplied output count and actual payload length to avoid re-parsing/re-sizing eligible keyless payloads; retain existing fallback, acknowledgements, ordering, and retry semantics; pin the expected single-vs-multi message behavior for near-cap batches (actual payload length replaces the current sum-of-per-record sizing)
- [x] Semantic regression checks, deployment-Python full-pipeline re-measurement (target: ≥20% improvement on affected pipelines, not every workload), independent full-diff review, and release gate

## v1.7.0 — HTTP and Protobuf Performance (proposal)

> Proposed 2026-10-07; implemented and measured same day on the fresh v1.6.1 baseline. See [`perf-v161-v170-plan.md`](plans/perf-v161-v170-plan.md) for staged scope and acceptance targets; pilot evidence in `scripts/perf/results/v170-http-pilot/` and `scripts/perf/results/v170-passthrough-pilot/`.

- [x] **HTTP ingress pilot** — measured on kind (500m, both runtimes fresh-registered): p95 3.05→1.76 ms (−42%) and p50 −30% at moderate offered load, zero errors; throughput plateau unchanged (±6%, 573–678 rec/s both runtimes — bottleneck is downstream pipeline processing, ≥25% target not met). Ships opt-in, default off, with the explicit asyncio/h11 baseline pin and startup runtime reporting; uvloop/httptools in images via the `http_accel` extra
- [x] **Protobuf pilot** — validated same-schema passthrough measured: 333,333 rec/s median (30× the 11,111 fresh v1.6.1 anchor; target 2×), byte-identical output (sha256), peak RSS 151 vs 247 Mi. Eligibility is strict (same-schema content, no transforms/conditions, local sinks, DLQ off) — no current real pipeline qualifies; see backlog note. Descriptor-aware conversion not pursued (pilot 1 removed the bottleneck; upb C-accelerated conversion remains the default path)
- [x] Select shipping features from measured compatibility/performance results — both pilots ship default-off opt-in; process-separated ingress and native-message plugin APIs remain conditional follow-up designs
- [x] Independent full-diff review and release gate

## v1.8.0 — Reliable Execution, Delivery, Recovery & Bounded Capacity

> Assigned 2026-10-08: resolve **all R1–R16** from the [end-to-end worker/pipeline review](reviews/worker-pipeline-reliability-performance-2026-10-08.md). Full scope, contracts, dependencies, migration/rollback, fault scenarios, effort envelope, and quantitative release criteria: [v1.8.0 implementation plan](plans/v1.8.0-reliability-performance-plan.md). Independent plan review and amendment disposition: [review record](reviews/v1.8.0-plan-independent-review.md). Released 2026-10-09 — PR #90, tag `v1.8.0`.

- [x] **Plan and independent review**: two reviewers approve the amended plan; all review blockers and recommendations resolved, including delayed admission revocation, atomic checkpoints, stable replay identities, DLQ failures and reachable unready control endpoints; a third review round, run blind to the prior record, approved with three Wave-0 amendments (wave-2 storage validation via manual persistent mount, enumerated `unknown` exits, two added merge-serialization files) and five recommendations, all incorporated
- [x] **V18-01 — contracts and fault oracles**: freeze delivery receipts, source acknowledgement, logical run/attempt/generation/session identity, partial/unknown outcomes, ownership and fencing, protocol capabilities, and migrations before code changes — [contracts frozen](plans/v1.8.0-v18-01-contracts.md); independent review approved with all nine blocking amendments and ten recommendations incorporated ([review record](reviews/v18-01-contracts-independent-review.md))
- [x] **V18-02/03 — delivery integrity**: ClickHouse durable commit and retained failed buffers; AMQP acknowledgement after disposition; durable DLQ/spool policy; real processing retries and cross-thread abort propagation; stable replay identities and Kafka assignment epochs/threaded frontiers; manifest-based serial/threaded/incremental/passthrough file publication; bounded source bridges and idle-source stop — landed on release/v1.8.0 (strict/legacy contracts, per-unit commit barriers, ack frontiers; broker-test gate deferred to V18-10 by design)
- [x] **V18-04 — durable execution ownership and complete queue requests**: DB-backed batch/slot claims, generation-checked callbacks and state updates, manager boot adoption before scheduling, full queued `flush`/config envelope, and durable cancellation/expiry audit — landed incl. the live-found worker-loss wedge fix (`a88e883`, boot adoption and queue identity live-validated on kind; live-PostgreSQL gate scenarios green)
- [x] **V18-05 — worker journal and completion replay**: atomic duplicate-attempt reservation/revocation, expiring dispatch authorization and durable rejection watermark, persistent result outbox/query, independent boot/session reporting, storage quota/headroom and safe retention; worker image remains independent of manager-only dependencies — landed; persistent-mount validation on kind ([record](reviews/v1.8.0-wave2-journal-persistence-validation.md))
- [x] **V18-06 — recovery and readiness**: active/absent/unknown liveness, conditional lost-run resolution, empty stream placement recovery, atomic state/frontier/outcome checkpoints and config-state migration, worker-rollout re-adoption investigation, shared per-worker status snapshots, and required manager persistence — landed (checkpoint gate, revision plumb, Kafka replay identity; standalone strict intentionally fail-closed)
- [x] **V18-07 — lifecycle and deployment**: actual batch cancellation, observable asynchronous stop/update/restart/delete, main-thread SIGTERM supervision, authenticated worker drain, one global deadline, persistent worker journal/DLQ storage, internal DNS reachable when unready, and StatefulSet upgrade/rollback rehearsal — landed; drain lifecycle + chart journal storage + unready-DNS fix + drain-first upgrade/rollback rehearsal executed live ([record](reviews/v1.8.0-v18-07-upgrade-rollback-rehearsal.md), which also caught and fixed two live chart bugs: nil-safe `--reuse-values` upgrade, and the manual-mount validation record)
- [x] **V18-08 — capacity and control-plane efficiency**: worker-enforced slots plus atomic manager reservations, fair placement, queue/buffer and transform-state byte/cardinality budgets, bounded management executor, network calls outside lifecycle locks/event loop, pooled RPC/REST/sink execution, and worker-level batched telemetry — landed (fair placement, transform/queue budgets with 503 mapping, bounded executor, pooled REST/VES + worker RPC clients, pooled parallel-sink executor, one batched stats snapshot per worker per interval with manager-side batch acceptance)
- [x] **V18-09 — operational contracts**: visible partial/unknown/stopping/draining/capacity states, per-sink disposition, bounded errors/stats and safe audit retention; API/UI/browser fixtures, configuration/schema, Helm and migration documentation — landed (202 trigger receipts + operations view, PARTIAL/aborted as first-class statuses, drain runbook in the UI with fixtures, delivery.contract + env/MySQL-unsupported docs; remaining UI polish tracked in the release checklist)
- [x] **V18-10 — fault and performance campaign**: real manager/worker/broker/ClickHouse failure oracles, process SIGTERM, partition/uncertain ownership, SQLite/PostgreSQL migration, overload and sustained durable-throughput measurements; all R1–R16 have recorded evidence — campaign complete (docs/reviews/v1.8.0-v18-10-campaign-evidence.md): Kafka/AMQP/ClickHouse live-broker gates (threaded Kafka frontiers broker-proven, strict stopgap removed; live AMQP shutdown defect found+fixed), durable-contract cells measured (commit() barrier 1.06×, synchronous-durable 5.7× vs pipelined), all fault oracles recorded; release gate + independent full-diff review completed (see release closure below)
- [x] **Release closure**: independent review of the full implementation diff and self-review in the release PR; version alignment/changelog; all 11 mandatory release checks green before tagging `v1.8.0` — independent review APPROVE WITH FIXES, four should-fixes applied before the tag ([record](reviews/v1.8.0-full-diff-independent-review.md)); gate 11/11 at `9f99e47` (flake ceilings pinned after the two gate-flake tests were identified); PR #90 merged (`4b6f34f`), tag `v1.8.0` on the merge commit, release workflow all green; post-merge CI fixed (kafka frontier tests without the extra `72fd0d5`, Playwright installer pin `d46cfd9`)

The critical path is delivery → durable ownership/journal → recovery/drain →
bounded capacity → integrated verification. Plan for 65–99 engineering days plus
20% contingency (approximately 16–24 working weeks for one maintainer); release
timing is gate-driven. Single-manager deployment, UTC/coalesced schedules, one
pending manual run, and explicitly in-memory webhook 202 remain documented
contracts. No universal exactly-once or blind partition-failover guarantee.

## v1.8.1 — Journal Integrity & Security Readiness (unpublished candidate)

> Full plan: [v1.8.1 hardening](plans/v1.8.1-hardening-plan.md). Baseline: v1.8.0
> plus main-branch CI fixes. This candidate was not tagged; its prepared fixes
> are included in v1.8.2. The original checklist below is retained as planning history.

- [ ] **H181-01 — atomic completion/outbox and recovery** — close the journal crash window, recover pre-existing stranded completions and prove idempotent replay without a manager restart
- [ ] **H181-02 — truthful revocation capabilities** — narrow unsupported declarations or wire only the existing required behavior with mixed-v1.8.x compatibility evidence
- [ ] **H181-03 — controller interface cleanup** — replace router use of a private lifecycle method without changing API behavior
- [ ] **H181-04 — targeted test gaps (GH #70)** — modal-navigation promise cancellation and external-plugin schema-description guard boundary
- [ ] **H181-05 — internal-auth counters (GH #73)** — bounded labels, warn misses/enforce rejects, probe exemptions and enforce/rollback runbook; deployment flip remains an operations task
- [ ] **H181-06 — tracking reconciliation** — distinguish shipped portions and remaining requirements in GH #41/#42/#58–#62/#65/#68/#71 and stale local release records
- [ ] **H181-07 — short-batch recovery race (GH #91)** — preserve authoritative completion results when reconciliation overlaps dispatch/callback delivery; prove genuine lost-run recovery remains bounded
- [ ] **Release closure** — linked crash/replay evidence, self-review, independent full-diff review and all 11 release checks green

## v1.8.2 — UI and AI Pipeline Correctness (released)

> Full plan: [v1.8.2 UI and AI correctness](plans/v1.8.2-ui-ai-correctness-plan.md).
> Baseline: published v1.8.0 plus prepared, unpublished v1.8.1 recovery/auth fixes.
> v1.8.2 includes those inherited fixes; remaining connector goals moved to v1.8.3.

- [x] **H182-08 — AI pipeline correctness** — implemented and dev-verified 2026-10-12: repaired schema omissions and incorrect cron guidance, added source-record and transform semantics, and validated generated wiring before reporting success; six repeated live generation probes, deployed dry-runs and fixture behavior checks pass ([review](reviews/ai-pipeline-reality-review.md)). The separate wizard/editor toolbar patch also belongs to this 1.8.2 scope.
- [x] **Wizard/editor toolbar correction** — included with the existing authoring workflow fixes.
- [x] **Release closure** — self-review and independent full-diff review approved; all 11 release checks and PR CI green. [PR #93](https://github.com/tosumitdhaka/trishul-ram/pull/93) merged; `v1.8.2` tagged on `f14b560`. [Release workflow](https://github.com/tosumitdhaka/trishul-ram/actions/runs/38265973209) succeeded; all three image tags and the Helm chart independently verified. [Release notes](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.8.2).

## v1.8.3 — Connector Correctness Under Failure (released)

> Full plan: [v1.8.3 connector hardening](plans/v1.8.3-connector-hardening-plan.md).
> Baseline: released v1.8.2. Verification scope is agreed; fixes require current
> reproductions. This does not assign every capability in GH #58–#61.
> Investigation started 2026-10-13; current results and remaining acceptance
> work are tracked in the [evidence ledger](reviews/v1.8.3-connector-hardening-evidence.md).
> Implementation is complete and independently approved; the full
> [release gate](reviews/v1.8.3-release-gate.md) passed 11/11 on 2026-10-13.
> Six accepted [verification follow-ups](plans/v1.8.3-open-verification-followups.md)
> remain OPEN for the next benchmark simulation/run.

- [ ] **H183-01 — Kafka (scoped GH #58)** — reconnect/rebalance/stop, producer failures and acknowledgement-frontier correctness
- [x] **H183-02 — AMQP (scoped GH #61)** — channel/broker failure, ack/nack ownership, publisher confirmations and bounded admission
- [ ] **H183-03 — ClickHouse (scoped GH #60)** — failed flush/commit, retained obligations and truthful stop/drain outcomes
- [x] **H183-04 — SNMP traps (remaining GH #65)** — community verification and visible v3 privacy failures; retain valid-trap/Counter64 behavior
- [ ] **H183-05 — file finalization** — verify historical threaded stream/staged-batch residuals and the PGW ASN.1 memory case; fix reproduced violations before destructive source actions
- [x] **H183-06 — evidence and issue scope** — deterministic regressions and recorded live evidence; verified and user-accepted OPEN requirements recorded separately
- [x] **H183-07 — ten-IP SNMP polling pilot** — approved scope exception: one pipeline, bounded concurrent targets, device attribution, isolated failures and truthful results; five-minute demo with SFTP readback, preserving single-host YAML
- [x] **Release closure** — independent review, all 11 gate checks, PR CI and tag-triggered publication passed. [PR #94](https://github.com/tosumitdhaka/trishul-ram/pull/94) merged; `v1.8.3` tagged on `2751401`. All three dual-platform images and the Helm chart independently verified; [publication evidence](reviews/v1.8.3-publication.md) and [release notes](https://github.com/tosumitdhaka/trishul-ram/releases/tag/v1.8.3). Six accepted verification follow-ups remain OPEN.

## v1.8.4 — Operational Confidence & Bounded Capacity (planned)

> Full plan: [v1.8.4 operational confidence](plans/v1.8.4-operational-confidence-plan.md).
> Baseline: released v1.8.3. Complete finite campaigns and fix proven defects
> in existing behavior; performance gains are not a substitute for correctness.

- [ ] **H184-01 — recovery/drain/upgrade/rollback** — manager/worker restart, empty and active stream placement, checkpoint/outbox recovery and uncertain ownership
- [ ] **H184-02 — sustained capacity** — 24-hour mixed-workload soak plus 30-minute overload/slow-sink phase; configured budgets hold and pressure recovery is automatic
- [ ] **H184-03 — flush-lock discipline** — rate-limit waiting outside sink-write locking, stateful-flush synchronization and mandatory lock contract
- [ ] **H184-04 — per-sink accounting (scoped GH #62)** — close verified omissions in existing API/UI disposition views without adding new operations pages
- [ ] **H184-05 — accelerated HTTP overload** — kind verification of both runtime paths, accepted/refused inputs and sink completion before fleet-wide enablement
- [ ] **H184-06 — controlled measurements** — Parquet re-measure, saturation-capable Kafka producer, clean scheduler and accurate pod/latency/accounting telemetry
- [ ] **Multi-target SNMP pilot follow-up** — soak/fault verification of the v1.8.3 ten-IP pilot and measured capacity; a 100-IP commitment requires evidence and separate scope admission
- [ ] **Release closure** — campaign records, recovery-budget compliance, independent full-diff review and all release checks green

## v1.9.0 (planned)

> Follows the v1.8.x maturity cycle; legacy removal requires sufficient
> default-stack field and wire evidence. No early removal in a patch release.

- [ ] **Legacy SNMP stack removal** — v1.8.0 flipped `TRAM_SNMP_STACK` to `trishul`; `legacy` (pysnmp) is the explicit escape hatch through the v1.8.x releases. v1.9.0 deletes the legacy surface: the legacy branches in `tram/connectors/snmp/{source,sink,mib_utils}.py`, the `get_hlapi_asyncio` shims, the pysmi compile path, `.py` compiled-corpus serving (retire the dual-format corpus to JSON-only), image extras, and the legacy test surface (incl. `tests/unit/test_snmp_connectors.py` and the legacy-pinned MIB tests); drop the pysnmp/pyasn1/pysmi runtime deps (pysnmp stays as a dev/test-only cross-stack oracle). Scope per [the feasibility doc](ideas/pysnmp-replacement-deprecation-feasibility.md) Phase 2 (~1,300 lines subtractive, 4–6 days).

## Post-v1.5.0 — AI Provider Layer (open design question)

- [ ] treq `_providers/` vendoring (GH #71) + Wave C (A9 streaming; B3–B6 = MIB compile-error explanation, alert-rule authoring, throughput-anomaly explanation, connector test-failure explanation, per `docs/plans/ai-expansion-plan.md`) + A.2/A.3 plugin docstrings/examples (GH #41/#42) — **not scheduled to a version**; the maintainer runs a design round after the v1.6.0 re-measurement reevaluation. Calibration from the 2026-09-28 plan review: vendor 4–6 days, Wave C 2–3 weeks, A.2/A.3 ~1 week; treq's portable tests ~1,346 lines, no bedrock coverage.

The 2026-10-10 maturity decision defers this design round until after the
v1.8.1–v1.8.4 cycle. Authoring-UX C.1–C.3 remains under GH #42 and is also
unscheduled; it is distinct from the AI integration scope above.

---

## Backlog (unversioned)

Rows below preserve remaining umbrella scope. A version annotation assigns
only the named hardening slice, not the whole connector or feature umbrella.
Other requirements remain unscheduled during the maturity cycle.

### Connector Fixes (deferred from v1.2.4–v1.2.7)
- [ ] **Kafka source** — reconnect, offset commit, consumer group edge cases *(stop + lag and `enable_auto_commit=false` default shipped v1.4.0; reconnect/offset/consumer-group open)* (GH #58)
- [ ] **Kafka sink** — producer error handling, retry, serializer integration (GH #58)
- [ ] **OpenSearch sink** — bulk write, index template, auth, retry on 429 (GH #60)
- [ ] **ClickHouse source/sink** — query execution, batch insert, type coercion (GH #60)
- [ ] **InfluxDB source/sink** — line protocol, bucket/org resolution, token auth (GH #60)
- [ ] **REST source/sink** — auth types, pagination, retry, SSL verify (GH #60)
- [ ] **gNMI source** — subscription modes, path encoding, TLS *(subscription modes + reconnect shipped v1.4.0; TLS/client certs open)* (GH #59)
- [ ] **SFTP source/sink** — file glob, move-after-read, skip_processed, key auth *(file-done guards shipped v1.4.0; remaining items open)* (GH #59)
- [ ] **FTP source/sink** — passive mode, directory listing, file write (GH #59)
- [ ] **S3 source/sink** — bucket/prefix, multipart upload, credential chain (GH #60)
- [ ] **MQTT source/sink** — QoS levels, reconnect, topic wildcards (GH #61)
- [ ] **AMQP source/sink** — exchange/queue binding, ack/nack, prefetch (GH #61)
- [ ] **NATS source/sink** — subject routing, JetStream, reconnect (GH #61)

Kafka failure/acknowledgement behavior is assigned to v1.8.3 H183-01;
AMQP to H183-02; ClickHouse durability to H183-03. Local/SFTP file-finalization
verification is H183-05. The remaining GH #58–#61 capability requests are not
assigned to those packages.

### Operations & Observability
- [ ] **Pipeline cloning** — copy a pipeline with a name prompt in the UI (GH #62)
- [ ] **Scheduled alert evaluation** — cron-based alert checks independent of pipeline runs (GH #62)
- [ ] **Dead-letter queue viewer** — browse and replay DLQ records via the UI (GH #62)
- [ ] **Per-sink record counts** — v1.8.0 shipped disposition/loss accounting; verify and close remaining omissions in existing views in v1.8.4 H184-04 (scoped GH #62)
- [ ] **Pipeline dependency graph** — visualize pipeline chains when A feeds B (GH #62)
- [ ] **Bulk actions** — start/stop/delete multiple pipelines from the list view (GH #62)
- [ ] **Live log streaming** — WebSocket tail of log output for running stream pipelines (GH #62)
- [ ] **Node health detail page** — per-worker pipeline assignments and load in manager mode (GH #62)

### Security & Multi-tenancy
- [ ] **Role-based access** — read-only vs admin token scopes (viewer/operator/admin) (GH #63)
- [ ] **Per-pipeline API key scoping** — restrict a key to specific pipelines (GH #63)
- [ ] **Key upload API** — `POST /api/keys/upload` / `GET /api/keys` / `DELETE /api/keys/<name>` (GH #63)
- [ ] **Audit log** — record who triggered, modified, or deleted pipelines (GH #63)

### New Connectors & Serializers
- [ ] **SMTP sink** — outbound email delivery (alerts, reports) (GH #64)
- [ ] **gRPC sink** — generic gRPC unary call sink (GH #64)
- [ ] **Syslog sink** — forward records to remote syslog (RFC 5424) (GH #64)
- [ ] **Kafka schema registry** — full Avro + Protobuf with Confluent wire format (GH #64)
- [ ] **PM-XML source** — ingest 3GPP TS 32.435 PM XML files natively (GH #64)

### Infrastructure
- [ ] **Manager HA** — standby manager with DB-backed leader election (GH #68)
- [x] **Graceful worker drain — assigned to v1.8.0 V18-07** — manager-facing drain operation, main-thread SIGTERM supervision, shared deadline and Helm readiness/termination wiring; manager HA remains separate (GH #68) — shipped v1.8.0 (V18-07; drain lifecycle + chart wiring, rehearsal record `docs/reviews/v1.8.0-v18-07-upgrade-rollback-rehearsal.md`)
- [x] **Coverage target increase** — CI threshold raised to 75%; current coverage ~80%

### Performance follow-ups (deferred from the v1.6.0 review, non-blocking, outside the locked v1.6.1 scope)
- [ ] **Rate-limit sleeps hold the flush lock** — stream `_flush_now` holds `flush_lock` across per-record rate-limit sleeps; move sleeps outside the lock — assigned v1.8.4 H184-03
- [ ] **`_route_stateful_flush_records` lock discipline** — takes no `flush_lock` (currently benign: called post-join); document or align with the flush path — assigned v1.8.4 H184-03
- [ ] **`_stream_run_threaded(flush_lock=None)` NIT** — `None` default while `_flush_now` unconditionally acquires it; latent footgun — assigned v1.8.4 H184-03
- [ ] **Parquet controlled re-measure** — the v1.6.0-vs-v1.5.1 parquet cell is unproven; one controlled re-measure needed (`docs/ideas/perf-v160-vs-v151-comparison-2026-10.md`) — assigned v1.8.4 H184-06

### Telecom Domain Hardening (from `docs/reviews/telecom-domain-review.md`)
- [ ] **SNMP trap community-string verification** — trap source does not verify the community string (spoofing vector) (GH #65) — assigned v1.8.3 H183-04
- [ ] **SNMPv3 trap privacy handling** — undecryptable v3 traps surfaced/handled explicitly (GH #65) — assigned v1.8.3 H183-04
- [x] **Counter64 varbind in SNMP trap sink** — trap sink lacks Counter64 varbind support (GH #65) — shipped on the default tsnmp stack (`_build_tsnmp_value`, `tram/connectors/snmp/sink.py`); the legacy pysnmp path intentionally never gains it and is deleted in v1.9.0
- [ ] **Timezone-aware scheduling** — APScheduler is UTC-only and `misfire_grace_time` is hardcoded 60s; make both configurable (GH #66)
- [ ] **Missed-window backfill for poll pipelines** — downtime windows are skipped, not backfilled (GH #66)
- [ ] **CORBA Notification Service** — source remains DII-only (no Notification Service / typed args) (GH #66)
- [ ] **KPI/unit library** — shared telecom KPI definitions and unit normalization (GH #66)
- [ ] **FM alarm lifecycle model** — alarm state machine (raise/clear/correlate) for fault pipelines (GH #66)
- [ ] **3GPP JSON PM output** — TS 28.550 output format for PM pipelines (GH #66)
- [ ] **CDR sustained-throughput benchmarks** — reproducible benchmark suite for CDR ingestion rates (GH #66)

### Extensibility
- [ ] **Hot-loadable custom logic** — Starlark/execd-equivalent per-vendor quirk handling without redeploys (G1 in `docs/ideas/tram-improvements.md`; also the telecom review's vendor-quirk residual) (GH #67)

### Design Follow-ups (from shipped-feature design docs)
- [ ] **Queue depth >1 for manual runs** — one queued run per pipeline today (re-trigger is idempotent, returns the same run_id); decide deeper-queue semantics (E.2 design Q5, `docs/plans/e2-queued-manual-runs-design.md`) (GH #69)
- [ ] **Stateful-transform state-blob compaction at fleet scale** — per-pipeline state blobs grow with key cardinality (F.1 design Q2, `docs/plans/f1-counter-delta-design.md`) (GH #69)
- [ ] **`align_timezone` knob for window alignment** — revisit trigger already met (F.4 `source_timezone` shipped) (F.1 design Q3) (GH #69)
- [ ] **`max_gap_seconds` default tuning** — confirm the default against real stream feedback (F.1 design Q4) (GH #69)
- [ ] **Dispatch-affinity escape hatch** — pinning a count=1 stateful pipeline to a specific worker for cache locality (F.1 design Q5) (GH #69)
- [x] **Partial unique index for `queued_runs`** (E.2 design Q3) — resolved via B9 in v1.4.7 (GH #55)

### Open Decisions
- [x] **treq provider-layer vendoring — DECIDED 2026-09-25, re-scoped 2026-09-28: direction confirmed, scheduling deferred to a post-v1.5.0 design round (GH #71)** — supersedes the 2026-09-24 proceed-on-current-ai.py decision. Unblocks AI streaming (A9) and B3–B6 of the AI expansion cycle — `docs/ideas/treq-ai-reuse-feasibility.md`
- [x] **SNMP library migration — DECIDED 2026-09-25: option C (full swap behind a feature flag) (GH #72)** — the v0.5.1 re-validation found one new wire-level defect (USM HMAC truncated to 12 bytes, filed as trishul-snmp #28 with the root-cause chain). **Gate MET 2026-09-28:** #28 fixed + wire-proven, #29 closed (DES dropped), harness re-run green on tsnmp 0.6.1 / tsmi 0.5.2 (new non-blocking #31 filed — moot for TRAM, which drops 3DES; #31 wire-fixed in tsnmp 0.6.2 and 3DES restored in v1.5.1); addenda in `docs/ideas/trishul-smi-snmp-migration-feasibility.md`. Executing as v1.5.0.
- [ ] **Flip `TRAM_INTERNAL_AUTH_MODE=enforce`** — operations lane alongside v1.8.1 H181-05: after all clients carry keys and representative observation shows no unexplained misses, flip `warn` → `enforce` per `docs/deployment.md`; monitor rejects and record rollback. No automatic default flip in v1.8.1.

> Architectural positions, not backlog items: thread-based execution (G2), no CRD/operator (G4), at-least-once without exactly-once (G5) — deliberate trade-offs documented in `docs/ideas/tram-improvements.md` and `docs/ideas/tram-vs-telegraf-comparison.md`. G3 (plugin catalog) is covered by the Connector Fixes section above; G6/G7/G8 already appear above as Manager HA, RBAC, and DLQ viewer/live log streaming.

---

## Released

> Current release scope and the unversioned backlog are maintained above. The
> [consolidated roadmap](ideas/consolidated-roadmap.md) preserves historical
> grouping decisions; the table below records shipped versions only.

| Version | Theme |
|---------|-------|
| v1.14.2 | Pipeline correctness and measured performance; [benchmark report](benchmarks/v1.14.2-performance-report.md); [published artifact smoke passed](https://github.com/tosumitdhaka/trishul-ram/actions/runs/53013729394), fresh maintainer human-check exception recorded in PR #146; [remaining audit disposition](https://github.com/tosumitdhaka/trishul-ram/blob/v1.14.2/docs/reviews/next-release-performance-backlog.md) — PR #146, tag `v1.14.2` |
| v1.14.1 | Classic/Next editor and request safety, pipelined batch EOF/writer-failure fixes, numeric non-root container UID and fail-fast kind gate; [published artifact smoke passed](https://github.com/tosumitdhaka/trishul-ram/actions/runs/52805050958), human UI follow-up tracked separately — PRs #140, #142 and #143, tag `v1.14.1` |
| v1.8.2 | UI wizard/editor entrypoints and AI pipeline correctness; includes unpublished 1.8.1 recovery/auth fixes; full gate 11/11, independent full-diff review approved, published images/chart verified — PR #93, tag `v1.8.2` |
| v1.8.0 | Reliability & bounded capacity (all R1–R16 resolved, evidence ledger in `reviews/v1.8.0-v18-10-campaign-evidence.md`): strict/legacy delivery contracts with per-sink confirmation tiers, ack frontiers (Kafka epochs + threaded per-partition frontiers, AMQP tag retention) and PARTIAL accounting; manager execution ledger (conditional-UPDATE claims, identity-checked completions, boot adoption) + worker SQLite journal with HMAC dispatch authorization and at-least-once outbox replay (persistent-mount validated live on kind, boot adoption proven across a mid-run kill); atomic checkpointing (strict fail-closed, batch-only until stream attempt identity); drain lifecycle with one `TRAM_DRAIN_TIMEOUT_S` deadline + chart journal persistence (per-replica subpaths on shared claims) + live upgrade/rollback rehearsal; efficiency batch (fair placement, admission/queue/transform-state budgets, pooled RPC/REST sink clients, batched telemetry); UI PARTIAL/aborted/stopping/draining surfaces + operations audit; `TRAM_SNMP_STACK` default flipped to `trishul` (legacy escape hatch through v1.8.x, removal scheduled v1.9.0); independent full-diff review APPROVE WITH FIXES, all pre-tag fixes applied — PR #90, tag `v1.8.0` |
| v1.7.0 | Measured performance pilots (reviewed plan, default-off opt-in): `TRAM_HTTP_ACCELERATED` uvloop/httptools runtime with explicit asyncio/h11 baseline pin and startup runtime reporting (kind 500m: webhook p95 3.05→1.76 ms −42%, p50 −30%, plateau unchanged — ≥25% not met, bottleneck downstream of HTTP parsing) + `protobuf_passthrough` validated same-schema batch transport (registration eligibility incl. `TRAM_SCHEMA_REGISTRY_URL` env default, per-frame validation, original-byte preservation, runtime fallback; kind 500m: 333,333 rec/s = 30× the fresh v1.6.1 anchor 11,111, byte-identical, peak RSS 151 vs 247 Mi); evidence in `scripts/perf/results/v170-*`; independent review APPROVE WITH FIXES (all pre-tag fixes applied) — PR #89, tag `v1.7.0` |
| v1.6.1 | Targeted performance follow-up: ISO-first timestamp parsing (byte-identical output, 176-case golden corpus pinned) + compile-once sink conditions (thread-local evaluators, empty-batch parity) + keyless in-cap Kafka fast path (near-cap batches sized by actual payload length; acks/retry/at-least-once unchanged); kind A/B evidence on version images at equal CPU (t4 2.39×, t6 3.94×, kafka keyed control 0.97×, keyless 0.95× — ack-latency-bound, analysis in `scripts/perf/results/v161-ab-campaign/RESULTS.md`) — PR #88, tag `v1.6.1` |
| v1.6.0 | Performance & integrity (capacity-study follow-up, GH #76–#86): kafka bounded-batch sends; local-sink part-cap fail-loud; stream micro-batching (webhook ~360 → 1,000+ rps per 500m worker, at-least-once across flush boundaries); protobuf E2E amplification + `preserve_keys`; single-topology stream observability; counter hygiene; registration-time filter-condition validation; serializer extras baked into worker/standalone images; harness re-measure + sizing-calculator refresh — PR #87, tag `v1.6.0` |
| v1.5.1 | SNMP in-house library pin refresh: `trishul-smi==0.5.3` / `trishul-snmp[v3]==0.6.2` (harness v1.5.1-GO, evidence in-repo `scripts/snmp-wire-harness/REPORT-v1.5.1.md` + `results/v1.5.1/`); 3DES-EDE priv restored (upstream #31 wire-fixed in 0.6.2; DES stays rejected) + `priv_protocol` accepted-set validation closing the silent-AES128 spelling class; TC-enum classify fallback restoring legacy parity for TC-typed columns (trishul-smi #44 filed, range-kind gate per the independent review); internal tsnmp rename; release-gate pytest interpreter determinism — PR #75, tag `v1.5.1` |
| v1.5.0 | SNMP library swap: pysnmp/pysmi → trishul-snmp 0.6.1 / trishul-smi 0.5.2 behind `TRAM_SNMP_STACK` (default `legacy`; flag period with legacy deletion deferred to a future release) — tsmi MIB chain (JSON IR compile, dual-format corpus, both-format worker sync, `?format=` serving), tsnmp connector paths (poll/trap/sink, full v3 USM matrix incl. RFC 7860 SHA-2 + Blumenthal AES), stack-consistency guard, DES/3DES rejected at validation, cross-stack wire suite + decode-equivalence tests (wire suite gate-enabled), pre-existing legacy trap-sink splat bug fixed, RFC 2576 v1 sink encoding (GH #72) — PR #74, tag `v1.5.0` |
| v1.4.8 | UX/deploy polish + cleanup + AI A.1: modal lifecycle on navigation + modal-nav browser check (GH #49), chart-managed postgres credentials + PVC orphan guard + envSecret precedence (GH #51), config validation bounds + CSV formula guard + SQLite busy_timeout (D5) + SFTP/FTP connection reuse (D7) + E1/E3/E4 refactors (GH #52), 601 schema field descriptions (A.1, `schema_version` → `583465a50b4b`) — PR #57, tag `v1.4.8` |
| v1.4.7 | Execution correctness + verification + AI Wave B: per-record correctness — A5, `inject_meta` gates, abort parity, threaded chunking (GH #48), manager-routed `ProcessedFileTracker` closing the #39 architecture follow-up (GH #54), code-review backlog incl. B9 unique index + legacy dedup (GH #55), browser-smoke fixture drift gate (GH #50), AI triage/fix-retry/template-grounded generation + A.4 plugin metadata (GH #41/#42) — PR #56, tag `v1.4.7` |
| v1.4.6 | Security & integrity: AI secret redaction + call-time allowlist (GH #43), fail-open control plane + rate limiter (GH #44), webhook queue DoS (GH #45), stream/dry-run lifecycle (GH #46), run_id integrity (GH #47), #39 fail-loud — PR #53, tag `v1.4.6` |
| v1.4.5 | SNMP data-integrity pass: tuple-space walk boundaries (GH #32), refuse-on-collapse (GH #33), layered INTEGER classification + `*Vdom` migration (GH #35), structured index grouping (GH #36) — PR #38, tag `v1.4.5` |
| v1.4.4 | Wizard AI-assist fixes (operator-reported; unplanned) — PR #37, tag `v1.4.4` |
| v1.4.3 | Structure & creation: guided creation wizard (`#create`), run-detail route (`#runs/:id`), shared page shell, schema identity (GH #24, Option A), editor gutter/anchoring, a11y; UI browser smoke gate check — PR #31, tag `v1.4.3` |
| v1.4.2 | Operator-trust UI wave: QW1–QW11, L1 route parameters (deep links), GH #26/#27 — PR #30, tag `v1.4.2` |
| v1.4.1 | AI trust & safety: A1–A5, A8, A10, A11; tag-triggered release gate — PR #29, tag `v1.4.1` |
| v1.4.0 | Implementation waves A–F: correctness core, security rollout, visibility/stats, queued runs, stateful transforms, domain gaps (GH #16–#22) |
| v1.3.0 | Broadcast streams; push-source scaling; placement reconciliation; manager StatefulSet |
| v1.2.3 | SNMP Poll v3 validation; ASN.1 decode hardening |
| v1.2.2 | Stability & polish; CI fixes; docs alignment |
| v1.2.1 | Worker callback chain; run metrics propagation; dashboard UX |
| v1.2.0 | Manager + Worker cluster architecture |
| v1.1.4 | PipelineController; melt transform; SNMP fixes |
| v1.1.1 | YAML diff modal; enrich missing file; template fixes |
| v1.1.0 | Pipeline Wizard; Live Metrics; Alert Rules UI; AI Assist; Connector Test |
| v1.0.8/9 | Browser auth; PostgreSQL subchart; shared RWX storage |
| v1.0.7 | Bootstrap 5 web UI; dedicated K8s UI service |
| v1.0.6 | ndjson serializer; per-sink serializer_out |
| v1.0.4 | Schema registry; ClickHouse connector; pipeline update API |
| v1.0.3 | MIB management API; schema management API; standard MIBs in image |
| v1.0.2 | SNMPv3 USM (auth/priv) |
| v1.0.1 | SNMP poll yield_rows; dynamic version |
| v1.0.0 | API key auth; rate limiting; TLS; per-sink retry; circuit breaker; OTel |
| v0.9.0 | Thread workers; batch_size; DLQ; CORBA source; processed-file tracking |

### Performance follow-ups (2026-10-07, from v1.7.0 pilots)
- [x] **Stream re-adoption after worker restart — assigned to v1.8.0 V18-06/07/10** — measured on kind: no re-dispatch within 900 s (asyncio/h11) / 600 s (uvloop) after rollout. Reproduce and establish the cause before fixing; per-run-only stats are a hypothesis, not a confirmed RCA. Include worker session reporting independent of runs and automatic desired-stream recovery. Evidence: `scripts/perf/results/v170-http-pilot/` — shipped v1.8.0 (V18-06 empty-stream placement recovery + independent boot/session reporting + shared per-worker status snapshots)
- [ ] **Pilot B real-pipeline eligibility** — passthrough eligibility (same-schema in/out, no transforms/conditions, local sinks, DLQ off) currently matches no real pipeline (all transform records; cisco_pm_proto_to_json and proto-device-event do not qualify); the 30× result is on the canonical eligible shape. Re-evaluate when pure-transport pipelines appear
- [ ] **Accel-on cluster saturation check** — the 202-accepted/503-queue-full contract under overload with `TRAM_HTTP_ACCELERATED=1` is unit-covered but not kind-exercised; run before any fleet-wide enablement — assigned v1.8.4 H184-05
