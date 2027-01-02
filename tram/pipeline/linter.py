"""Pipeline linter — static analysis of PipelineConfig.

Produces LintResult findings (warnings/errors) without executing any I/O.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING

from tram.connectors.file_sink_common import extract_field_paths

if TYPE_CHECKING:
    from tram.models.pipeline import PipelineConfig


@dataclass
class LintResult:
    rule_id: str
    severity: str   # "warning" | "error"
    message: str


HTTP_PUSH_SOURCES = {"webhook", "prometheus_rw"}
UDP_PUSH_SOURCES = {"syslog", "snmp_trap"}
ALL_PUSH_SOURCES = HTTP_PUSH_SOURCES | UDP_PUSH_SOURCES
QUEUE_SOURCES = {"kafka", "nats", "amqp"}
POLL_BATCH_SOURCES = {
    "sftp", "s3", "rest", "sql", "local", "ftp", "gcs", "azure_blob",
    "gnmi", "redis", "influxdb", "websocket", "corba", "elasticsearch", "clickhouse",
}
FILE_TEMPLATE_ATTRS = ("filename_template", "key_template", "blob_template")
RISKY_FILENAME_FIELDS = {"timestamp", "ts", "event_time", "value", "counter", "bytes", "latency"}


def lint(
    config: PipelineConfig,
    tram_mode: str | None = None,
    worker_pool_size: int | None = None,
) -> list[LintResult]:
    """Run all lint rules against *config* and return findings."""
    findings: list[LintResult] = []
    resolved_mode = (tram_mode or os.environ.get("TRAM_MODE", "standalone")).lower()
    resolved_pool_size = worker_pool_size if worker_pool_size is not None else _configured_pool_size()

    findings.extend(_l001_source_no_sink(config))
    findings.extend(_l002_skip_no_dlq(config))
    findings.extend(_l003_stream_multi_worker(config))
    findings.extend(_l004_batch_size_on_stream(config))
    findings.extend(_l005_email_no_smtp(config))
    findings.extend(_l006_http_push_requires_all(config, resolved_mode))
    findings.extend(_l007_poll_batch_multi_worker(config, resolved_mode))
    findings.extend(_l009_queue_count_exceeds_pool(config, resolved_mode, resolved_pool_size))
    findings.extend(_l010_count_exceeds_pool(config, resolved_mode, resolved_pool_size))
    findings.extend(_l011_risky_filename_partition_fields(config))
    findings.extend(_l012_udp_push_requires_kubernetes(config, resolved_mode))
    findings.extend(_l013_stateful_transform_with_broadcast_stream(config))
    findings.extend(_l014_kafka_multi_worker_at_least_once(config))
    findings.extend(_l015_condition_dry_run(config))
    findings.extend(_l016_paginated_rest_local_names(config))
    findings.extend(_l017_paginated_rest_s3_keys(config))

    return findings


# ── Rules ───────────────────────────────────────────────────────────────────


def _l001_source_no_sink(config: PipelineConfig) -> list[LintResult]:
    """L001 — source configured but no transforms and no sinks have meaningful output."""
    if not config.transforms and not config.sinks:
        return [LintResult(
            rule_id="L001",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': source reads data but no global transforms "
                "and no sinks are defined."
            ),
        )]
    return []


def _l002_skip_no_dlq(config: PipelineConfig) -> list[LintResult]:
    """L002 — on_error=skip (continue) with no DLQ means failed records are silently dropped."""
    if config.on_error == "continue" and config.dlq is None:
        return [LintResult(
            rule_id="L002",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': on_error='continue' with no DLQ configured — "
                "failed records will be silently dropped."
            ),
        )]
    return []


def _l003_stream_multi_worker(config: PipelineConfig) -> list[LintResult]:
    """L003 — thread_workers > 1 on a stream pipeline uses a bounded queue for backpressure."""
    if config.schedule.type == "stream" and config.thread_workers > 1:
        return [LintResult(
            rule_id="L003",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': thread_workers={config.thread_workers} on a "
                "stream pipeline uses a bounded queue for backpressure — ensure your "
                "source is thread-safe or use thread_workers=1."
            ),
        )]
    return []


def _l004_batch_size_on_stream(config: PipelineConfig) -> list[LintResult]:
    """L004 — batch_size is ignored for stream pipelines."""
    if config.schedule.type == "stream" and config.batch_size is not None:
        return [LintResult(
            rule_id="L004",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': batch_size={config.batch_size} is set on a "
                "stream pipeline — this setting is only used for batch runs and will be ignored."
            ),
        )]
    return []


def _l005_email_no_smtp(config: PipelineConfig) -> list[LintResult]:
    """L005 — alert rule with action=email but no SMTP env vars configured."""
    findings = []
    smtp_host = os.environ.get("TRAM_SMTP_HOST", "")
    for rule in config.alerts:
        if rule.action == "email" and not smtp_host:
            findings.append(LintResult(
                rule_id="L005",
                severity="warning",
                message=(
                    f"Pipeline '{config.name}': alert rule '{rule.name or rule.condition}' "
                    "uses action='email' but TRAM_SMTP_HOST is not set — emails will not be sent."
                ),
            ))
    return findings


def _configured_pool_size() -> int | None:
    explicit = os.environ.get("TRAM_WORKER_URLS", "").strip()
    if explicit:
        return len([u for u in explicit.split(",") if u.strip()])
    replicas = os.environ.get("TRAM_WORKER_REPLICAS", "").strip()
    if replicas:
        try:
            return int(replicas)
        except ValueError:
            return None
    return None


def _is_multi_worker_spec(config: PipelineConfig) -> bool:
    workers = config.workers
    if workers is None:
        return False
    if workers.worker_ids:
        return len(workers.worker_ids) > 1
    if workers.count == "all":
        return True
    return isinstance(workers.count, int) and workers.count > 1


def _l006_http_push_requires_all(config: PipelineConfig, tram_mode: str) -> list[LintResult]:
    if tram_mode != "manager" or config.source.type not in HTTP_PUSH_SOURCES:
        return []
    workers = config.workers
    has_pipeline_service = config.kubernetes is not None and config.kubernetes.enabled
    if has_pipeline_service:
        # kubernetes block: count:all uses broad selector; count:N and workers.list use manual
        # Endpoints pinned to dispatched workers — all three are correctly wired at runtime.
        return []
    if workers and workers.count == "all":
        return []
    return [LintResult(
        rule_id="L006",
        severity="error",
        message=(
            f"Pipeline '{config.name}': source '{config.source.type}' requires workers.count='all' "
            "on the shared worker ingress in manager mode, or add a kubernetes block to get a "
            "pipeline-owned Service (supports count:N and workers.list)."
        ),
    )]


def _l007_poll_batch_multi_worker(config: PipelineConfig, tram_mode: str) -> list[LintResult]:
    if tram_mode != "manager" or config.source.type not in POLL_BATCH_SOURCES:
        return []
    if not _is_multi_worker_spec(config):
        return []
    return [LintResult(
        rule_id="L007",
        severity="error",
        message=(
            f"Pipeline '{config.name}': poll/batch source '{config.source.type}' cannot use "
            "multi-worker placement in manager mode — reads would be duplicated."
        ),
    )]


def _l009_queue_count_exceeds_pool(
    config: PipelineConfig,
    tram_mode: str,
    worker_pool_size: int | None,
) -> list[LintResult]:
    if tram_mode != "manager" or worker_pool_size is None or config.source.type not in QUEUE_SOURCES:
        return []
    count = config.workers.count if config.workers else None
    if not isinstance(count, int) or count <= worker_pool_size:
        return []
    return [LintResult(
        rule_id="L009",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': workers.count={count} exceeds configured worker pool size "
            f"{worker_pool_size} for queue source '{config.source.type}' — placement will degrade."
        ),
    )]


def _l010_count_exceeds_pool(
    config: PipelineConfig,
    tram_mode: str,
    worker_pool_size: int | None,
) -> list[LintResult]:
    if tram_mode != "manager" or worker_pool_size is None or config.source.type in QUEUE_SOURCES:
        return []
    count = config.workers.count if config.workers else None
    if not isinstance(count, int) or count <= worker_pool_size:
        return []
    return [LintResult(
        rule_id="L010",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': workers.count={count} exceeds configured worker pool size "
            f"{worker_pool_size}."
        ),
    )]


def _l012_udp_push_requires_kubernetes(config: PipelineConfig, tram_mode: str) -> list[LintResult]:
    """L012 — UDP push sources in manager mode require a kubernetes block for a per-pipeline NodePort Service."""
    if tram_mode != "manager" or config.source.type not in UDP_PUSH_SOURCES:
        return []
    has_pipeline_service = config.kubernetes is not None and config.kubernetes.enabled
    if has_pipeline_service:
        # count:all uses broad selector; count:N and workers.list use manual Endpoints — all wired correctly.
        return []
    return [LintResult(
        rule_id="L012",
        severity="error",
        message=(
            f"Pipeline '{config.name}': source '{config.source.type}' requires "
            "kubernetes.enabled=true in manager mode — there is no shared UDP ingress in the "
            "worker chart. Add a kubernetes block to provision a per-pipeline NodePort Service."
        ),
    )]


def _l013_stateful_transform_with_broadcast_stream(config: PipelineConfig) -> list[LintResult]:
    """L013 — a stateful transform on a broadcast stream placement is rejected at runtime.

    Design F.1 §6: ``multi_dispatch`` sends whole pipelines to N workers with
    no record-level key affinity, so each worker sees a partial (Kafka/syslog)
    or duplicated (gNMI) stream — per-worker state computes silently wrong or
    duplicated values. Validation cannot know the deployment mode, so this is a
    warning here; the manager-mode controller guard makes it an error at
    ``_start_stream``.
    """
    if config.schedule.type != "stream":
        return []
    if not _is_multi_worker_spec(config):
        return []
    from tram.models.pipeline import _STATEFUL_TRANSFORM_TYPES
    stateful = sorted(
        {t.type for t in config.transforms if t.type in _STATEFUL_TRANSFORM_TYPES}
    )
    if not stateful:
        return []
    return [LintResult(
        rule_id="L013",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': stateful transform(s) "
            f"{', '.join(stateful)} with broadcast stream placement "
            "(workers count>1/all/list) — each worker sees a partial or "
            "duplicated stream with no key affinity, so per-worker state "
            "computes silently wrong or duplicated values. Use workers "
            "count=1 or remove the stateful transform."
        ),
    )]


def _l014_kafka_multi_worker_at_least_once(config: PipelineConfig) -> list[LintResult]:
    """L014 — kafka at-least-once degrades with thread_workers > 1 (review §2.12).

    With ``enable_auto_commit: false`` (the default) offsets are committed once
    per poll batch after the batch is handed to the executor; the threaded path
    keeps up to ``2 * thread_workers`` chunks in flight ahead of their sink
    writes, so the commit can fire while messages are still queued — a crash in
    that window loses them. Auto-commit (at-most-once) is already lossy, so the
    warning only fires on the at-least-once path.
    """
    if config.source.type != "kafka" or config.thread_workers <= 1:
        return []
    if getattr(config.source, "enable_auto_commit", False):
        return []
    return [LintResult(
        rule_id="L014",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': kafka source with thread_workers="
            f"{config.thread_workers} and enable_auto_commit=false — the poll-batch "
            "commit can fire while up to 2x thread_workers chunks are still queued, "
            "so a crash in that window loses messages. Use thread_workers=1 for "
            "strict at-least-once."
        ),
    )]


def _l011_risky_filename_partition_fields(config: PipelineConfig) -> list[LintResult]:
    findings: list[LintResult] = []
    for sink in config.sinks:
        template = None
        for attr in FILE_TEMPLATE_ATTRS:
            value = getattr(sink, attr, None)
            if isinstance(value, str):
                template = value
                break
        if not template:
            continue
        risky = [
            path for path in extract_field_paths(template)
            if path.rsplit(".", 1)[-1] in RISKY_FILENAME_FIELDS
        ]
        if not risky:
            continue
        findings.append(LintResult(
            rule_id="L011",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': sink '{sink.type}' filename template uses "
                f"high-cardinality or low-signal field(s) {', '.join(sorted(risky))} — "
                "this may create runaway file counts or unstable file naming."
            ),
        ))
    return findings


# ── L015 — filter/add_field condition dry-run (issue #85) ─────────────────


def _l015_condition_dry_run(config: PipelineConfig) -> list[LintResult]:
    """L015 — dry-run filter/add_field expressions against a sample record.

    Filter/add_field conditions run under simpleeval with the record's
    *fields* as the namespace (filter_rows.py binds ``evaluator.names =
    record``), so any name — including ``record`` or ``pipeline`` — may be a
    legitimate record field the linter cannot see. This rule replays each
    expression against a synthetic sample record built from the names the
    expression itself references, using the same evaluators the transforms
    use at runtime, so:

    * deterministic failures — unparseable expressions, and calls to names
      that are neither provided functions nor plausible fields (a JSON record
      field value is never callable, so ``lenn(x)`` fails for every record)
      — are errors (registration-rejecting);
    * data-dependent failures (type/shape assumptions, and references to
      ``record``/``pipeline``/any name that could be a real field) are
      warnings;
    * valid and intentionally dynamic expressions evaluate clean.
    """
    entries: list[tuple[str, str, str]] = []  # (transform_type, owner, expression)

    def _collect(transforms: list, owner_prefix: str) -> None:
        for t in transforms:
            if t.type == "filter":
                entries.append(("filter", f"{owner_prefix}filter", t.condition))
            elif t.type == "add_field":
                for field_name, expr in t.fields.items():
                    entries.append((
                        "add_field", f"{owner_prefix}add_field '{field_name}'", expr,
                    ))

    _collect(config.transforms, "")
    for sink in config.sinks:
        _collect(getattr(sink, "transforms", []) or [], f"sink '{sink.type}' ")

    findings: list[LintResult] = []
    for transform_type, owner, expression in entries:
        findings.extend(_l015_check_expression(config, transform_type, owner, expression))
    return findings


def _l015_check_expression(
    config: PipelineConfig,
    transform_type: str,
    owner: str,
    expression: str,
) -> list[LintResult]:
    """Dry-run one simpleeval expression and classify the outcome."""
    import ast

    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        return [LintResult(
            rule_id="L015",
            severity="error",
            message=(
                f"Pipeline '{config.name}': {owner} condition {expression!r} is not "
                f"parseable — it will fail for every record: {exc}"
            ),
        )]

    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    referenced = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } - called - {"True", "False", "None"}

    # filter evaluates with names = the record's fields ONLY (filter_rows.py
    # sets ``evaluator.names = record``), so `record`/`pipeline`/any name may
    # be a legitimate record field. add_field binds `record` and `pipeline`
    # explicitly on top of the fields. No name is deterministically unbound
    # in the *value* position; the deterministic class below is call
    # position only.
    from tram.transforms.add_field import (
        _EVAL_FUNCS as _ADD_FIELD_FUNCS,
    )
    from tram.transforms.add_field import (
        _EvalCls as _AddFieldEvalCls,
    )
    from tram.transforms.filter_rows import (
        _EVAL_FUNCS as _FILTER_FUNCS,
    )
    from tram.transforms.filter_rows import (
        _EvalCls as _FilterEvalCls,
    )
    funcs = _FILTER_FUNCS if transform_type == "filter" else _ADD_FIELD_FUNCS

    # Several seed types are tried because no single seed satisfies numeric
    # comparisons (`bytes_down >= 0`), string operations (`len(msisdn)`,
    # `field.startswith(...)`) and list operations (`sum(field)`).
    # Every referenced name is seeded — the runtime binds arbitrary record
    # fields, so a name like `record` may be a real field and the dry-run
    # must exercise it like any other. Only names in *call* position are
    # left out of the sample: a JSON record field value is never callable,
    # so a called name that is not a provided function fails for every
    # record (unbound, or a non-callable field value) — the deterministic
    # class this rule rejects at registration.
    last_exc: Exception | None = None
    for seed in (0, "", []):
        sample = {name: seed for name in referenced}
        try:
            if transform_type == "filter":
                evaluator = _FilterEvalCls(names=sample, functions=_FILTER_FUNCS)
            else:
                evaluator = _AddFieldEvalCls(
                    names={
                        **sample,
                        "record": sample,
                        "pipeline": SimpleNamespace(name=config.name, source={}),
                    },
                    functions=_ADD_FIELD_FUNCS,
                )
            evaluator.eval(expression)
            return []
        except Exception as exc:
            last_exc = exc

    assert last_exc is not None
    name = _unbound_name(last_exc)
    if name is not None and name in called and name not in funcs:
        return [LintResult(
            rule_id="L015",
            severity="error",
            message=(
                f"Pipeline '{config.name}': {owner} condition {expression!r} "
                f"calls '{name}', which is not a function {transform_type} "
                "evaluation provides (record field values are data, never "
                "callable) — this condition fails for every record."
            ),
        )]
    return [LintResult(
        rule_id="L015",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': {owner} condition {expression!r} could not "
            f"be evaluated against a sample record ({last_exc}). If the expression "
            "assumes a type/shape real records satisfy, this is expected; otherwise "
            "records will fail at run time."
        ),
    )]


def _unbound_name(exc: Exception) -> str | None:
    """Return the offending name for unbound-name exceptions, else None.

    simpleeval's ``NameNotDefined`` carries the name on the exception,
    ``FunctionNotDefined`` carries it as ``func_name``; plain ``NameError``
    only embeds it in the message.
    """
    name = getattr(exc, "name", None)
    if isinstance(name, str):
        return name
    func_name = getattr(exc, "func_name", None)
    if isinstance(func_name, str):
        return func_name
    if isinstance(exc, NameError):
        match = re.search(r"name '([^']+)' is not defined", str(exc))
        return match.group(1) if match else None
    return None


def _l016_paginated_rest_local_names(config: PipelineConfig) -> list[LintResult]:
    """Warn about known collision-prone legacy JSON Local naming.

    In particular, an expanded legacy YAML can contain the same literal
    template as an intentionally selected name. Do not infer its origin.
    """
    if config.source.type != "rest" or not config.source.paginate:
        return []
    findings = []
    for index, sink in enumerate(config.sinks):
        if (
            sink.type != "local"
            or sink.file_mode != "single"
            or sink.filename_template != "{pipeline}_{timestamp}.bin"
        ):
            continue
        effective_ser = sink.serializer_out or config.serializer_out
        if effective_ser is not None and effective_ser.type != "json":
            continue
        effect = (
            "earlier pages can be replaced even when records_out counts them"
            if sink.overwrite else "later pages can be rejected as existing files"
        )
        findings.append(LintResult(
            rule_id="L016",
            severity="warning",
            message=(
                f"Pipeline '{config.name}': Local sink {index + 1} uses the legacy "
                f"second-resolution filename with paginated REST; {effect}. "
                "Keep deliberate replacement/refusal behavior if desired, or set "
                "an explicit '{pipeline}_{run_id}_{part}.bin' filename_template "
                "with distinct targets/prefixes for each Local sink or DLQ."
            ),
        ))
    return findings


def _l017_paginated_rest_s3_keys(config: PipelineConfig) -> list[LintResult]:
    """Advisory for the known paginated REST → single JSON S3 collision cases.

    Omitted and explicitly selected legacy keys are indistinguishable in a
    normalized config. Do not infer intent, rename keys or prevent replacement.
    """
    if (
        config.source.type != "rest"
        or not config.source.paginate
        or config.serializer_in.type != "json"
        or len(config.sinks) != 1
        or (config.dlq is not None and config.dlq.type == "s3")
    ):
        return []
    sink = config.sinks[0]
    if sink.type != "s3":
        return []
    effective_ser = sink.serializer_out or config.serializer_out
    if effective_ser is not None and effective_ser.type != "json":
        return []

    if sink.key_template == "{pipeline}_{timestamp}.bin":
        reason = "the legacy second-resolution key_template with paginated REST"
    elif sink.key_template == "{pipeline}_{run_id}_{part}.bin":
        reason = (
            "the Local-style run/part key_template with paginated REST; S3 currently renders "
            "{part} as 1 for every write, not as a page counter"
        )
    else:
        return []
    return [LintResult(
        rule_id="L017",
        severity="warning",
        message=(
            f"Pipeline '{config.name}': S3 sink uses {reason}. "
            "Later writes can replace earlier page objects even when records_out counts "
            "all rows. Keep this key_template for deliberate replacement, or consider "
            "an explicit field-based key such as 'records/{field.id}.json' when that "
            "field is present and distinct for every intended object. Field keys "
            "repartition rows; missing, repeated or replayed IDs can still replace "
            "objects. This is not an exactly-once guarantee."
        ),
    )]
